"""Cross-check paper tables after recomputing *all* of a test pack's file digests."""

import csv
import json

import pytest

from test_pilot_pack_replay import _refresh_hashes, _run, pack, pilot_batch, reviewed_archive


@pytest.mark.parametrize("fault", [
    "method_count", "method_rate", "type", "stratum", "missing_stratum", "decision",
    "missing_error", "duplicate_error", "wrong_prediction", "wrong_reason", "duplicate_header",
])
def test_replay_checks_method_metrics_and_error_rows(pack, fault):
    summary = json.loads((pack / "statistics_summary.json").read_bytes())
    if fault in {"method_count", "method_rate", "type"}:
        b3 = next(row for row in summary["methods"] if row["method_id"] == "B3")
        if fault == "method_count":
            b3["evaluable_false_pass_denominator"] -= 1
        elif fault == "method_rate":
            b3["specialist_recall"] = 0.25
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
