"""Offline integration of reference endpoints with audited pilot trajectories."""

import json

import pytest

from mdt_demo.research.pilot_planning import build_pilot_plan
from test_pilot_planning import pilot_batch


@pytest.fixture
def referenced_pilot(pilot_batch, tmp_path):
    cohort, archive = pilot_batch
    data = json.loads(archive.read_bytes())
    labels = ("NEED_MORE_INFORMATION", "READY_FOR_REVIEW", "DEFER_DECISION")
    refs = tmp_path / "references.jsonl"
    refs.write_text("".join(json.dumps({
        "scenario_id": row["scenario_id"], "input_sha256": row["blind_material_sha256"],
        "required_agents": ["oncology", "surgery"], "expected_decision": label,
    }) + "\n" for row, label in zip(data["scenarios"], labels, strict=True)), encoding="utf-8")
    return cohort, archive, refs, data


def test_reference_denominators_and_equal_family_weighting(referenced_pilot):
    cohort, archive, refs, _ = referenced_pilot
    assert "reference_analysis" not in build_pilot_plan(cohort, [archive])
    plan = build_pilot_plan(cohort, [archive], annotations_path=refs)
    overall = plan["reference_analysis"]["overall"]
    for endpoint, count in (("false_pass", 2), ("over_deferral", 1)):
        result = overall[endpoint]
        assert result["planned_scenarios"] == result["paired_scenarios"] == count
        assert result["eligible_families"] == count
        assert result["audit_excluded"] == result["unpaired_scenarios"] == 0
        assert result["mean_family_difference"] == 0
    assert overall["over_deferral"]["ci_low"] is overall["over_deferral"]["ci_high"] is None
    assert overall["false_pass"]["ci_low"] == overall["false_pass"]["ci_high"] == 0
    by_label = plan["reference_analysis"]["by_expected_decision"]
    assert set(by_label) == {"NEED_MORE_INFORMATION", "DEFER_DECISION", "READY_FOR_REVIEW"}
    for label, group in by_label.items():
        assert group["false_pass"]["planned_scenarios"] == int(label != "READY_FOR_REVIEW")
        assert group["over_deferral"]["planned_scenarios"] == int(label == "READY_FOR_REVIEW")
    for mid in ("B2", "B3"):
        assert overall["false_pass"][mid]["paired_errors"] == 0
        assert overall["over_deferral"][mid]["paired_errors"] == 1
    routing = overall["routing"]
    assert routing["paired_scenarios"] == 3 and routing["eligible_families"] == 2
    # Family 1 has recall differences (0, -1/2) and call savings (0, 2). Family 2 has (0, 0).
    for key, expected in (("B3_minus_A3_recall", -0.125), ("A3_minus_B3_agent_calls", 0.5)):
        metric = routing[key]
        assert metric["mean_family_difference"] == pytest.approx(expected)
        assert metric["ci_low"] <= expected <= metric["ci_high"]


@pytest.mark.parametrize(("tid", "index", "affected"), [
    ("B3", 2, "false_pass"), ("B3", 1, "over_deferral"), ("A3", 2, None),
])
def test_recomputed_audit_excludes_only_dependent_pairs(referenced_pilot, tid, index, affected):
    cohort, archive, refs, data = referenced_pilot
    sid = data["scenarios"][index]["scenario_id"]
    trace = data["matrices"][sid]["trajectories"][tid]
    assert trace["temporal_audit_passed"] is True
    trace["model_calls"][0]["input"]["unplaced_records"] = [{"record_id": "excluded-pilot-marker"}]
    archive.write_text(json.dumps(data), encoding="utf-8")
    plan = build_pilot_plan(cohort, [archive], annotations_path=refs)
    assert "temporal_audit_incomplete" in plan["unseal_gate"]["blockers"]
    assert "excluded-pilot-marker" not in json.dumps(plan)
    overall = plan["reference_analysis"]["overall"]
    for endpoint, planned in (("false_pass", 2), ("over_deferral", 1)):
        result = overall[endpoint]
        lost = int(endpoint == affected)
        assert result["planned_scenarios"] == planned
        assert result["paired_scenarios"] == result["eligible_families"] == planned - lost
        assert result["audit_excluded"] == result["unpaired_scenarios"] == lost
        if planned - lost < 2:
            assert result["ci_low"] is result["ci_high"] is None
        if planned == lost:
            assert result["mean_family_difference"] is None
    routing = overall["routing"]
    assert routing["paired_scenarios"] == 2
    assert routing["eligible_families"] == (1 if index == 2 else 2)
    if index == 2:
        for key in ("B3_minus_A3_recall", "A3_minus_B3_agent_calls"):
            assert routing[key]["ci_low"] is routing[key]["ci_high"] is None


@pytest.mark.parametrize(("method_id", "field"), [
    ("B3", "selected_agents"), ("A3", "selected_agents"), ("B2", "gate_applied"), ("B3", "gate_applied"),
])
def test_method_claims_must_match_underlying_trajectory(referenced_pilot, method_id, field):
    cohort, archive, refs, data = referenced_pilot
    matrix = next(iter(data["matrices"].values()))
    method = next(row for row in matrix["methods"] if row["method_id"] == method_id)
    method[field] = ["oncology"] if field == "selected_agents" else not method[field]
    archive.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError):
        build_pilot_plan(cohort, [archive], annotations_path=refs)
