"""Independent checks of the G05 paper tables using only the published CSV columns."""

from collections import Counter, defaultdict
import csv
import io
import json
from math import comb
from random import Random

from mdt_demo.research.pilot_endpoints import DECISIONS


_READY = "READY_FOR_REVIEW"
_BLOCKED = DECISIONS - {_READY}
_ERROR_HEADER = (
    "scenario_id", "case_family_id", "trigger_event_type", "method_id", "error_types",
    "expected_decision", "predicted_decision", "required_agents", "selected_agents",
    "missed_agents", "missing_count", "unresolved_conflicts", "root_cause_hint",
)


def _compare(record, **expected):
    """Compare only reconstructible fields. Do not equate JSON booleans and counts."""
    def canonical(value):
        return json.dumps(value, sort_keys=True, allow_nan=False)

    if canonical({key: record[key] for key in expected}) != canonical(expected):
        raise ValueError("方法汇总或误差记录与评分表不一致")


def _ratio(numerator, denominator, digits=4):
    return round(numerator / denominator, digits) if denominator else None


def _field_set(cell):
    fields = json.loads(cell)
    if (not isinstance(fields, list) or not all(isinstance(field, str) for field in fields)
            or fields != sorted(set(fields))):
        raise ValueError("缺项集合无效")
    return set(fields)


def _missing_metrics(rows, source):
    """An empty model cell is unobserved. A serialized empty set is a scored prediction."""
    scored = matches = predicted = expected = 0
    for row in rows:
        cell = row[source + "_missing_fields"]
        if source == "model" and not cell:
            continue
        target = _field_set(row["reference_missing_fields"])
        output = _field_set(cell)
        scored += 1
        matches += len(output & target)
        predicted += len(output)
        expected += len(target)
    return {
        "scored_scenarios": scored,
        "precision": _ratio(matches, predicted),
        "recall": _ratio(matches, expected),
        "f1": _ratio(2 * matches, predicted + expected),
    }


def _method_metrics(rows, fixed_calls):
    """Count every planned cutoff, including unobserved predictions."""
    n = len(rows)
    states = Counter(r["status"] for r in rows)
    counts = Counter((r["expected_decision"], r["final_decision"] or "NO_OUTPUT") for r in rows)
    labels = DECISIONS | {"NO_OUTPUT"}
    cm = {ref: {pred: counts[ref, pred] for pred in labels} for ref in DECISIONS}
    decisions = {pred: sum(cm[ref][pred] for ref in DECISIONS) for pred in labels}
    support = {ref: sum(cm[ref].values()) for ref in (_READY, "NEED_MORE_INFORMATION", "DEFER_DECISION")}
    correct = sum(cm[ref][ref] for ref in DECISIONS)
    observed = n - decisions["NO_OUTPUT"]
    calls = sum(int(r["agent_calls"]) for r in rows)
    recalls = [int(r["required_agent_hits"]) / int(r["required_agent_count"])
               for r in rows if r["required_agent_count"]]
    selected = [len(json.loads(r["selected_agents"])) for r in rows]
    irrelevant = sum(size - int(r["required_agent_hits"]) for size, r in zip(selected, rows)
                     if r["required_agent_count"])
    f1 = [2 * cm[ref][ref] / (total + decisions[ref]) for ref, total in support.items() if total]
    result = {
        "scenario_count": n, "planned_scenarios": n, "annotated_count": n,
        "status_counts": dict(states), "decisions": decisions, "confusion_matrix": cm,
        **{f"{state}_scenarios": states[state] for state in ("completed", "incomplete", "failed")},
        "completion_rate": _ratio(states["completed"], n), "failure_rate": _ratio(n - states["completed"], n),
        "no_output_count": n - observed, "no_output_rate": _ratio(n - observed, n),
        "annotated_evaluable_count": observed, "correct_count": correct, "accuracy": _ratio(correct, n),
        "evaluable_accuracy": _ratio(correct, observed), "macro_f1": _ratio(sum(f1), len(f1)),
        "total_calls": calls, "avg_calls": round(calls / n, 2),
        "avg_discussion_rounds": _ratio(sum(int(r["discussion_rounds"]) for r in rows), n, 2),
        "avg_selected_agents": _ratio(sum(selected), n, 2),
        "avg_irrelevant_agents": _ratio(irrelevant, len(recalls), 2),
        "specialist_recall_applicable": rows[0]["method_id"] != "B0",
        "empty_required_agents_scenarios": sum(not json.loads(r["required_agents"]) for r in rows),
        "total_unresolved_conflicts": sum(int(r["unresolved_conflicts"]) for r in rows),
        "call_saving_vs_fixed_pct": round(100.0 * (fixed_calls - calls) / fixed_calls, 1),
        "specialist_recall_scenarios": len(recalls), "specialist_recall": _ratio(sum(recalls), len(recalls)),
        "gate_interceptions": sum(r["pre_gate_decision"] == _READY and r["final_decision"] in _BLOCKED
                                  for r in rows),
    }
    for source in ("rule", "model"):
        fields = _missing_metrics(rows, source)
        result.update({source + "_missing_field_" + key: value for key, value in fields.items()})
        if source == "rule":
            result.update({"missing_field_" + key: value for key, value in fields.items()})
    for key, ready in (("false_pass", False), ("over_deferral", True)):
        planned = [r for r in rows if (r["expected_decision"] == _READY) == ready]
        valid = [r for r in planned if r["final_decision"]]
        errors = sum((r["final_decision"] == _READY) != ready for r in valid)
        result.update({
            key + "_count": errors, key + "_denominator": len(planned), key + "_rate": _ratio(errors, len(planned)),
            "evaluable_" + key + "_denominator": len(valid), "evaluable_" + key + "_rate": _ratio(errors, len(valid)),
        })
    return result


