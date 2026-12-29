"""Offline G05 resource and precision planning from development-only paired runs."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
from statistics import NormalDist, mean, stdev

from pydantic import ValidationError

from ..schemas import Decision
from . import pilot_endpoints
from .archived_scoring import _merge_settings, _read_archive, _unique_archive_keys
from .blind_review import material_from_frozen, validate_reference
from .cohort_freeze import _checksums
from .cohort_split import scenario_manifest_lines
from .engine import WorkflowError, freeze_context
from .experiments import digest, parse_annotations_text
from .llm_benchmark import (
    RULE_HINT_KEYS, TRAJECTORY_SETTINGS, _model_context_matches_source, _plurality, aggregate_usage_meters,
)
from .llm_checkpoint import default_request_limit_per_scenario
from .pilot_budget import balanced_request_bounds
from .pilot_execution import check_execution, check_trace_execution
from .pilot_run_audit import BEFORE_HTTP, TRIGGERS, cell_counts, project_run, visible_digest
from .role_models import BENCHMARK_ROLES
from .schemas import ResearchCase
from .temporal_audit import audit_temporal_boundary

_METHODS = ("B0", "B1", "B2", "B3", "A1", "A3", "A4")
_STATUSES = ("completed", "incomplete", "failed")
_Z95 = NormalDist().inv_cdf(0.975)


@dataclass(frozen=True)
class _Scope:
    dev: dict
    dataset_sha: str
    parent_scenario_sha: str
    subset_sha: str | None
    holdout_sizes: tuple[int, ...]

    @property
    def holdout_families(self):
        return len(self.holdout_sizes)

    @property
    def holdout_scenarios(self):
        return sum(self.holdout_sizes)


def _development_index(cohort, scope_manifest):
    """Check the release and only index dev identifiers, fingerprints and family assignments."""
    files = {name: (cohort / name).read_bytes() for name in ("dataset_manifest.json", "scenario_manifest.jsonl")}
    if _checksums(files) != (cohort / "SHA256SUMS").read_bytes():
        raise ValueError("冻结清单的 SHA-256 校验失败。")
    manifest = json.loads(files["dataset_manifest.json"], object_pairs_hook=_unique_archive_keys)
    rows = files["scenario_manifest.jsonl"]
    if (manifest.get("manifest_version") != "dataset-manifest-v2"
            or hashlib.sha256(rows).hexdigest() != manifest.get("scenario_manifest_sha256")):
        raise ValueError("冻结清单版本或截点清单指纹不一致。")
    split = manifest["split"]
    dev = set(split["dev_families"])
    held = set(split["test_families"])
    if (dev & held or split["cross_split_family_overlap"] != 0
            or len(dev) != split["dev_family_count"] or len(held) != split["test_family_count"]):
        raise ValueError("病例族划分存在交叉或计数不一致。")
    scope_sha = selected = None
    if scope_manifest is not None:
        scope = scope_manifest.read_bytes()
        scope_sha = hashlib.sha256(scope).hexdigest()
        selected = set(scope.splitlines())
        if not selected or len(selected) != len(scope.splitlines()) or not selected.issubset(rows.splitlines()):
            raise ValueError("子集必须逐行选自冻结父清单，且不得重复。")
    # Audit the full parent even when the consumer requests only a subset. Preserve
    # the parent's order when reproducing the benchmark's selected-manifest hash.
    index, scenario_ids, family_membership = {}, set(), {}
    held_counts, parent_counts = Counter(), Counter()
    for line in rows.splitlines():
        row = json.loads(line, object_pairs_hook=_unique_archive_keys)
        family = row["case_family_id"]
        group = row["split"]
        if (group not in ("dev", "test") or family not in (dev if group == "dev" else held)
                or split["family_to_split"].get(family) != group
                or split["case_to_family"].get(row["case_id"]) != family
                or row["scenario_id"] in scenario_ids or row["temporal_audit_passed"] is not True):
            raise ValueError("清单存在重复截点、病例族不一致或冻结时序异常。")
        scenario_ids.add(row["scenario_id"])
        parent_counts[group] += 1
        included = selected is None or line in selected
        if family_membership.setdefault(family, included) != included:
            raise ValueError("子集必须按病例族完整筛选，不能删减族内截点。")
        if not included:
            continue
        if group == "test":
            held_counts[family] += 1
            continue
        index[row["scenario_id"]] = row
    if (not index or parent_counts["dev"] != manifest["dev_scenario_count"]
            or parent_counts["test"] != manifest["test_scenario_count"] or family_membership.keys() != dev | held):
        raise ValueError("划分与病例族或截点计数不一致。")
    return _Scope(index, hashlib.sha256(files["dataset_manifest.json"]).hexdigest(),
                  manifest["scenario_manifest_sha256"], scope_sha, tuple(sorted(held_counts.values(), reverse=True)))


@dataclass(frozen=True)
class _DevSelection:
    ids: frozenset[str]
    tasks_sha256: str
    binding: dict
    design: dict

    def run_binding(self, rows, request_limit):
        """Recompute the v1 cell counts and budget on the actual frozen run inputs."""
        try:
            counts, totals = cell_counts(rows)
            per_trigger = self.design["per_trigger"]
            bounds = balanced_request_bounds(TRIGGERS, per_trigger)
            quota = self.design["coverage_with_reserve"]
            selected = hashlib.sha256("".join(scenario_manifest_lines(rows)).encode()).hexdigest()
            if (selected != self.binding["selected_scenario_manifest_sha256"]
                    or any(sum(n.values()) != per_trigger for n in counts.values())
                    or digest(counts) != digest(quota["by_trigger"]) or digest(totals) != digest(quota["by_history"])
                    or any(type(self.design[k]) is not int or self.design[k] != 1
                           for k in ("repeats", "transport_retries"))
                    or digest(bounds) != digest(self.design["request_bounds"])
                    or type(request_limit) is not int or not 0 <= request_limit <= bounds["default_request_limit"]):
                raise ValueError
        except (ValueError, KeyError, TypeError, RecursionError):
            raise ValueError("开发选样的实际分格、重复次数或请求限额与预登记不一致。") from None
        return {**self.binding, "scope_sha256": self.design["scope_sha256"], "request_limit": request_limit,
                "visible_scenarios_sha256": visible_digest(rows)}


def _check_draw_rank(design, rank):
    """Validate the declared index range only. Independent draw replay also needs the seed."""
    limits = [design["feasible_assignments"]]
    if design["algorithm"] == "equal_family_marginals_then_uniform_cutoff_v1":
        n, k = design["eligible_families"], design["families"]
        if (type(n) is not int or type(k) is not int or not 0 < k <= n
                or design["draw_space_size"] != str(n // math.gcd(n, k))):
            raise ValueError
        limits.append(design["draw_space_size"])
    elif (design["algorithm"] != "uniform_family_assignment_then_uniform_cutoff_v1"
          or design["draw_space_size"] != design["feasible_assignments"]):
        raise ValueError
    if not re.fullmatch(r"0|[1-9][0-9]*", rank):
        raise ValueError
    for limit in limits:
        if not re.fullmatch(r"[1-9][0-9]*", limit) or int(rank) >= int(limit):
            raise ValueError


def _dev_selection(path: Path, expected: str, scope: _Scope) -> _DevSelection:
    """Bind the independently retained draw, never a partial-family --scope-manifest."""
    if scope.subset_sha is None:
        raise ValueError("开发选样须同时指定完整病例族的 --scope-manifest。")
    raw = path.read_bytes()
    selection_sha = hashlib.sha256(raw).hexdigest()
    if not isinstance(expected, str) or selection_sha != expected.lower():
        raise ValueError("开发选样清单与独立留存的摘要不符。")
    try:
        selection = json.loads(raw, object_pairs_hook=_unique_archive_keys)
        design = selection["design"]
        design_sha = digest(design)
        ids = selection["scenario_ids"]
        artifacts = selection["artifact_sha256"]
        tasks_sha = artifacts["dev_tasks.jsonl"]
        _check_draw_rank(design, selection["assignment_rank"])
        if (selection["protocol_version"] != "acrin-dev-selection-v1"
                or design["protocol_version"] != "acrin-dev-draw-v1" or design["split"] != "dev"
                or not re.fullmatch(r"[0-9a-f]{64}", design["seed_sha256"])
                or artifacts.keys() != {"dev_tasks.jsonl", "ACRIN_pilot_A.zip", "ACRIN_pilot_B.zip"}
                or design["dataset_sha256"] != scope.dataset_sha
                or design["scope_sha256"] != scope.subset_sha
                or design["parent_scenarios_sha256"] != scope.parent_scenario_sha
                or selection["design_sha256"] != design_sha
                or any(not re.fullmatch(r"[0-9a-f]{64}", sha) for sha in artifacts.values())
                or not isinstance(ids, list) or not ids or not all(isinstance(sid, str) for sid in ids)
                or type(design["families"]) is not int or design["families"] != len(ids)):
            raise ValueError
        wanted = frozenset(ids)
        rows = [row for sid, row in scope.dev.items() if sid in wanted]
        manifest_sha = hashlib.sha256("".join(scenario_manifest_lines(rows)).encode()).hexdigest()
        if (ids != [row["scenario_id"] for row in rows]
                or len({row["case_family_id"] for row in rows}) != len(ids)
                or selection["selected_scenario_manifest_sha256"] != manifest_sha):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("开发选样的方案、指纹、父清单顺序或一族一截点约束不符。") from None
    return _DevSelection(wanted, tasks_sha, {
        "selection_sha256": selection_sha, "design_sha256": design_sha,
        "selected_scenario_manifest_sha256": manifest_sha,
    }, design)


def _verify_selection(dataset, matrices, scope):
    """Bind both the legacy custom pilot and native frozen-cohort runs to the selected release."""
    sources = dataset.get("source_sha256", {})
    manifest_hashes = {sha for path, sha in sources.items() if Path(path).name == "dataset_manifest.json"}
    if "dataset_manifest_sha256" in dataset:
        manifest_hashes.add(dataset["dataset_manifest_sha256"])
    if (dataset.get("split_filter") != "dev" or manifest_hashes != {scope.dataset_sha}
            or not matrices.keys() <= scope.dev.keys()):
        raise ValueError("先导归档必须绑定同一冻结队列的 dev 划分。")
    for name, checksum in sources.items():
        if Path(name).name == "scenario_manifest.jsonl" and checksum != (scope.subset_sha or scope.parent_scenario_sha):
            raise ValueError("先导归档与所选子集的截点清单指纹不一致，请核对 --scope-manifest。")
    rows = [row for sid, row in scope.dev.items() if sid in matrices]
    if dataset.get("selected_family_count") != len({row["case_family_id"] for row in rows}):
        raise ValueError("先导归档与开发集的病例族计数不一致。")
    if dataset.get("source") == "frozen_cohort":
        selected_sha = hashlib.sha256("".join(scenario_manifest_lines(rows)).encode()).hexdigest()
        if (dataset.get("scenario_manifest_sha256") != scope.parent_scenario_sha
                or dataset.get("selected_scenario_manifest_sha256") != selected_sha):
            raise ValueError("配对运行的截点清单或筛选结果指纹不一致。")


def _verify_input(matrix, row):
    if (row is None or matrix["split"] != "dev" or matrix.get("case_family_id") != row["case_family_id"]
            or matrix.get("frozen_input_sha256") != row["frozen_input_sha256"]):
        raise ValueError("归档截点、病例族或冻结输入指纹与开发集不符。")
    try:
        source = ResearchCase.model_validate(matrix.get("frozen_case"))
        frozen = freeze_context(source, matrix["trigger_event_id"])
    except (WorkflowError, ValidationError):
        raise ValueError("归档缺少有效的开发集冻结材料。") from None
    material = material_from_frozen(frozen)
    if (source != frozen or digest(frozen.model_dump(mode="json")) != row["frozen_input_sha256"]
            or material["input_sha256"] != row["blind_material_sha256"]
            or matrix["visible_events"] != len(frozen.timeline) or material["scenario_id"] != row["scenario_id"]):
        raise ValueError("归档材料与开发集冻结指纹或盲标材料不符。")
    return frozen, material


def _audit_trace(frozen, tid, trace):
    """Recheck stored prompts and reports independently of the recorded pass flag."""
    trigger = frozen.timeline[-1]
    source = frozen.model_copy(update={"timeline": [trigger]}) if tid == "A1" else frozen
    report = trace.get("report") or {}
    calls = trace.get("model_calls") or []
    if (trace.get("temporal_audit_passed") is not True or report.get("trigger_event_id") != trigger.event_id
            or not calls or len(calls) != trace["agent_calls"]):
        return False
    return (audit_temporal_boundary(source, report)["passed"]
            and all(_model_context_matches_source(source, trigger.event_id, call["input"]) for call in calls))


def _audit_methods(frozen, matrix):
    """Check the seven recorded readouts against six trajectories before using their audit flags."""
    methods = {row["method_id"]: row for row in matrix["methods"]}
    if len(matrix["methods"]) != len(_METHODS) or methods.keys() != set(_METHODS):
        raise ValueError("归档未完整保留七种方法的计划读数。")
    trajectories = matrix["trajectories"]
    for mid, method in methods.items():
        tid = "B3" if mid == "B2" else mid
        trace = trajectories[tid]
        decision = trace["pre_gate_decision"] if mid in ("B0", "B1", "B2") else trace["final_decision"]
        if (method["trajectory_id"] != tid or method["status"] != trace["status"]
                or method["execution_source"] != trace["execution_source"]
                or method.get("gate_applied") is not (mid not in ("B0", "B1", "B2"))
                or method.get("selected_agents") != trace["selected_agents"]
                or any(method.get(key, trace[key]) != trace[key] for key in (
                    "valid_opinions", "failed_calls", "pre_gate_decision"))
                or method["final_decision"] != decision
                or method["agent_calls"] != trace["agent_calls"]):
            raise ValueError("方法读数与独立轨迹不一致。")
    passed = {tid for tid, trace in trajectories.items() if _audit_trace(frozen, tid, trace)}
    return methods, passed


def _retry_limits(archive):
    roles = archive.get("role_models", {})
    if roles and set(roles) != set(BENCHMARK_ROLES):
        raise ValueError("归档的角色模型配置不完整。")
    limits = ({role: config.get("transport_retries") for role, config in roles.items()} if roles
              else dict.fromkeys(BENCHMARK_ROLES, archive.get("transport_retries", 1)))
    if any(type(n) is not int or not 1 <= n <= 4 for n in limits.values()):
        raise ValueError("归档的传输重试次数无效。")
    return limits


def _verify_trace(trace, tid, archive, matrix, retry_limits):
    """Recompute the retained meter from individual HTTP attempts and decisions from the report."""
    report = trace.get("report") or {}
    hints = archive.get("rule_hints_mode", "on")
    if (trace["trajectory_id"] != tid or trace["execution_source"] != archive["execution_source"]
            or trace.get("rule_hints_mode", "on") != hints
            or trace["status"] != report.get("status")
            or any(op["decision"] not in tuple(Decision) for op in report["final_opinions"])
            or (trace["final_decision"] is not None and trace["final_decision"] not in tuple(Decision))
            or (trace["status"] == "completed" and None in (trace["pre_gate_decision"], trace["final_decision"]))
            or trace["pre_gate_decision"] != _plurality(report["final_opinions"])
            or trace["final_decision"] != report["final_decision"]):
        raise ValueError("轨迹身份、实验设置、状态或决定与原始报告不符。")
    calls = trace["model_calls"]
    selected = ["general_reviewer"] if tid == "B0" else report["routing"]["selected_agents"]
    phases = [(role, "initial") for role in selected]
    phases.extend((entry["agent_id"], "discussion") for entry in report["discussion_records"])
    # A provider response can be rejected later by the workflow's output validation.
    successful = {(item["agent_id"], "initial") for item in report["initial_opinions"]}
    successful.update((entry["agent_id"], "discussion") for entry in report["discussion_records"]
                      if entry["after"] is not None)
    failures = len(calls) - len(successful)
    valid = len(report["final_opinions"])
    expected_status = "failed" if not valid else "incomplete" if failures else "completed"
    if (trace["input_trigger_event_id"] != matrix["trigger_event_id"]
            or trace["input_case_version"] != matrix["case_version"]
            or trace["visible_events"] != (1 if tid == "A1" else matrix["visible_events"])
            or trace["selected_agents"] != selected
            or phases != [(call["agent_id"], call["phase"]) for call in calls]
            or not successful.issubset(phases)
            or any(call["error_code"] is not None and (call["agent_id"], call["phase"]) in successful for call in calls)
            or trace["valid_opinions"] != valid or trace["failed_calls"] != failures
            or trace["status"] != expected_status
            or (tid != "B0" and any(report["metrics"][k] != trace[k] for k in (
                "agent_calls", "llm_calls", "retry_count", "prompt_tokens", "completion_tokens")))):
        raise ValueError("轨迹的截点、专科调用、完成状态或用量与报告不一致。")
    attempts = []
    not_sent = 0
    if "execution_plan_sha256" in archive:
        try:
            check_trace_execution(archive, trace)
        except (KeyError, TypeError, AttributeError, IndexError, OverflowError):
            raise ValueError("执行归档缺少可核对的请求配置或有效意见。") from None
    for call in calls:
        context = call["input"]
        if (any(call[key] != context[key] for key in ("agent_id", "phase"))
                or any((key in context) != (hints == "on") for key in RULE_HINT_KEYS)):
            raise ValueError("模型输入与归档角色、调用阶段或规则提示设置不符。")
        records = call.get("http_attempts")
        if call["error_code"] in BEFORE_HTTP:
            if records != [] or call.get("first_attempt_candidate") is not None:
                raise ValueError("发送前失败的角色不能有 HTTP 请求或候选意见。")
            not_sent += 1
            continue
        if not isinstance(records, list) or not records or any(
                type(item.get("attempt")) is not int or item["attempt"] != i for i, item in enumerate(records, 1)):
            raise ValueError("模型请求明细缺失或尝试编号不连续。")
        if "execution_plan_sha256" not in archive and any("request_settings_sha256" in r for r in records):
            raise ValueError("带请求配置摘要的归档缺少开发执行计划。")
        if call["agent_id"] not in retry_limits or len(records) > 1 + retry_limits[call["agent_id"]]:
            raise ValueError("模型请求次数超出该角色的重试上限。")
        attempts.extend(records)
    if (len(attempts) != trace["llm_calls"] or len(attempts) - (len(calls) - not_sent) != trace["retry_count"]
            or len(calls) != trace["agent_calls"]):
        raise ValueError("轨迹调用次数与模型请求明细不一致。")
    for side in ("prompt", "completion"):
        values = [item[f"{side}_tokens"] for item in attempts if item[f"{side}_tokens"] is not None]
        if (any(type(value) is not int or value < 0 for value in values)
                or len(values) != trace[f"{side}_usage_requests"] or sum(values) != trace[f"known_{side}_tokens"]):
            raise ValueError("轨迹回执或用量与模型请求明细不一致。")


def _reconcile_attempts(archive):
    """Rebuild cumulative cost including superseded attempts, and bind each latest meter to its trace."""
    result_keys = {"plan_sha256", "batch_status", "scenario_count", "suite_metrics", "max_requests",
                   "attempt_history", "checkpoint", "matrices"}
    plan = {k: v for k, v in archive.items() if k not in result_keys}
    if digest(plan) != archive.get("plan_sha256"):
        raise ValueError("先导归档的执行计划与原始指纹不一致。")
    history = archive.get("attempt_history")
    if not isinstance(history, list) or not history:
        raise ValueError("先导规划需要含逐次尝试账本的配对归档。")
    retry_limits = _retry_limits(archive)
    specialist_limit = max(n for role, n in retry_limits.items() if role != "general_reviewer")
    latest, durations = {}, defaultdict(float)
    for number, attempt in enumerate(history, 1):
        sid, tid = attempt["scenario"], attempt["trajectory"]
        previous = latest.get((sid, tid))
        usage = attempt["usage"]
        if (sid not in archive["matrices"] or tid not in TRAJECTORY_SETTINGS or attempt["id"] != number
                or any(type(attempt[k]) is not int for k in ("id", "number", "slots", "unconfirmed"))
                or not 0 <= attempt["unconfirmed"] <= attempt["slots"]
                or attempt["state"] not in {"completed", "failed", "interrupted", "paused"}
                or (previous and previous["state"] == "completed")
                or type(usage["llm_calls"]) is not int or type(usage["retry_count"]) is not int
                or attempt["number"] != (previous["number"] + 1 if previous else 1)
                or attempt["slots"] != usage["llm_calls"] or not 0 <= usage["retry_count"] <= attempt["slots"]):
            raise ValueError("归档的尝试编号、轨迹或请求数不一致。")
        # Superseded attempts only retain counters. Every retry still needs an initial request.
        retry_limit = retry_limits["general_reviewer"] if tid == "B0" else specialist_limit
        if usage["retry_count"] > (attempt["slots"] - usage["retry_count"]) * retry_limit:
            raise ValueError("归档尝试账本的重试数超出初始请求可用的上限。")
        for side in ("prompt", "completion"):
            covered = usage[f"{side}_usage_requests"]
            tokens = usage[f"known_{side}_tokens"]
            complete = covered == attempt["slots"] and covered > 0
            if (type(covered) is not int or type(tokens) is not int
                    or not 0 <= covered <= attempt["slots"] - attempt["unconfirmed"]
                    or tokens < 0 or (covered == 0 and tokens != 0)
                    or usage[f"{side}_tokens"] != (tokens if complete else None)):
                raise ValueError("归档的已知用量与回执数不一致。")
        elapsed = datetime.fromisoformat(attempt["ended"]) - datetime.fromisoformat(attempt["started"])
        if elapsed.total_seconds() < 0:
            raise ValueError("归档尝试的结束时间早于开始时间。")
        durations[sid] += elapsed.total_seconds() * 1000
        latest[sid, tid] = attempt
    for sid, matrix in archive["matrices"].items():
        if set(matrix["trajectories"]) != TRAJECTORY_SETTINGS.keys():
            raise ValueError("归档缺少独立轨迹或出现额外轨迹。")
        for tid, trace in matrix["trajectories"].items():
            _verify_trace(trace, tid, archive, matrix, retry_limits)
            attempt = latest.get((sid, tid))
            state = "completed" if trace["status"] == "completed" else "failed"
            if (not attempt or attempt["state"] != state or trace["status"] not in _STATUSES
                    or any(trace.get(key) != val for key, val in attempt["usage"].items())):
                raise ValueError("最新轨迹与逐次尝试的状态或用量不符。")
        latest_meter = aggregate_usage_meters(matrix["trajectories"].values())
        if any(matrix["suite_metrics"].get(k) != v for k, v in latest_meter.items()):
            raise ValueError("截点矩阵与最终保留轨迹用量不符。")
    meter = aggregate_usage_meters(item["usage"] for item in history)
    status = "completed_with_failures" if any(a["state"] == "failed" for a in latest.values()) else "completed"
    if (archive["batch_status"] != status or type(archive.get("max_requests")) is not int
            or archive["max_requests"] < meter["llm_calls"]):
        raise ValueError("批次终态或请求预算与尝试账本不一致。")
    meter["wall_clock_ms"] = round(sum(durations.values()), 2)
    if any(archive["suite_metrics"].get(key) != value for key, value in meter.items()):
        raise ValueError("累计用量或时间与逐次尝试账本不一致。")
    return meter, durations, len(history)


def _projections(counts, repeats, scenarios, usage, settings, budget):
    roles = settings["role_models"]
    if roles and set(roles) != set(BENCHMARK_ROLES):
        raise ValueError("归档的角色模型配置不完整。")
    for config in (roles.values() if roles else [settings]):
        retries = config.get("transport_retries")
        if type(retries) is not int or not 1 <= retries <= 4:
            raise ValueError("归档的传输重试次数无效。")
        limit = config.get("max_output_tokens" if roles else "max_output_tokens_per_request")
        if type(limit) is not int or limit <= 0:
            raise ValueError("归档缺少有效的单次输出上限。")
    per_scenario = default_request_limit_per_scenario(settings)
    projections = []
    for count in counts:
        units = count * repeats
        cap = units * per_scenario
        projections.append({
            "scenario_count": count, "repeat_count": repeats, "planned_trajectories": units * len(TRAJECTORY_SETTINGS),
            "projected_http_attempts": math.ceil(usage["llm_calls"] * units / scenarios),
            "projected_attempt_seconds": round(usage["wall_clock_ms"] * units / scenarios / 1000, 2),
            "projected_known_prompt_tokens": math.ceil(usage["known_prompt_tokens"] * units / scenarios),
            "projected_known_completion_tokens": math.ceil(usage["known_completion_tokens"] * units / scenarios),
            "default_request_limit": cap, "covered_by_request_budget": budget >= cap if budget is not None else None,
        })
    return projections


def _consensus_protocol(reference):
    """Check the declared review chain, without treating matching material hashes as proof of consensus."""
    protocol = reference.get("protocol_version")
    raters = reference.get("resolved_from_annotators")
    if (not isinstance(protocol, str) or not 1 <= len(protocol.strip()) <= 80
            or not isinstance(raters, list) or len(raters) < 2
            or not all(isinstance(rater, str) and 1 <= len(rater.strip()) <= 80 for rater in raters)):
        return None
    raters = [rater.strip() for rater in raters]
    if len(set(raters)) != len(raters):
        return None
    source = reference.get("reference_source")
    reviewer = reference.get("adjudicator_id")
    if source == "unanimous_multi_rater":
        if reviewer is not None or reference["annotator_id"] != ",".join(raters):
            return None
    elif source in (None, "adjudicated_consensus"):
        # Workbench adjudication exports can omit reference_source.
        if not isinstance(reviewer, str) or reviewer.strip() != reference["annotator_id"] or reviewer.strip() in raters:
            return None
    else:
        return None
    return protocol.strip()


def _protocol_gate(report, protocol_path, blockers, holdout_sizes):
    """Only check the signed-off plan's declared bindings. Access to test material stays with the reviewer."""
    plan_hash = digest(report)
    protocol_hash = None
    selection = {}
    if protocol_path is None:
        blockers.append("protocol_and_test_references_not_locked")
    else:
        raw = protocol_path.read_bytes()
        protocol = json.loads(raw, object_pairs_hook=_unique_archive_keys)
        protocol_hash = hashlib.sha256(raw).hexdigest()
        if not isinstance(protocol, dict) or protocol.get("pilot_plan_sha256") != plan_hash:
            raise ValueError("冻结方案与本次先导计划指纹不一致。")
        count = protocol.get("scenario_count")
        if type(count) is not int or not any(p["scenario_count"] == count and p["covered_by_request_budget"]
                                             for p in report["projections"]):
            blockers.append("selected_scale_not_budgeted")
        if type(count) is int and count > report["precision"]["available_holdout_scenarios"]:
            blockers.append("selected_scale_exceeds_holdout")
        families = protocol.get("family_count")
        if (type(families) is not int or type(count) is not int
                or not 1 <= families <= min(count, report["precision"]["available_holdout_families"])):
            blockers.append("invalid_selected_family_count")
        elif count > sum(holdout_sizes[:families]):
            blockers.append("selected_scale_exceeds_family_capacity")
        else:
            # This is a planning bound, not a guarantee that all selected families will be evaluable.
            selection["selected_scale"] = {
                "scenario_count": count, "family_count": families,
                "paired_half_width_upper_at_full_coverage": round(_Z95 / math.sqrt(families), 6),
                "meets_worst_case_precision": families >= report["precision"]["worst_case_paired_difference_families"],
            }
        for key in ("test_reference_sha256", "prompt_sha256", "scoring_sha256", "sample_manifest_sha256", "code_commit"):
            fingerprint = protocol.get(key)
            length = 40 if key == "code_commit" else 64
            if (not isinstance(fingerprint, str) or not re.fullmatch(f"[0-9a-f]{{{length}}}", fingerprint)
                    or len(set(fingerprint)) == 1):
                blockers.append("missing_" + key)
        if protocol.get("reviewer_approval") is not True:
            blockers.append("missing_reviewer_approval")
        for key in ("primary_endpoint", "secondary_endpoints", "exclusion_rules", "stopping_rules",
                    "missing_output_policy", "sample_size_rationale", "repeat_rationale"):
            if not isinstance(protocol.get(key), str) or not protocol[key].strip():
                blockers.append("missing_" + key)
    return {**selection, "status": "locked" if blockers else "ready_for_independent_review",
            "pilot_plan_sha256": plan_hash, "protocol_sha256": protocol_hash, "blockers": blockers}


