"""Hand-calculated examples for the development pilot's family-level estimands."""

from dataclasses import replace

from mdt_demo.research.pilot_endpoints import ReviewedPair, analyze_references


READY = "READY_FOR_REVIEW"
NEED = "NEED_MORE_INFORMATION"
DEFER = "DEFER_DECISION"
BASE = ReviewedPair(
    family="F1", source="source_a", trigger_event_type="scan", expected_decision=NEED,
    b2=READY, b3=NEED, status="completed", audited=True, a3_eligible=True,
    call_saving=2, required=2, b3_hits=1, a3_hits=2,
)


def _estimate(metric):
    return metric["mean_family_difference"], metric["ci_low"], metric["ci_high"]


def test_unequal_families_receive_equal_weight_in_estimates_intervals_and_strata():
    rows = [
        BASE,
        replace(BASE, trigger_event_type="note", expected_decision=DEFER, b2=DEFER, b3_hits=2, call_saving=0),
        replace(BASE, family="F2", source="source_b", expected_decision=DEFER, b2=NEED, b3=READY,
                b3_hits=0, call_saving=4),
    ]
    report = analyze_references(rows)
    assert report == analyze_references(rows[::-1])
    safety = report["overall"]["false_pass"]
    assert safety["paired_scenarios"] == 3 and safety["eligible_families"] == 2
    assert safety["B2_only_errors"] == safety["B3_only_errors"] == 1
    first = report["by_source"]["source_a"]["false_pass"]
    second = report["by_source"]["source_b"]["false_pass"]
    assert (first["B2_only_errors"], first["B3_only_errors"]) == (1, 0)
    assert (second["B2_only_errors"], second["B3_only_errors"]) == (0, 1)
    # F1 averages (+1, 0) and F2 contributes -1. With two families the 95% limits
    # are the two family means, each drawn twice with probability 1/4.
    assert _estimate(safety) == (-0.25, -1, 0.5)
    assert safety["planned_difference_bounds"] == {"low": -0.25, "high": -0.25}
    routing = report["overall"]["routing"]
    assert _estimate(routing["B3_minus_A3_recall"]) == (-0.625, -1, -0.25)
    assert _estimate(routing["A3_minus_B3_agent_calls"]) == (2.5, 1, 4)
    assert (routing["required_roles"], routing["B3_hits"], routing["A3_hits"]) == (6, 3, 6)
    for axis, expected in (
        ("source", {"source_a": 0.5, "source_b": -1}),
        ("trigger_event_type", {"scan": 0, "note": 0}),
        ("expected_decision", {NEED: 1, DEFER: -0.5}),
    ):
        groups = report["by_" + axis]
        assert {key: g["false_pass"]["mean_family_difference"] for key, g in groups.items()} == expected


def test_planned_bounds_include_an_entirely_unpaired_family_and_failed_fallback_is_unobserved():
    ready = replace(BASE, expected_decision=READY, b2=DEFER, b3=READY)
    rows = [
        ready,
        replace(ready, status="incomplete", b2=READY, b3=NEED),
        replace(ready, status="incomplete", b2=None, b3=DEFER),
        replace(ready, family="F2", status="failed", b2=None, b3=DEFER),
        replace(ready, family="F2", audited=False, b2=DEFER, b3=NEED),
    ]
    result = analyze_references(rows)["overall"]["over_deferral"]
    assert result["status_counts"] == {"completed": 2, "incomplete": 2, "failed": 1}
    assert result["planned_scenarios"] == 5 and result["planned_families"] == 2
    assert result["paired_scenarios"] == result["eligible_families"] == 1
    assert result["unpaired_scenarios"] == 4 and result["audit_excluded"] == 1
    assert _estimate(result) == (1, None, None)
    # Assigning s = -1 or +1 to every missing pair gives F1 = (1 + 2s)/3 and F2 = s.
    assert result["planned_difference_bounds"] == {"low": -0.666667, "high": 1}
    assert result["B2"] == {
        "observed_errors": 1, "observed_outputs": 2, "no_output": 2, "paired_errors": 1,
        "errors_per_planned": 0.2, "errors_per_observed": 0.5, "errors_per_paired": 1,
    }
    assert result["B3"] == {
        "observed_errors": 2, "observed_outputs": 3, "no_output": 1, "paired_errors": 0,
        "errors_per_planned": 0.4, "errors_per_observed": 0.666667, "errors_per_paired": 0,
    }


def test_no_references_leave_rates_bounds_and_intervals_undefined():
    report = analyze_references([])
    assert report["by_source"] == report["by_trigger_event_type"] == report["by_expected_decision"] == {}
    overall = report["overall"]
    for metric in overall.values():
        assert metric["planned_scenarios"] == metric["paired_scenarios"] == metric["eligible_families"] == 0
    for safety in (overall["false_pass"], overall["over_deferral"]):
        assert _estimate(safety) == (None, None, None)
        assert safety["planned_difference_bounds"] == {"low": None, "high": None}
        for arm in (safety["B2"], safety["B3"]):
            assert arm["errors_per_planned"] is arm["errors_per_observed"] is arm["errors_per_paired"] is None
    for key in ("B3_minus_A3_recall", "A3_minus_B3_agent_calls"):
        assert _estimate(overall["routing"][key]) == (None, None, None)


def test_many_cutoffs_in_one_family_never_create_between_family_precision():
    overall = analyze_references([
        BASE, replace(BASE, b2=NEED, a3_eligible=False), replace(BASE, required=0, b3_hits=0, a3_hits=0),
    ])["overall"]
    safety, routing = overall["false_pass"], overall["routing"]
    assert safety["paired_scenarios"] == 3 and safety["eligible_families"] == 1
    assert safety["between_family_sd"] is None
    assert _estimate(safety) == (0.666667, None, None)
    assert routing["empty_required_sets"] == 1
    assert routing["paired_scenarios"] == routing["eligible_families"] == 1
    assert _estimate(routing["B3_minus_A3_recall"]) == (-0.5, None, None)
    assert _estimate(routing["A3_minus_B3_agent_calls"]) == (2, None, None)
