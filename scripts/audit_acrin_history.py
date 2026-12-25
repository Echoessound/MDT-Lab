"""Reconcile archived ACRIN development role inputs, including superseded executions."""

from collections import Counter
import csv
import io
from pathlib import Path

from mdt_demo.research import pilot_planning as pilot
from mdt_demo.research.acrin_timing import registration_event
from mdt_demo.research.archived_scoring import _read_archive
from mdt_demo.research.engine import freeze_context
from mdt_demo.research.evaluation import evaluate_library
from mdt_demo.research.experiments import digest

# Chronological, ending in the unversioned final archive for each independent batch.
_RELEASE = {
    "pilot": (
        "148c046111755f69e3e42a2db589392e34f78b844a0e195e3f596b516a851b2c",
        "393fe1f2dda0eae1f216d4b3aa2c2367e1bd69e1d283c06b546d103ed4d23e24",
        "a8751925d1eaef1aec0ee525c682265dad1c0d5c2db7969e9201bebb757e39ea",
    ),
    "calibration": ("c70ad34d1473b5eaa602da865492a5578da42dd7b97c207c8057a67effbba297",),
}
_DEMOGRAPHICS = frozenset({"patient", "age", "sex", "entryage", "a0e11"})


def has_demographics(value):
    """Check structural JSON keys only. This does not inspect prose or network packets."""
    if isinstance(value, dict):
        return any(key.casefold() in _DEMOGRAPHICS or has_demographics(item) for key, item in value.items())
    if isinstance(value, list):
        return any(has_demographics(item) for item in value)
    return False


def _versions(directory, checksums, scope):
    paths = [directory / f"llm_paired_results.{sha}.json" for sha in checksums[:-1]]
    paths.append(directory / "llm_paired_results.json")
    if set(directory.glob("llm_paired_results*.json")) != set(paths):
        raise ValueError("先导归档版本缺失或有未核验的新版本。")
    previous, plan = [], None
    for path, expected in zip(paths, checksums, strict=True):
        archive, entry = _read_archive(path, include_evidence_ablation=False)
        if entry["results_sha256"] != expected or entry["execution_source"] != "provider_http":
            raise ValueError("先导归档指纹或执行来源不符。")
        pilot._verify_selection(entry["dataset"], archive["matrices"], scope)
        pilot._reconcile_attempts(archive)
        history = archive["attempt_history"]
        if (plan is not None and plan != archive["plan_sha256"]
                or len(history) <= len(previous) or history[:len(previous)] != previous
                or any(item["unconfirmed"] for item in history)):
            raise ValueError("先导批次的计划或逐次尝试账本不连续，或有未确认请求。")
        previous, plan = history, archive["plan_sha256"]
        yield archive


def _counts(trace):
    calls = trace["model_calls"]
    return {
        "executions": 1,
        "role_inputs": len(calls),
        "http_attempts": sum(len(call["http_attempts"]) for call in calls),
        "reports_with_patient": int("patient" in trace["report"]["case_snapshot"]),
        "role_inputs_with_demographics": sum(has_demographics(call["input"]) for call in calls),
    }


def _totals(records, scenarios):
    totals = Counter()
    for (sid, _, _), counts in records.items():
        if sid in scenarios:
            totals.update(counts)
    return dict(totals)


def _check_snapshot(frozen, tid, trace):
    """Verify the actual archived projection, including the static fields outside the event audit."""
    expected = frozen.model_dump(mode="json")
    if tid == "A1":
        expected["timeline"] = expected["timeline"][-1:]
    elif tid == "B0":
        expected = {key: expected[key] for key in (
            "case_id", "version", "current_question", "timeline", "unplaced_records",
        )}
    if digest(trace["report"]["case_snapshot"]) != digest(expected):
        raise ValueError("先导报告与该方法应保留的截点快照不符。")