def _check_bucket(bucket, groups):
    methods = {item["method_id"]: item for item in bucket["methods"]}
    if len(methods) != len(bucket["methods"]) or methods.keys() != groups[0].keys():
        raise ValueError("汇总方法缺失或重复")
    _compare(bucket, scenario_count=len(groups), annotated_scenario_count=len(groups),
             family_count=len({g["B3"]["case_family_id"] for g in groups}))
    fixed_calls = sum(int(group["A3"]["agent_calls"]) for group in groups)
    metrics = {}
    for mid, published in methods.items():
        metrics[mid] = _method_metrics([group[mid] for group in groups], fixed_calls)
        _compare(published, **metrics[mid])
    return metrics


def _error_types(row):
    errors = set()
    if row["status"] != "completed":
        errors.add("execution_failure")
    if row["model_missing_fields"] and (
            set(json.loads(row["model_missing_fields"])) != set(json.loads(row["reference_missing_fields"]))):
        errors.add("model_missing_fields_mismatch")
    ref, pred = row["expected_decision"], row["final_decision"]
    if not pred:
        errors.add("no_output")
    elif pred != ref:
        errors.add("false_pass" if pred == _READY else "over_deferral" if ref == _READY else "decision_mismatch")
    missed = []
    if row["required_agent_count"]:
        missed = sorted(set(json.loads(row["required_agents"])) - set(json.loads(row["selected_agents"])))
        if missed:
            errors.add("missed_specialist")
    return errors, missed


def _check_errors(text, groups, summary):
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    if tuple(reader.fieldnames or ()) != _ERROR_HEADER:
        raise ValueError("误差表列名不符")
    errors = {}
    for item in reader:
        key = item["scenario_id"], item["method_id"]
        if key in errors or None in item or None in item.values():
            raise ValueError("误差记录重复或列数不符")
        errors[key] = item
    _compare(summary, error_analysis_count=len(errors))
    for sid, methods in groups.items():
        for mid, row in methods.items():
            required, missed = _error_types(row)
            item = errors.pop((sid, mid), None)
            if item is None and not required:
                continue
            if not item or not item["root_cause_hint"].strip():
                raise ValueError("缺少误差记录或原因说明")
            _compare(item, **{k: row[k] for k in ("case_family_id", "trigger_event_type", "expected_decision",
                                                 "required_agents", "selected_agents", "missing_count",
                                                 "unresolved_conflicts")},
                     predicted_decision=row["final_decision"] or "NO_OUTPUT",
                     missed_agents=json.dumps(missed, ensure_ascii=False))
            # Conflict evidence pairs are retained only in the organizer's originals.
            actual = item["error_types"].split("|")
            if len(set(actual)) != len(actual) or set(actual) - {"conflict_mismatch"} != required:
                raise ValueError("误差类型与评分记录不一致")
    if errors:
        raise ValueError("误差表有超出评分范围的记录")


def _ratio_interval(totals):
    """The historical estimator pools counts within each draw, unlike G05 family means."""
    if len(totals) < 2:
        return None, None
    population = [totals[key] for key in sorted(totals)]
    rng = Random(2026)
    percentages = []
    for _ in range(1000):
        hits, eligible = zip(*rng.choices(population, k=len(population)))
        percentages.append(100 * sum(hits) / sum(eligible))
    percentages.sort()
    return round(percentages[24], 2), round(percentages[974], 2)


