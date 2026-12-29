"""Offline scoring of recorded LLM matrices against a separate reference export."""

from collections import Counter
from collections.abc import Sequence
import hashlib
import json
from pathlib import Path
import re

from pydantic import ValidationError

from . import blind_review, evaluation, pilot_endpoints
from .cohort_freeze import inside_frozen_cohort, replay_frozen_split
from .cohort_split import scenario_manifest_lines
from .engine import WorkflowError, _review_input, detect_conflicts, freeze_context, route_case, source_conflicts
from .experiments import SCENARIO_ID, digest, export_paper_artifacts, load_cases, parse_annotations_text
from .llm_benchmark import TRAJECTORY_SETTINGS, _extract_conflict_keys, _plurality, aggregate_usage_meters
from .pilot_execution import check_execution
from .pilot_run_audit import check_binding, project_run
from .provider_config import canonical_url
from .schemas import ROLES, ResearchCase


def _unique_archive_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("归档 JSON 含有重复键。")
        result[key] = value
    return result


def _original_cases(dataset, matrices, frozen_cohort, inputs):
    """Reconstruct earlier batches, which did not embed their input snapshots."""
    source = dataset.get("source")
    if source == "frozen_cohort":
        if frozen_cohort is None:
            raise ValueError("这份旧归档需用 --frozen-cohort 和原始 --cohort-input 复核冻结材料。")
        cases, manifest, rows = replay_frozen_split(frozen_cohort, inputs, dataset.get("split_filter"))
        if "scenario_filter" in dataset:
            rows = [row for row in rows if row["scenario_id"] in matrices]
        manifest_hash = hashlib.sha256((frozen_cohort / "dataset_manifest.json").read_bytes()).hexdigest()
        selected_hash = hashlib.sha256("".join(scenario_manifest_lines(rows)).encode()).hexdigest()
        if (manifest_hash != dataset.get("dataset_manifest_sha256")
                or manifest["scenario_manifest_sha256"] != dataset.get("scenario_manifest_sha256")
                or selected_hash != dataset.get("selected_scenario_manifest_sha256")
                or {row["scenario_id"] for row in rows} != matrices.keys()):
            raise ValueError("提供的冻结队列或截点清单与归档指纹不一致。")
        for row in rows:
            matrix = matrices[row["scenario_id"]]
            if any(matrix.get(key) != row[key] for key in ("case_family_id", "frozen_input_sha256")):
                raise ValueError("归档的病例族或输入指纹与冻结队列不一致。")
    else:
        if frozen_cohort is not None or len(inputs) != (0 if source == "seed" else 1):
            raise ValueError("重建旧归档时，seed 使用内置病例；单个外部来源需要原始 --cohort-input。")
        if source not in {"seed", "research_json", "tcia_nsclc_csv", "tcga_cbioportal_tsv", "synthea_csv"}:
            raise ValueError("旧批次的病例来源未知。")
        limit = dataset.get("requested_limit")
        if type(limit) is not int or limit < 1:
            raise ValueError("旧归档缺少有效的病例上限。")
        cases, summary = load_cases(source, inputs[0] if inputs else None, limit)
        source_summary = {key: value for key, value in dataset.items() if key not in {
            "scenario_filter", "selected_scenario_count", "split_filter",
        }}
        if summary != source_summary:
            raise ValueError("重建的病例来源、版本或文件指纹与归档不符。")
    return {(case.case_id, case.version): case for case in cases}