def build_pilot_plan(cohort: Path, archives: list[Path], *, planned_scenarios=(60, 100), repeats=1,
                     target_half_width=0.10, request_budget=None, annotations_path: Path | None = None,
                     protocol_path: Path | None = None, scope_manifest: Path | None = None,
                     selection_path: Path | None = None, expected_selection_sha256: str | None = None,
                     expected_run_binding_sha256: str | None = None,
                     expected_execution_plan_sha256: str | None = None,
                     review_tasks_path: Path | None = None, rater_csvs: list[Path] | None = None,
                     adjudication_csv: Path | None = None, expected_report_sha256: str | None = None) -> dict:
    """Recompute pilot resources and paired denominators. This report cannot unlock or execute a test run."""
    if not archives or not planned_scenarios or any(type(n) is not int or n < 1 for n in (*planned_scenarios, repeats)):
        raise ValueError("需要先导归档、正整数截点数与重复次数。")
    if not 0 < target_half_width < 1 or (request_budget is not None and
                                        (type(request_budget) is not int or request_budget < 0)):
        raise ValueError("目标半宽应在 0 与 1 之间，请求预算应为非负整数。")
    if (selection_path is None) != (expected_selection_sha256 is None):
        raise ValueError("--selection 与 --expected-selection-sha256 必须同时指定。")
    if (expected_run_binding_sha256 is not None or expected_execution_plan_sha256 is not None) and selection_path is None:
        raise ValueError("核对运行前摘要须提供 --selection 和选样原件摘要。")
    scope = _development_index(cohort, scope_manifest)
    selection = _dev_selection(selection_path, expected_selection_sha256, scope) if selection_path is not None else None
    refs, reference_sha = {}, None
    replay = None
    verify_originals = any(value is not None for value in (
        review_tasks_path, rater_csvs, adjudication_csv, expected_report_sha256,
    ))
    if verify_originals and (annotations_path is None or review_tasks_path is None or len(rater_csvs or []) < 2):
        raise ValueError("原件复算须同时提供共识文件、盲标任务和至少两份独立初标表。")
    if annotations_path is not None:
        if expected_report_sha256 is not None:
            from .review_replay import load_published_review

            raw, replay = load_published_review(
                tasks_path=review_tasks_path, rater_csvs=rater_csvs, adjudication_csv=adjudication_csv,
                consensus_path=annotations_path, expected_report_sha256=expected_report_sha256,
            )
        else:
            raw = annotations_path.read_bytes()
        refs = parse_annotations_text(raw.decode(), jsonl=annotations_path.suffix.lower() == ".jsonl",
                                      include_review_metadata=True)
        if refs.keys() - scope.dev.keys():
            raise ValueError("先导标注仅接受本次冻结开发集的材料。")
        if selection and refs.keys() != selection.ids:
            raise ValueError("开发参考必须完整且仅覆盖本轮选样截点。")
        reference_sha = hashlib.sha256(raw).hexdigest()
        if verify_originals:
            if any(ref["input_sha256"] != scope.dev[sid]["blind_material_sha256"] for sid, ref in refs.items()):
                raise ValueError("复算所用共识记录须逐条绑定冻结开发任务的材料指纹。")
            if replay is None:
                from .review_replay import verify_review_inputs

                replay = verify_review_inputs(tasks_path=review_tasks_path, rater_csvs=rater_csvs,
                                              adjudication_csv=adjudication_csv, consensus_bytes=raw)
            if selection and replay["tasks_sha256"] != selection.tasks_sha256:
                raise ValueError("初标任务原件与开发选样清单中的任务摘要不符。")
    settings = None
    inputs, meters, traces, durations = [], [], [], []
    method_states = {mid: Counter() for mid in _METHODS}
    families, seen = set(), set()
    routing, reviewed = [], []
    review_protocols = Counter()
    raters, adjudicators = set(), set()
    attempts = annotated = audited = prompts_checked = unconfirmed = 0
    run_binding = None
    execution_sha = None
    selected_usage = None
    for path in archives:
        try:
            archive, entry = _read_archive(path, include_evidence_ablation=False)
        except ValueError:
            # Archive validation can name the offending case. The planner only reports the batch number.
            raise ValueError(f"第 {len(inputs) + 1} 份配对归档校验失败，请核对截点、划分和执行设置。") from None
        _verify_selection(entry["dataset"], archive["matrices"], scope)
        execution_sha = check_execution(entry, expected_execution_plan_sha256)
        if "dev_selection" in entry["dataset"]:
            if selection is None or len(archives) != 1:
                raise ValueError("预先绑定选样的开发归档须单独核对，并提供 --selection 和独立留存的摘要。")
            rows = [row for sid, row in scope.dev.items() if sid in selection.ids]
            run_binding = selection.run_binding(rows, archive["max_requests"])
            if (entry["dataset"]["dev_selection"] != run_binding
                    or entry["dataset"]["scenario_filter"] != [row["scenario_id"] for row in rows]):
                raise ValueError("配对运行预先绑定的名单、顺序或请求限额与选样不一致。")
        if expected_run_binding_sha256 is not None and (
                not run_binding or not isinstance(expected_run_binding_sha256, str)
                or digest(run_binding) != expected_run_binding_sha256.lower()):
            raise ValueError("开发配对归档与独立留存的运行前摘要不符。")
        if selection and not archive["matrices"].keys() <= selection.ids:
            raise ValueError("先导归档含有本轮开发选样范围以外的截点。")
        if seen.intersection(archive["matrices"]):
            raise ValueError("先导归档含有重复截点。")
        if settings is not None and settings != _merge_settings(entry):
            raise ValueError("先导归档的模型、提示词、执行条件或重复序号不一致。")
        settings = _merge_settings(entry)
        meter, elapsed, count = _reconcile_attempts(archive)
        if run_binding:
            _, selected_usage = project_run(archive)
        unconfirmed += sum(attempt["unconfirmed"] for attempt in archive["attempt_history"])
        meters.append(meter)
        attempts += count
        durations.extend(elapsed.values())
        fingerprints = entry.get("implementation_sha256")
        inputs.append({"sha256": entry["results_sha256"], "scenario_count": len(archive["matrices"]),
                       "attempt_count": count, "usage": meter, "code_commit": entry.get("code_commit"),
                       "implementation_digest": digest(fingerprints) if fingerprints else None})
        for sid, matrix in archive["matrices"].items():
            frozen, material = _verify_input(matrix, scope.dev[sid])
            family = matrix["case_family_id"]
            families.add(family)
            seen.add(sid)
            methods, passed = _audit_methods(frozen, matrix)
            trajectories = matrix["trajectories"]
            traces.extend(trajectories.values())
            for mid, method in methods.items():
                method_states[mid][method["status"]] += 1
            audited += len(passed)
            prompts_checked += sum(len(trajectories[tid]["model_calls"]) for tid in passed)
            eligible = {tid for tid in passed if trajectories[tid]["status"] == "completed"}
            if {"A3", "B3"} <= eligible:
                routing.append((family, methods["A3"]["agent_calls"] - methods["B3"]["agent_calls"]))
            if sid in refs:
                reference = refs[sid]
                if not reference.get("input_sha256"):
                    raise ValueError("先导参考需要绑定盲标材料指纹。")
                validate_reference(material, reference)
                annotated += 1
                if protocol := _consensus_protocol(reference):
                    review_protocols[protocol] += 1
                    raters.update(name.strip() for name in reference["resolved_from_annotators"])
                    if reference.get("adjudicator_id"):
                        adjudicators.add(reference["adjudicator_id"].strip())
                required = set(reference["required_agents"])
                source = next((s for s in frozen.provenance if not s.synthetic), frozen.provenance[0])
                b3, a3 = trajectories["B3"], trajectories["A3"]
                reviewed.append(pilot_endpoints.ReviewedPair(
                    family=family, source=source.source_name, trigger_event_type=frozen.timeline[-1].event_type,
                    expected_decision=reference["expected_decision"],
                    b2=b3["pre_gate_decision"], b3=b3["final_decision"], status=b3["status"],
                    audited="B3" in passed, a3_eligible="A3" in eligible,
                    call_saving=a3["agent_calls"] - b3["agent_calls"], required=len(required),
                    b3_hits=len(required.intersection(b3["selected_agents"])),
                    a3_hits=len(required.intersection(a3["selected_agents"])),
                ))

    if selection and seen != selection.ids:
        raise ValueError("先导归档未覆盖本轮开发选样的全部截点。")
    cumulative = aggregate_usage_meters(meters)
    cumulative["wall_clock_ms"] = round(sum(m["wall_clock_ms"] for m in meters), 2)
    latest = aggregate_usage_meters(traces)
    total = len(traces)
    route_stats = pilot_endpoints.summarize_pairs(routing)
    analysis = pilot_endpoints.analyze_references(reviewed)
    primary = analysis["overall"]["false_pass"]
    safety_stats = {key: primary[key] for key in (
        "paired_scenarios", "eligible_families", "mean_family_difference", "between_family_sd",
    )}
    projections = _projections(planned_scenarios, repeats, len(seen), cumulative, settings, request_budget)
    blockers = []
    if execution_sha and expected_execution_plan_sha256 is None:
        blockers.append("execution_plan_not_verified")
    if settings["execution_source"] != "provider_http":
        blockers.append("simulated_or_unknown_source")
    if not scope.holdout_families:
        blockers.append("empty_holdout")
    if unconfirmed:
        blockers.append("unconfirmed_http_attempts")
    if audited != total:
        blockers.append("temporal_audit_incomplete")
    if annotated != len(seen):
        blockers.append("independent_dev_references_incomplete")
    elif replay is None:
        blockers.append("review_originals_not_replayed")
    elif selection and not replay.get("agreement_report_sha256"):
        blockers.append("selection_review_report_not_verified")
    if review_protocols.total() != annotated:
        blockers.append("reference_consensus_unverified")
    if len(review_protocols) > 1:
        blockers.append("mixed_reference_protocols")
    if raters & adjudicators:
        blockers.append("overlapping_review_roles")
    if safety_stats["eligible_families"] < 2:
        blockers.append("insufficient_paired_families_for_primary_variance")
    if route_stats["eligible_families"] < 2:
        blockers.append("insufficient_paired_families_for_routing_variance")
    if request_budget is None or not any(p["covered_by_request_budget"] for p in projections):
        blockers.append("request_budget_missing_or_insufficient")
    if any(item["implementation_digest"] is None for item in inputs):
        blockers.append("missing_implementation_fingerprint")
    if len({(item["code_commit"], item["implementation_digest"]) for item in inputs}) > 1:
        blockers.append("pilot_implementation_drift")
    report = {
        "protocol_version": "mdt-g05-planning-v1", "dataset_manifest_sha256": scope.dataset_sha,
        "scope_manifest_sha256": scope.subset_sha, "scope_dev_scenarios": len(scope.dev),
        "scope_dev_families": len({row["case_family_id"] for row in scope.dev.values()}),
        "source_archives": inputs, "settings": settings, "annotations_sha256": reference_sha,
        "scenario_count": len(seen), "family_count": len(families), "annotated_scenarios": annotated,
        "test_scenarios_evaluated": 0, "attempt_count": attempts, "unconfirmed_http_attempts": unconfirmed,
        "latest_trajectory_count": total,
        "temporal_audit_passed": audited, "verified_model_inputs": prompts_checked,
        "trajectory_status_counts": dict(Counter(t["status"] for t in traces)),
        "method_status_counts": {mid: dict(states) for mid, states in method_states.items()},
        "cumulative_usage": cumulative, "latest_usage": latest,
        "attempt_time_per_scenario_ms": {"mean": round(mean(durations), 2),
                                         "sd": round(stdev(durations), 2) if len(durations) > 1 else None},
        "routing_A3_minus_B3_agent_calls": route_stats,
        "primary_B2_minus_B3_false_pass": {**safety_stats, "planned_reference_non_ready": primary["planned_scenarios"]},
        "precision": {
            "confidence_level": 0.95, "target_half_width": target_half_width,
            "available_holdout_families": scope.holdout_families,
            "available_holdout_scenarios": scope.holdout_scenarios,
            "paired_half_width_upper_at_full_coverage": (
                round(_Z95 / math.sqrt(scope.holdout_families), 6) if scope.holdout_families else None
            ),
            "worst_case_single_proportion_families": math.ceil((_Z95 * 0.5 / target_half_width) ** 2),
            "worst_case_paired_difference_families": math.ceil((_Z95 / target_half_width) ** 2),
            "pilot_sd_paired_difference_families": (
                math.ceil((_Z95 * safety_stats["between_family_sd"] / target_half_width) ** 2)
                if safety_stats["between_family_sd"] else None
            ),
        },
        "request_budget": request_budget, "projections": projections,
    }
    if selection:
        report["dev_selection"] = run_binding or selection.binding
    if execution_sha:
        report["execution_plan_sha256"] = execution_sha
        report["external_execution_plan_checked"] = expected_execution_plan_sha256 is not None
    if selected_usage is not None:
        report["execution_by_cell"] = selected_usage["execution_by_cell"]
        if selected_usage.get("failed_before_http"):
            report["failed_before_http"] = selected_usage["failed_before_http"]
    if annotations_path is not None:
        analysis["implementation_sha256"] = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (Path(__file__), Path(pilot_endpoints.__file__))
        }
        report["reference_analysis"] = analysis
        if replay is not None:
            report["review_replay"] = replay
        report["review_provenance"] = {
            "consensus_records": review_protocols.total(), "unverified_records": annotated - review_protocols.total(),
            "protocol_count": len(review_protocols),
        }
    report["unseal_gate"] = _protocol_gate(report, protocol_path, blockers, scope.holdout_sizes)
    return report
