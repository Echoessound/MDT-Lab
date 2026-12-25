"""Cross-check paper tables after recomputing *all* of a test pack's file digests."""

import csv
import json
from pathlib import Path

import pytest

from mdt_demo.research.evaluation import _build_paired_statistics
from scripts.pilot_table_checks import _check_contrasts
from scripts.replay_pilot_pack import replay_pack
from test_pilot_pack_replay import _refresh_hashes, _run, pack, pilot_batch, reviewed_archive


def test_historical_contrasts_pool_counts_and_use_only_independent_families_for_mcnemar():
    ready, need = "READY_FOR_REVIEW", "NEED_MORE_INFORMATION"
    groups, records = [], []
    for i in range(5):
        decisions = {"B3": need, "B0": ready, "A1": need, "A3": need, "B2": ready if i < 2 else need}
        calls = 6 if i == 0 else 2
        records.append({
            "case_family_id": str(i), "expected_decision": need, "memory_impacted": i == 0,
            "b3_calls": calls, "a3_calls": 4,
            **{key.lower() + "_decision": value for key, value in decisions.items()},
        })
        groups.append({mid: {
            "case_family_id": str(i), "final_decision": value, "expected_decision": need,
            "missing_count": str(int(mid == "A1" and i == 0)), "agent_calls": str(calls if mid == "B3" else 4),
        } for mid, value in decisions.items()})
    summary = {"paired_statistics": _build_paired_statistics(records), "provenance": {}}
    result = _check_contrasts(groups, summary)
    assert result["B3_vs_B0"]["mcnemar_exact_p"] == 2 / 32
    assert result["B3_vs_A1"]["metric_numerator"] == 1
    assert result["B3_vs_B2"]["metric_denominator"] == 2
    assert result["B3_vs_B2"]["point_estimate"] == 100
    assert result["B3_vs_A3"]["point_estimate"] == 30
    assert result["B3_vs_A3"]["discordant_scenarios"] == 4


@pytest.mark.parametrize("comparator,field,wrong", [
    ("A3", "metric_denominator", 0),
    ("A3", "ci_high", -100.0),
    ("B2", "metric_numerator", 99),
    ("B2", "point_estimate", 101),
    ("A1", "eligible_family_count", 0),
    ("A2", "status", "available"),
    ("B0", "mcnemar_exact_p", 1.0),
    ("B0", "paired_scenarios", 0),
])
def test_replay_rebuilds_historical_contrasts_after_checksums_are_refreshed(pack, comparator, field, wrong):
    summary = json.loads((pack / "statistics_summary.json").read_bytes())
    rows = summary["paired_statistics"]["contrasts"]
    contrast = next(row for row in rows if row["contrast_id"] == "B3_vs_" + comparator)
    assert contrast[field] != wrong
    contrast[field] = wrong
    _refresh_hashes(pack, summary)
    _run(pack, code=2)


@pytest.mark.parametrize("reviewed_archive", [
    ("NEED_MORE_INFORMATION", "READY_FOR_REVIEW", "DEFER_DECISION"),
], indirect=True)
@pytest.mark.parametrize("pilot_batch", [None, "incomplete", "failed"], indirect=True)
def test_reader_rebuilds_both_safety_denominators_from_a_single_snapshot(pack, monkeypatch, pilot_batch):
    summary = json.loads((pack / "statistics_summary.json").read_bytes())
    expected = {m["method_id"]: m for m in summary["methods"]}
    seen = set()
    original = Path.open

    def read_once(path, mode="r", *args, **kwargs):
        assert path.parent == pack.resolve() and path.name not in seen and mode == "rb"
        seen.add(path.name)
        return original(path, mode, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Path, "open", read_once)
        result = replay_pack(pack)
    assert len(seen) == 9 and result["method_rows"] == 21
    assert result["methods"].keys() == expected.keys()
    for mid, metrics in result["methods"].items():
        assert all(value == expected[mid][key] for key, value in metrics.items())
        assert metrics["false_pass_denominator"] == 2
        assert metrics["over_deferral_denominator"] == 1
    b3 = result["methods"]["B3"]
    gate = result["paired_contrasts"]["B3_vs_B2"]
    assert gate["paired_scenarios"] == 3 and gate["mcnemar_status"] == "repeated_family"
    assert gate["mcnemar_exact_p"] is None
    if b3["failed_scenarios"]:
        assert gate["metric_denominator"] == 0 and gate["point_estimate"] is None
        assert result["overall"]["false_pass"]["paired_scenarios"] == 0
    for name in ("false_pass", "over_deferral"):
        arm = result["overall"][name]["B3"]
        assert b3["evaluable_" + name + "_denominator"] == arm["observed_outputs"]
        assert b3[name + "_count"] == arm["observed_errors"]


@pytest.mark.parametrize("fault", [
    "method_count", "method_rate", "type", "stratum", "missing_stratum", "decision",
    "missing_error", "duplicate_error", "wrong_prediction", "wrong_reason", "duplicate_header", "missing_recall",
])
def test_replay_checks_method_metrics_and_error_rows(pack, fault):
    summary = json.loads((pack / "statistics_summary.json").read_bytes())
    if fault in {"method_count", "method_rate", "type", "missing_recall"}:
        b3 = next(row for row in summary["methods"] if row["method_id"] == "B3")
        if fault == "method_count":
            b3["evaluable_false_pass_denominator"] -= 1
        elif fault == "method_rate":
            b3["specialist_recall"] = 0.25
        elif fault == "missing_recall":
            b3["model_missing_field_recall"] = 0.25
        else:
            b3["failed_scenarios"] = False
    elif fault in {"stratum", "missing_stratum"}:
        buckets = summary["stratified_evaluation"]["by_trigger_event_type"]
        if fault == "stratum":
            buckets[0]["methods"][0]["confusion_matrix"]["NEED_MORE_INFORMATION"]["NO_OUTPUT"] += 1
        else:
            buckets.pop()
    else:
        path = pack / ("scores.csv" if fault == "decision" else "error_analysis.csv")
        with path.open(newline="") as stream:
            reader = csv.DictReader(stream)
            fields = reader.fieldnames
            rows = list(reader)
        assert rows
        if fault == "decision":
            b0 = next(row for row in rows if row["method_id"] == "B0")
            new = "READY_FOR_REVIEW" if b0["final_decision"] != "READY_FOR_REVIEW" else "DEFER_DECISION"
            b0["pre_gate_decision"] = b0["final_decision"] = new
        elif fault == "missing_error":
            rows.pop()
            summary["error_analysis_count"] -= 1
        elif fault == "duplicate_error":
            rows.append(rows[0])
            summary["error_analysis_count"] += 1
        elif fault == "wrong_prediction":
            rows[0]["predicted_decision"] = "NO_OUTPUT"
        elif fault == "wrong_reason":
            rows[0]["error_types"] = "no_output"
        else:
            fields[-1] = fields[-2]
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
    _refresh_hashes(pack, summary)
    _run(pack, code=2)