def derive_evidence_ablation_row(matrix: dict) -> dict:
    """Replay the observed B3 call schedule with first-attempt evidence checks disabled.

    Retain recorded recoveries for schema and role failures. When only evidence
    validation blocked a candidate, its decision and sanitized missing fields
    can be replayed. The archive omits claim values and responses to alternative
    discussion prompts, so only observable conflicts enter the replay gate.
    """
    row = {"method_id": "A5", "evidence_check": "off", "gate_applied": True, "status": "not_applicable"}
    trajectories = matrix.get("trajectories")
    b3 = trajectories.get("B3") if isinstance(trajectories, dict) else None
    calls = b3.get("model_calls") if isinstance(b3, dict) else None
    if not isinstance(calls, list) or not calls or any(
        not isinstance(call, dict) or not isinstance(call.get("first_attempt_candidate"), dict) for call in calls
    ):
        return {**row, "reason": "missing_first_attempt_candidate"}

    report = b3.get("report")
    if not isinstance(report, dict):
        return {**row, "reason": "missing_archived_call_context"}
    snapshot = matrix.get("frozen_case") or report.get("case_snapshot")
    trigger_id = matrix.get("trigger_event_id")
    try:
        frozen = freeze_context(ResearchCase.model_validate(snapshot), trigger_id)
    except (ValidationError, WorkflowError):
        return {**row, "reason": "missing_frozen_gate_input"}

    selected = route_case(frozen, trigger_id, routing_mode="event")["selected_agents"]
    recorded_selected = b3.get("selected_agents") or (report.get("routing") or {}).get("selected_agents")
    discussions = report.get("discussion_records", [])
    if (recorded_selected != selected or not isinstance(discussions, list)
            or any(not isinstance(record, dict) or "after" not in record for record in discussions)):
        return {**row, "reason": "missing_archived_call_context"}
    participants = [record.get("agent_id") for record in discussions]
    call_schedule = [(call.get("phase"), call.get("agent_id")) for call in calls]
    expected_schedule = [("initial", role) for role in selected] + [("discussion", role) for role in participants]
    if participants != [role for role in selected if role in participants] or call_schedule != expected_schedule:
        return {**row, "reason": "missing_archived_call_context"}

    review_input = _review_input(frozen)
    registry = review_input["evidence_registry"]
    evidence_ids = {item["evidence_id"] for item in registry}
    recorded_opinions = {
        **{("initial", op["agent_id"]): op for op in report.get("initial_opinions", [])},
        **{("discussion", rec["agent_id"]): rec["after"] for rec in discussions},
    }
    final: dict[str, dict] = {}
    accepted_without_evidence_check = failed_calls = 0
    for call in calls:
        role, phase = call["agent_id"], call["phase"]
        candidate = call["first_attempt_candidate"]
        opinion = recorded_opinions.get((phase, role))
        if (candidate.get("schema_valid") is True and candidate.get("agent_id_matched") is True
                and candidate.get("error_kind") in ("invalid_role_or_evidence", "unsupported_claim")
                and candidate.get("decision") in evaluation.THREE_CLASSES):
            opinion = {
                "agent_id": role,
                "decision": candidate["decision"],
                "evidence_ids": sorted(evidence_ids.intersection(candidate.get("valid_evidence_ids", []))),
                "claims": [],
                "missing_information": candidate.get("missing_information", []),
            }
            accepted_without_evidence_check += 1
        if opinion is None:
            failed_calls += 1
            final.pop(role, None)
        else:
            final[role] = opinion

    opinions = [final[role] for role in selected if role in final]
    conflicts = detect_conflicts(opinions, source_conflicts(frozen, selected), frozen=frozen)
    missing = set(review_input["missing_information"]) | {
        field for opinion in opinions for field in opinion["missing_information"]
    }
    decisions = {opinion["decision"] for opinion in opinions}
    complete = len(opinions) == len(selected) and not failed_calls
    if not complete or conflicts or "DEFER_DECISION" in decisions:
        final_decision = "DEFER_DECISION"
    elif missing or "NEED_MORE_INFORMATION" in decisions:
        final_decision = "NEED_MORE_INFORMATION"
    else:
        final_decision = "READY_FOR_REVIEW"

    cited = {key for opinion in opinions for key in opinion["evidence_ids"]} & evidence_ids
    b3_cited = {key for opinion in report.get("final_opinions", []) for key in opinion["evidence_ids"]} & evidence_ids
    conflict_keys = _extract_conflict_keys({"unresolved_conflicts": conflicts, "evidence_registry": registry})
    b3_conflict_keys = _extract_conflict_keys(report)
    b3_decision = b3.get("final_decision", report.get("final_decision"))
    return {
        **row,
        "status": "derived",
        "pre_gate_decision": _plurality(opinions),
        "final_decision": final_decision,
        "b3_decision": b3_decision,
        "decision_diverged": final_decision != b3_decision,
        "cited_evidence_ids": sorted(cited),
        "cited_evidence_diverged": cited != b3_cited,
        "conflict_fact_keys": conflict_keys,
        "conflict_fact_keys_diverged": conflict_keys != b3_conflict_keys,
        "missing_count": len(missing),
        "unresolved_conflicts": len(conflicts),
        "valid_opinions": len(opinions),
        "failed_calls": failed_calls,
        "accepted_without_evidence_check": accepted_without_evidence_check,
    }


_PAPER_FILES = ("scores.csv", "error_analysis.csv", "ablation_table.tex", "statistics_summary.json")
_MODEL_FIELDS = ("model", "provider", "base_url", "response_format_mode", "thinking_mode", "prompt_version",
                 "temperature", "max_output_tokens_per_request", "timeout_seconds", "transport_retries")