def _contribution(mid, b3, other):
    if mid == "A3":
        fixed = int(other["agent_calls"])
        return fixed - int(b3["agent_calls"]), fixed
    if mid == "B2":
        proposed = other["final_decision"] == _READY
        return int(proposed and b3["final_decision"] in _BLOCKED), int(proposed)
    changed = b3["final_decision"] != other["final_decision"]
    if mid == "A1":
        changed |= b3["missing_count"] != other["missing_count"]
    return int(changed), 1


def _check_contrasts(groups, summary):
    """Compare all published LLM readouts, including failed rows with blank decisions."""
    stats = summary["paired_statistics"]
    n = len(groups)
    families = len({g["B3"]["case_family_id"] for g in groups})
    _compare(stats, bootstrap_seed=2026, bootstrap_resamples=1000, cluster_unit="case_family_id",
             family_count=families)
    rows = {c["contrast_id"]: c for c in stats["contrasts"]}
    if len(rows) != len(stats["contrasts"]):
        raise ValueError("配对对比重复")
    results = {}
    for mid in ("A3", "B2", "A1", "B0"):
        totals = defaultdict(lambda: [0, 0])
        eligible = positive = b3_only = other_only = 0
        for group in groups:
            b3, other = group["B3"], group[mid]
            ref = b3["expected_decision"]
            correct = b3["final_decision"] == ref
            other_correct = other["final_decision"] == ref
            b3_only += correct and not other_correct
            other_only += other_correct and not correct
            hits, count = _contribution(mid, b3, other)
            if count:
                eligible += 1
                positive += hits > 0
                pair = totals[b3["case_family_id"]]
                pair[0] += hits
                pair[1] += count
        numerator = sum(pair[0] for pair in totals.values())
        denominator = sum(pair[1] for pair in totals.values())
        low, high = _ratio_interval(totals)
        p = None
        if families == n:
            disagreements = b3_only + other_only
            tail = sum(comb(disagreements, i) for i in range(min(b3_only, other_only) + 1))
            p = min(1.0, (2 * tail) / (2 ** disagreements))
        key = "B3_vs_" + mid
        results[key] = {
            "unit": "%", "status": "available", "metric_numerator": numerator, "metric_denominator": denominator,
            "point_estimate": _ratio(100 * numerator, denominator, 2), "ci_low": low, "ci_high": high,
            "eligible_family_count": len(totals), "eligible_scenarios": eligible, "discordant_scenarios": positive,
            "total_scenarios": n, "paired_scenarios": n, "missing_method_scenarios": 0, "annotated_pairs": n,
            "b3_only_correct": b3_only, "comparator_only_correct": other_only,
            "mcnemar_status": "ok" if families == n else "repeated_family", "mcnemar_exact_p": p,
        }
        _compare(rows.pop(key), **results[key])
    _compare(rows.pop("B3_vs_A2"), status="not_applicable", mcnemar_status="not_applicable",
             total_scenarios=n, paired_scenarios=0, annotated_pairs=0, missing_method_scenarios=n,
             metric_numerator=0, metric_denominator=0, point_estimate=None, ci_low=None, ci_high=None,
             eligible_family_count=0, eligible_scenarios=0, discordant_scenarios=0,
             b3_only_correct=0, comparator_only_correct=0, mcnemar_exact_p=None)
    # A5 decisions are not published per cutoff. Only coverage can be cross-checked.
    derived = summary["provenance"].get("evidence_ablation", {}).get("derived_scenarios", 0)
    if type(derived) is not int or not 0 <= derived <= n:
        raise ValueError("证据消融覆盖数无效")
    if derived:
        _compare(rows.pop("B3_vs_A5"), status="available", total_scenarios=n, paired_scenarios=derived,
                 annotated_pairs=derived, missing_method_scenarios=n - derived, metric_denominator=derived)
    if rows:
        raise ValueError("出现未声明的配对对比")
    return results


def check_paper_tables(groups, sources, summary, error_csv):
    """Rebuild per-method safety and routing metrics overall and in all three strata."""
    metrics = _check_bucket(summary, list(groups.values()))
    axes = ("by_source", "by_trigger_event_type", "by_expected_decision")
    if summary["stratified_evaluation"].keys() != set(axes):
        raise ValueError("分层维度不符")
    for axis in axes:
        partitions = defaultdict(list)
        for sid, methods in groups.items():
            key = sources[sid] if axis == "by_source" else methods["B3"][axis.removeprefix("by_")]
            partitions[key].append(methods)
        for bucket in summary["stratified_evaluation"][axis]:
            _check_bucket(bucket, partitions.pop(bucket["stratum"]))
        if partitions:
            raise ValueError("缺少分层结果")
    _check_errors(error_csv, groups, summary)
    return metrics, _check_contrasts(list(groups.values()), summary)