def _retained_readouts(matrices, cases):
    """Verify the scored output for every retained dev method, without supplying reference labels."""
    if any(matrix.get("split") != "dev" for matrix in matrices.values()):
        raise ValueError("只允许核对开发集归档的评分读数。")
    selected = {matrix["case_id"]: cases[matrix["case_id"]] for matrix in matrices.values()}
    scores = evaluate_library(list(selected.values()), matrices=matrices, trigger_scope="archived", annotations={})
    recorded = {}
    for sid, matrix in matrices.items():
        frozen = freeze_context(selected[matrix["case_id"]], matrix["trigger_event_id"])
        methods, passed = pilot._audit_methods(frozen, matrix)
        if passed != pilot.TRAJECTORY_SETTINGS.keys():
            raise ValueError("保留轨迹未全部通过时序复核。")
        for mid, method in methods.items():
            recorded[sid, mid] = method

    totals, excluded = Counter(), Counter()
    for row in csv.DictReader(io.StringIO(scores["scores_csv"], newline="")):
        mid = row["method_id"]
        method = recorded.pop((row["scenario_id"], mid), None)
        if method is None or row["status"] != method["status"]:
            raise ValueError("评分表与归档方法的覆盖或状态不一致。")
        valid = method["valid_opinions"]
        expected = method["final_decision"] if valid else ""
        if row["final_decision"] != expected:
            raise ValueError("评分表未正确区分有效意见与零意见兜底。")
        totals[row["status"]] += 1
        if not valid and method["final_decision"] == "DEFER_DECISION":
            excluded[mid] += 1
    no_output = sum(m["no_output_count"] for m in scores["methods"])
    if recorded or no_output != totals["failed"]:
        raise ValueError("评分表的缺失读数与归档失败数不符。")
    return {"method_rows": totals.total(), "status_counts": dict(totals), "no_output": no_output,
            "excluded_fallback_deferrals": dict(excluded)}


def audit_history(outputs: Path, scope, cases, calibration_ids) -> dict:
    """Verify each execution once by cutoff, trajectory and attempt number across snapshots."""
    retained, executions, fingerprints, final_matrices = {}, {}, {}, {}
    scenarios, before = set(), set()
    for batch, checksums in _RELEASE.items():
        directory = outputs / "experiments" / f"acrin_unseen_dev_deepseek_{batch}_v1"
        for archive in _versions(directory, checksums, scope):
            matrices = archive["matrices"]
            if scenarios.intersection(matrices) or not matrices.keys() <= calibration_ids:
                raise ValueError("先导与校准归档截点重叠或超出校准范围。")
            latest = {(item["scenario"], item["trajectory"]): item["number"]
                      for item in archive["attempt_history"]}
            for sid, matrix in matrices.items():
                frozen, _ = pilot._verify_input(matrix, scope.dev[sid])
                case = cases[matrix["case_id"]]
                registration = registration_event(case)
                if (registration is None or digest(matrix["frozen_case"]) != scope.dev[sid]["frozen_input_sha256"]
                        or freeze_context(case, matrix["trigger_event_id"]) != frozen):
                    raise ValueError("先导截点与开发集原件不符或缺少登记记录。")
                if frozen.timeline[-1].occurred_at < registration.occurred_at:
                    before.add(sid)
                for tid, trace in matrix["trajectories"].items():
                    key = sid, tid, latest[sid, tid]
                    sha = digest(trace)
                    if fingerprints.setdefault(key, sha) != sha:
                        raise ValueError("同一次执行在不同归档版本中的轨迹不一致。")
                    if key not in executions:
                        # A1 intentionally sees only the trigger. Determine registration
                        # timing from the original case above, never from that ablation.
                        if not pilot._audit_trace(frozen, tid, trace):
                            raise ValueError("先导报告或归档角色输入未通过时序复核。")
                        _check_snapshot(frozen, tid, trace)
                        executions[key] = _counts(trace)
        scenarios.update(matrices)
        final_matrices.update(matrices)
        expected = {(item["scenario"], item["trajectory"], item["number"])
                    for item in archive["attempt_history"]}
        if expected != {key for key in executions if key[0] in matrices}:
            raise ValueError("归档轨迹不能完整覆盖最终累计尝试账本。")
        for (sid, tid), number in latest.items():
            key = sid, tid, number
            retained[key] = executions[key]
    if scenarios != calibration_ids:
        raise ValueError("历史归档没有完整覆盖校准截点。")
    return {
        "archives_sha256": {batch: list(checksums) for batch, checksums in _RELEASE.items()},
        "scenarios": len(scenarios),
        "before_registration_scenarios": len(before),
        "retained": _totals(retained, scenarios),
        "retained_methods": _retained_readouts(final_matrices, cases),
        "all_attempts": _totals(executions, scenarios),
        "before_registration_retained": _totals(retained, before),
        "before_registration_all_attempts": _totals(executions, before),
    }