_ROLE_FIELDS = (*_MODEL_FIELDS, "max_output_tokens")
_USAGE_FIELDS = (*aggregate_usage_meters([]), "wall_clock_ms")
_SOURCE_FIELDS = ("protocol_version", "batch_status", "plan_sha256", "code_commit", *_MODEL_FIELDS,
                  "repeat_index", "rule_hints_mode", "interleave_methods", "interleave_seed", "heterogeneous_roles")


def _scalars(record, fields):
    """Only copy scalar metadata; archives can contain provider payloads in unrelated fields."""
    return {key: record[key] for key in fields if key in record and
            (record[key] is None or type(record[key]) in (bool, int, float, str))}


def _checked_dev_selection(archive):
    """Only forward known digest fields and the locked request limit to a scoring pack."""
    dataset = archive["dataset"]
    binding = dataset["dev_selection"]
    rows = archive.get("scenarios")
    try:
        check_binding(archive, rows)
    except (TypeError, KeyError, AttributeError):
        raise ValueError("开发选样归档缺少可核对的截点信息。") from None
    if type(archive.get("max_requests")) is not int or binding["request_limit"] != archive["max_requests"]:
        raise ValueError("开发选样绑定的请求限额与归档不符。")
    # The runner adds only the method order to the frozen row. Preserve and
    # recheck every original field, even if the archive plan itself was rehashed.
    original = [{k: v for k, v in row.items() if k != "trajectory_execution_order"} for row in rows]
    row_sha = hashlib.sha256("".join(scenario_manifest_lines(original)).encode()).hexdigest()
    if row_sha != binding["selected_scenario_manifest_sha256"]:
        raise ValueError("开发选样归档中的冻结截点字段发生变化。")
    return binding


def _archive_metadata(archive):
    fields = _scalars(archive, _SOURCE_FIELDS)
    for alias in ("max_tokens", "max_output_tokens"):
        if alias in archive:
            limit = archive[alias]
            if type(limit) is not int or fields.setdefault("max_output_tokens_per_request", limit) != limit:
                raise ValueError("归档的输出 token 上限不一致。")
    dataset = archive["dataset"]
    fields["dataset"] = _scalars(dataset, (
        "source", "split_filter", "dataset_version", "batch_id", "mapping_version", "source_name",
        "artifact_name", "artifact_sha256", "byte_count", "requested_limit", "case_count", "event_count",
        "unplaced_count", "rejected_count", "dataset_manifest_sha256", "scenario_manifest_sha256",
        "selected_scenario_manifest_sha256", "selected_scenario_count", "selected_family_count",
        "cohort_scenario_count", "cohort_family_count",
    ))
    if "dev_selection" in dataset:
        fields["dataset"]["dev_selection"] = _checked_dev_selection(archive)
    if check_execution(archive) is not None:
        # check_execution validates exact keys and values before any nested metadata leaves the archive.
        fields.update({k: archive[k] for k in (
            "execution_plan_sha256", "execution_controls", "runtime", "withheld_rule_hint_keys",
        )})
    if "scenario_filter" in dataset:
        fields["dataset"]["scenario_filter"] = dataset["scenario_filter"]
    for key, container, dest in (("implementation_sha256", archive, fields),
                                 ("source_sha256", dataset, fields["dataset"])):
        if key in container and isinstance(container[key], dict):
            dest[key] = {name: sha for name, sha in container[key].items()
                         if isinstance(sha, str) and len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)}
    if "suite_metrics" in archive:
        if not isinstance(archive["suite_metrics"], dict):
            raise ValueError("归档用量记录无效。")
        fields["suite_metrics"] = {k: v for k, v in archive["suite_metrics"].items() if k in _USAGE_FIELDS
                                   and (v is None or type(v) in (int, float))}
    if "role_models" in archive:
        roles = archive["role_models"]
        if not isinstance(roles, dict) or any(role not in (*ROLES, "general_reviewer") or not isinstance(cfg, dict)
                                              for role, cfg in roles.items()):
            raise ValueError("归档角色模型配置无效。")
        fields["role_models"] = {role: _scalars(config, _ROLE_FIELDS) for role, config in roles.items()}
    for config in (fields, *fields.get("role_models", {}).values()):
        if config.get("base_url") is not None:
            if not isinstance(config["base_url"], str):
                raise ValueError("归档的模型服务地址无效。")
            canonical_url(config["base_url"])
    return fields


def _read_archive(path, include_evidence_ablation):
    raw = path.read_bytes()
    archive = json.loads(raw, object_pairs_hook=_unique_archive_keys)
    if not isinstance(archive, dict) or archive.get("protocol_version") not in {
        "llm-paired-batch-v1", "llm-paired-batch-v2",
    }:
        raise ValueError("请提供配对批次归档 llm_paired_results.json。")
    matrices = archive.get("matrices")
    dataset = archive.get("dataset")
    if (not isinstance(matrices, dict) or not matrices or not all(isinstance(m, dict) for m in matrices.values())
            or type(archive.get("scenario_count")) is not int or archive["scenario_count"] != len(matrices)
            or not isinstance(dataset, dict) or type(dataset.get("selected_scenario_count", 0)) is not int
            or dataset.get("selected_scenario_count", len(matrices)) != len(matrices)):
        raise ValueError("归档的计划截点数、结果矩阵或队列记录不完整。")
    legacy = archive["protocol_version"] == "llm-paired-batch-v1"
    if archive.get("batch_status", "completed" if legacy else None) not in {"completed", "completed_with_failures"}:
        raise ValueError("归档尚有未到达终态的计划轨迹，请先恢复批次。")
    if archive.get("execution_mode", "llm" if legacy else None) != "llm":
        raise ValueError("归档执行模式必须为 llm。")
    source = archive.get("execution_source", "unknown")
    if source not in {"provider_http", "injected_transport", "unknown"}:
        raise ValueError("归档的模型执行来源未知。")
    split_filter = dataset.get("split_filter")
    if archive.get("rule_hints_mode", "on") not in ("on", "off") or type(archive.get("interleave_methods", False)) is not bool:
        raise ValueError("归档的规则提示或交错设置无效。")
    if include_evidence_ablation and dataset.get("source") == "frozen_cohort" and split_filter != "dev":
        raise ValueError("A5 证据消融只允许对冻结队列的 dev 划分评分。")
    if "scenario_filter" in dataset:
        wanted = dataset["scenario_filter"]
        if (not isinstance(wanted, list) or not all(isinstance(sid, str) for sid in wanted)
                or len(wanted) != len(matrices) or set(wanted) != matrices.keys()):
            raise ValueError("归档的筛选截点与结果索引不一致。")
    planned = {}
    if "scenarios" in archive:
        rows = archive["scenarios"]
        if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("scenario_id"), str)
                                                 for row in rows):
            raise ValueError("归档的截点清单无效。")
        planned = {row["scenario_id"]: row for row in rows}
        if len(rows) != len(matrices) or planned.keys() != matrices.keys():
            raise ValueError("归档的截点清单与结果索引不一致。")
    for sid, matrix in matrices.items():
        match = SCENARIO_ID.fullmatch(sid)
        if not match:
            raise ValueError("归档场景编号无效。")
        case_id, version, trigger = match.groups()
        if (matrix.get("case_id"), matrix.get("case_version"), matrix.get("trigger_event_id")) != (
                case_id, int(version), trigger):
            raise ValueError(f"{sid} 的矩阵身份与归档索引不一致。")
        if matrix.get("execution_mode") != "llm" or matrix.get("execution_source", source) != source:
            raise ValueError(f"{sid} 的执行来源与归档不一致。")
        matrix["execution_source"] = source
        plan_row = planned.get(sid, {})
        for key in ("case_id", "case_version", "trigger_event_id", "case_family_id", "frozen_input_sha256",
                    "trajectory_execution_order"):
            if key in plan_row and key in matrix and matrix[key] != plan_row[key]:
                raise ValueError(f"{sid} 的矩阵与同一病例版本的计划信息不一致。")
        for key in ("rule_hints_mode", "interleave_methods", "interleave_seed", "heterogeneous_roles"):
            if key in archive and key in matrix and matrix[key] != archive[key]:
                raise ValueError(f"{sid} 的矩阵与归档实验设置不一致。")
        if "trajectory_execution_order" in matrix:
            order = matrix["trajectory_execution_order"]
            if (not isinstance(order, list) or not all(isinstance(tid, str) for tid in order)
                    or sorted(order) != sorted(TRAJECTORY_SETTINGS)):
                raise ValueError(f"{sid} 的轨迹执行顺序无效。")
        splits = [split_filter, matrix.get("split"), plan_row.get("split")]
        if "test" in splits:
            raise ValueError("test 留出集已封存，只能对 dev 或未划分材料评分。")
        if any(split not in (None, "unspecified", "dev") for split in splits):
            raise ValueError("归档的队列划分无效。")
        matrix["split"] = "dev" if "dev" in splits else "unspecified"

    entry = {**_archive_metadata(archive), "results_sha256": hashlib.sha256(raw).hexdigest(),
             "scenario_ids": sorted(matrices), "execution_source": source}
    return archive, entry


def _merge_settings(entry):
    settings = {key: entry.get(key) for key in _MODEL_FIELDS}
    settings.update(provider=entry.get("provider", "openai-compatible"), transport_retries=entry.get("transport_retries", 1),
                    repeat_index=entry.get("repeat_index", 1), execution_source=entry["execution_source"],
                    rule_hints_mode=entry.get("rule_hints_mode", "on"), role_models=entry.get("role_models", {}),
                    interleave_methods=entry.get("interleave_methods", False))
    if settings["interleave_methods"]:
        settings["interleave_seed"] = entry.get("interleave_seed", 2026)
    return settings


def _merge_provenance(entries):
    if len(entries) == 1:
        entry, = entries
        archive = {key: value for key, value in entry.items()
                   if key not in {"scenario_ids", "execution_source", "results_sha256"}}
        return {"archive": archive, "results_sha256": entry["results_sha256"]}

    shared = _merge_settings(entries[0])
    statuses = [entry.get("batch_status", "completed") for entry in entries]
    datasets = [entry["dataset"] for entry in entries]
    shared_dataset = {key: value for key, value in datasets[0].items()
                      if key in {"source", "split_filter", "dataset_manifest_sha256", "scenario_manifest_sha256"}
                      and all(dataset.get(key) == value for dataset in datasets[1:])}
    meters = [entry.get("suite_metrics", {}) for entry in entries]
    required = aggregate_usage_meters([])
    # Legacy files can omit the entire batch meter. Their unrecorded cost is unknown.
    if all(all(key in row and (row[key] is not None or key in ("prompt_tokens", "completion_tokens"))
               for key in required) for row in meters):
        usage = aggregate_usage_meters(meters)
    else:
        usage = {key: sum(row[key] for row in meters) if all(row.get(key) is not None for row in meters)
                 else None for key in required}
    walls = [row.get("wall_clock_ms") for row in meters]
    usage["wall_clock_ms"] = round(sum(walls), 2) if all(v is not None for v in walls) else None
    return {
        "archive": {**shared, "dataset": shared_dataset, "suite_metrics": usage,
                    "scenario_count": sum(len(entry["scenario_ids"]) for entry in entries),
                    "batch_status": "completed_with_failures" if "completed_with_failures" in statuses else "completed"},
        "merged_archive_count": len(entries), "archives": entries,
        "results_sha256": digest([entry["results_sha256"] for entry in entries]),
    }


def _check_pilot_usage(plan, usage_evidence, matrices):
    """Check cumulative costs against all attempts and retained costs against the six unique traces."""
    meters = []
    attempts = unconfirmed = 0
    for source, (usage, count, pending, scenarios) in zip(plan["source_archives"], usage_evidence, strict=True):
        expected = {"usage": usage, "attempt_count": count, "scenario_count": scenarios}
        if digest({key: source.get(key) for key in expected}) != digest(expected):
            raise ValueError("G05 计划中的单批用量或计数与归档尝试账本不一致。")
        meters.append(usage)
        attempts += count
        unconfirmed += pending
    cumulative = aggregate_usage_meters(meters)
    cumulative["wall_clock_ms"] = round(sum(m["wall_clock_ms"] for m in meters), 2)
    latest = aggregate_usage_meters(
        trace for matrix in matrices.values() for trace in matrix["trajectories"].values()
    )
    expected = {"cumulative_usage": cumulative, "latest_usage": latest,
                "attempt_count": attempts, "unconfirmed_http_attempts": unconfirmed}
    if digest({key: plan.get(key) for key in expected}) != digest(expected):
        raise ValueError("G05 计划中的累计用量、保留轨迹用量或尝试计数与归档账本不一致。")


def _pilot_binding(path: Path, entries: list[dict], reference_sha: str, selected: dict, *,
                   usage_evidence, matrices, selected_usage) -> dict:
    """Bind the already loaded scoring inputs to one audited development plan."""
    plan = json.loads(path.read_bytes(), object_pairs_hook=_unique_archive_keys)
    if not isinstance(plan, dict) or plan.get("protocol_version") != "mdt-g05-planning-v1":
        raise ValueError("请提供 G05 先导计划。")
    gate = plan.pop("unseal_gate", None)
    plan_sha = digest(plan)
    if not isinstance(gate, dict) or gate.get("pilot_plan_sha256") != plan_sha:
        raise ValueError("G05 先导计划内容与指纹不符。")
    replay = plan.get("review_replay")
    report_sha = replay.get("agreement_report_sha256") if isinstance(replay, dict) else None
    if not isinstance(report_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", report_sha):
        raise ValueError("请先使用独立留存的一致性报告摘要复核整批盲标原件。")
    if reference_sha != plan.get("annotations_sha256") or reference_sha != replay.get("consensus_sha256"):
        raise ValueError("评分共识与 G05 原件复核所用的文件不一致。")
    sources = plan.get("source_archives")
    if (not isinstance(sources, list) or not all(isinstance(source, dict) for source in sources)
            or [source.get("sha256") for source in sources] != [entry["results_sha256"] for entry in entries]):
        raise ValueError("归档文件或顺序与 G05 先导计划不一致。")
    _check_pilot_usage(plan, usage_evidence, matrices)
    bindings = [e["dataset"]["dev_selection"] for e in entries if "dev_selection" in e["dataset"]]
    if bindings and (len(entries) != 1 or digest(plan.get("dev_selection")) != digest(bindings[0])):
        raise ValueError("评分计划与运行时绑定的开发选样或请求限额不同。")
    if "execution_plan_sha256" in plan or "execution_plan_sha256" in entries[0]:
        if (len(entries) != 1 or not bindings or not plan.get("execution_plan_sha256")
                or check_execution(entries[0], plan["execution_plan_sha256"]) != plan["execution_plan_sha256"]
                or digest(plan.get("settings")) != digest(_merge_settings(entries[0]))
                or sources[0].get("implementation_digest") != digest(entries[0]["implementation_sha256"])
                or sources[0].get("code_commit") != entries[0]["code_commit"]):
            raise ValueError("评分计划与开发执行配置或实现不符。")
    if selected_usage is not None and digest(plan.get("execution_by_cell")) != digest(selected_usage["execution_by_cell"]):
        raise ValueError("计划中的分格执行记录与归档账本不一致。")
    if selected_usage is not None and digest(plan.get("failed_before_http")) != digest(selected_usage.get("failed_before_http")):
        raise ValueError("计划中的发送前失败数与归档不一致。")
    count = sum(len(entry["scenario_ids"]) for entry in entries)
    if (any(entry["dataset"].get("split_filter") != "dev" for entry in entries)
            or plan.get("test_scenarios_evaluated") != 0 or plan.get("scenario_count") != count
            or plan.get("annotated_scenarios") != count or len(selected) != count
            or any(not row.get("input_sha256") for row in selected.values())):
        raise ValueError("G05 绑定评分要求每个开发截点均具有材料指纹已核对的参考。")
    if (plan.get("latest_trajectory_count") != count * len(TRAJECTORY_SETTINGS)
            or plan.get("temporal_audit_passed") != plan["latest_trajectory_count"]):
        raise ValueError("G05 开发轨迹尚未全部通过时序复核。")
    analysis = plan.get("reference_analysis")
    if not isinstance(analysis, dict):
        raise ValueError("G05 先导计划缺少独立参考分析。")
    return {
        "pilot_plan_sha256": plan_sha, "agreement_report_sha256": report_sha,
        "reference_analysis_sha256": digest({k: v for k, v in analysis.items() if k != "implementation_sha256"}),
    }


def score_llm_archive(archive_path: Path | Sequence[Path], annotations_path: Path, output_dir: Path, *,
                      frozen_cohort: Path | None = None, cohort_inputs: list[Path] | None = None,
                      include_evidence_ablation: bool = False, full_repro_pack: bool = False,
                      pilot_plan_path: Path | None = None, expected_execution_plan_sha256: str | None = None) -> dict:
    """Validate each source batch and score compatible disjoint cutoffs offline."""
    archive_paths = [archive_path] if isinstance(archive_path, Path) else list(archive_path)
    if not archive_paths:
        raise ValueError("至少需要一份配对批次归档。")
    targets = _PAPER_FILES
    if full_repro_pack:
        from .archived_pack import FULL_PACK_FILES, export_full_archive_pack
        targets = FULL_PACK_FILES
    protected = {p.resolve() for p in (*archive_paths, annotations_path, *(cohort_inputs or []))}
    if pilot_plan_path is not None:
        protected.add(pilot_plan_path.resolve())
    if inside_frozen_cohort(output_dir) or any((output_dir / n).resolve() in protected or
                                               inside_frozen_cohort((output_dir / n).resolve().parent) for n in targets):
        raise ValueError("评分输出目录与冻结队列或输入文件冲突。")

    matrices, family_map, cases, originals = {}, {}, {}, {}
    entries, splits, manifests = [], set(), set()
    usage_evidence = []
    selected_records = selected_usage = None
    for path in archive_paths:
        archive, entry = _read_archive(path, include_evidence_ablation)
        check_execution(entry, expected_execution_plan_sha256)
        if "dev_selection" in entry["dataset"] and len(archive_paths) != 1:
            raise ValueError("已绑定完整开发选样的归档不能与其他批次合并评分。")
        if pilot_plan_path is not None or "dev_selection" in entry["dataset"]:
            # Planning also uses this module's archive reader.
            from .pilot_planning import _reconcile_attempts

            try:
                usage, _, count = _reconcile_attempts(archive)
            except (AttributeError, KeyError, TypeError, IndexError, ArithmeticError):
                raise ValueError("归档的尝试账本或轨迹记录格式无效。") from None
            unconfirmed = sum(item["unconfirmed"] for item in archive["attempt_history"])
            usage_evidence.append((usage, count, unconfirmed, len(archive["matrices"])))
            if "dev_selection" in entry["dataset"]:
                # Project from the same bytes as the validated results, never reopen the archive.
                selected_records, selected_usage = project_run(archive)
        dataset, batch = archive["dataset"], archive["matrices"]
        if matrices.keys() & batch.keys():
            raise ValueError("归档间含重复截点。")
        if entries and _merge_settings(entries[0]) != _merge_settings(entry):
            raise ValueError("归档的执行来源、模型或实验配置不一致。")
        splits.update(m["split"] for m in batch.values())
        if dataset.get("source") == "frozen_cohort" and dataset.get("dataset_manifest_sha256"):
            manifests.add(dataset["dataset_manifest_sha256"])
        if len(splits) > 1 or len(manifests) > 1:
            raise ValueError("归档的队列划分或冻结清单不一致。")

        embedded = all("frozen_case" in matrix for matrix in batch.values())
        if not embedded:
            if archive["protocol_version"] != "llm-paired-batch-v1" or any("frozen_case" in m for m in batch.values()):
                raise ValueError("归档缺失部分或全部计划截点的冻结材料。")
            reconstructed = _original_cases(dataset, batch, frozen_cohort, cohort_inputs or [])
            for revision, case in reconstructed.items():
                if revision in originals and digest(originals[revision].model_dump(mode="json")) != digest(case.model_dump(mode="json")):
                    raise ValueError("归档间同一病例版本的来源材料不一致。")
                originals[revision] = case

        for sid, matrix in batch.items():
            case_id, version, trigger = matrix["case_id"], matrix["case_version"], matrix["trigger_event_id"]
            family = matrix.get("case_family_id", case_id)
            if not isinstance(family, str) or not family or family_map.setdefault(case_id, family) != family:
                raise ValueError(f"{sid} 的病例族定义不一致。")
            if embedded:
                try:
                    frozen = ResearchCase.model_validate(matrix["frozen_case"])
                except ValidationError:
                    raise ValueError(f"{sid} 的冻结病例格式无效。") from None
                if (frozen.case_id, frozen.version, frozen.timeline[-1].event_id) != (case_id, version, trigger):
                    raise ValueError(f"{sid} 的冻结病例身份或截点不符。")
                if digest(frozen.model_dump(mode="json")) != matrix.get("frozen_input_sha256"):
                    raise ValueError(f"{sid} 的冻结输入指纹不符。")
                revision = case_id, version
                if revision not in cases or len(cases[revision].timeline) < len(frozen.timeline):
                    cases[revision] = frozen
        matrices.update(batch)
        entries.append(entry)
    if (frozen_cohort or cohort_inputs) and not originals:
        raise ValueError("该归档已保存每个截点的冻结病例，无需另外传入来源文件。")
    cases.update(originals)
    execution_source = entries[0]["execution_source"]
    a5_rows, audited_sources = {}, {}
    for sid, matrix in matrices.items():
        case = cases.get((matrix["case_id"], matrix["case_version"]))
        trigger = matrix["trigger_event_id"]
        if case is None or not any(e.event_id == trigger for e in case.timeline):
            raise ValueError(f"材料中缺少归档截点 {sid}。")
        frozen = freeze_context(case, trigger)
        if (matrix.get("visible_events") != len(frozen.timeline)
                or ("frozen_input_sha256" in matrix and
                    matrix["frozen_input_sha256"] != digest(frozen.model_dump(mode="json")))):
            raise ValueError(f"{sid} 的冻结输入与同一病例版本的可见材料不一致。")
        if pilot_plan_path is not None:
            from .pilot_planning import _audit_methods

            _, passed = _audit_methods(frozen, matrix)
            if passed != TRAJECTORY_SETTINGS.keys():
                raise ValueError("G05 评分归档未通过逐轨迹的独立时序复核。")
            primary = next((source for source in frozen.provenance if not source.synthetic), frozen.provenance[0])
            audited_sources[sid] = primary.source_name
        if include_evidence_ablation:
            row = derive_evidence_ablation_row({**matrix, "frozen_case": frozen})
            if row["status"] == "derived":
                a5_rows[sid] = row

    # Older workbench exports can include annotations for the entire library.
    reference_bytes = annotations_path.read_bytes()
    annotations = parse_annotations_text(reference_bytes.decode("utf-8"), jsonl=annotations_path.suffix.lower() == ".jsonl")
    selected = {sid: item for sid, item in annotations.items() if sid in matrices}
    if not selected:
        raise ValueError("独立标注文件中没有与本批次匹配的截点。")
    reference_sha = hashlib.sha256(reference_bytes).hexdigest()
    binding = {}
    if pilot_plan_path is not None:
        binding = _pilot_binding(pilot_plan_path, entries, reference_sha, selected,
                                 usage_evidence=usage_evidence, matrices=matrices, selected_usage=selected_usage)
    scores = evaluation.evaluate_library(
        list(cases.values()), annotations=selected, matrices=matrices, case_family_map=family_map,
        trigger_scope="archived",
        evidence_ablation_decisions={
            sid: row["final_decision"] if row["valid_opinions"] else None for sid, row in a5_rows.items()
        },
    )
    if pilot_plan_path is not None:
        analysis = pilot_endpoints.analyze_scored_references(scores["scores_csv"], audited_sources)
        if digest(analysis) != binding["reference_analysis_sha256"]:
            raise ValueError("从评分表复算的配对分母、差值或分层结果与 G05 先导计划不一致。")
        scores["reference_analysis"] = analysis
    provenance = {
        **_merge_provenance(entries),
        "execution_source": execution_source,
        **binding,
        "annotations_sha256": reference_sha,
        "scored_annotations_sha256": digest(selected),
        "annotations_outside_scope": len(annotations) - len(selected),
        "annotations_with_input_sha256": sum(item["input_sha256"] is not None for item in selected.values()),
        "evaluator_sha256": hashlib.sha256(Path(evaluation.__file__).read_bytes()).hexdigest(),
        "reference_validation_sha256": hashlib.sha256(Path(blind_review.__file__).read_bytes()).hexdigest(),
        "archive_reader_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    if selected_usage is not None:
        provenance["dev_run_usage"] = selected_usage
    if include_evidence_ablation:
        provenance["evidence_ablation"] = {
            "status": "derived" if a5_rows else "not_applicable",
            "method_id": "A5",
            "evidence_check": "off",
            "replay_scope": "archived_b3_call_schedule",
            "limitations": "只使用已记录的 B3 讨论调用与脱敏首轮字段，无法重算替代提示词的响应或被省略的断言取值。",
            "derived_scenarios": len(a5_rows),
            "not_applicable_scenarios": len(matrices) - len(a5_rows),
            "decision_counts": dict(Counter(row["final_decision"] for row in a5_rows.values())),
            "no_valid_opinion_scenarios": sum(row["valid_opinions"] == 0 for row in a5_rows.values()),
            "decision_divergences": sum(row["decision_diverged"] for row in a5_rows.values()),
            "citation_divergences": sum(row["cited_evidence_diverged"] for row in a5_rows.values()),
            "conflict_divergences": sum(row["conflict_fact_keys_diverged"] for row in a5_rows.values()),
            "accepted_without_evidence_check": sum(row["accepted_without_evidence_check"] for row in a5_rows.values()),
        }
    output_dir.mkdir(parents=True, exist_ok=True)
    if full_repro_pack:
        paper_files = export_full_archive_pack(
            output_dir, scores, provenance, cases=cases, matrices=matrices, archive_entries=entries,
            archive_paths=archive_paths, annotations_path=annotations_path, frozen_cohort=frozen_cohort,
            pilot_plan_path=pilot_plan_path, selected_records=selected_records,
            cohort_inputs=cohort_inputs or [], include_evidence_ablation=include_evidence_ablation,
        )
    else:
        paper_files = export_paper_artifacts(output_dir, scores, provenance)
    return {
        "output_dir": str(output_dir), "scenario_count": scores["scenario_count"],
        "family_count": scores["family_count"], "annotated_scenario_count": len(selected),
        "execution_source": execution_source, "artifacts": [Path(p).name for p in paper_files.values()],
    }
