"""Date-only fixtures for the retrospective ACRIN source audit."""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from scripts import audit_acrin_sources as audit


def _event(name, day, column="A0e17d", row="A0.1"):
    return SimpleNamespace(
        event_id=name, occurred_at=date(1960, 1, 1) + timedelta(days=day),
        event_type="observation", source_record_locator=row,
        source_fields={"offset_days": column}, facts={"offset_days": day},
    )


def _receipt(name, day, assessed, *, has_result=True):
    event = _event(name, day, "rec", f"F1.{name}")
    event.event_type = "follow_up"
    event.facts["assessment_offset_days"] = assessed
    if has_result:
        # Only the presence of this field matters to the window calculation.
        event.facts["progression_assessment"] = object()
    return event


def _case(family, *events):
    return SimpleNamespace(case_id=family, timeline=sorted(events, key=lambda event: event.occurred_at))


def test_interval_bins_include_the_upper_bound_and_weight_families_separately():
    pairs = [("many", d) for d in (0, 1, 7, 8, 14, 15, 30, 31, 60, 61, 90)] + [("one", 91)]
    assert audit._distribution(pairs) == {
        "records": 12, "families": 2, "positive": 11, "median_days": 22.5,
        "positive_median_days": 30, "median_of_family_medians_days": 53,
        "min_days": 0, "max_days": 91,
        "bins_days": {"0": 1, "1-7": 2, "8-14": 2, "15-30": 2, "31-60": 2, "61-90": 2, ">90": 1},
    }
    empty = audit._distribution([])
    assert empty["families"] == empty["records"] == empty["positive"] == sum(empty["bins_days"].values()) == 0
    for key in ("median_days", "positive_median_days", "median_of_family_medians_days", "min_days", "max_days"):
        assert empty[key] is None
    assert audit._distribution([("only", 0)])["positive_median_days"] is None


@pytest.mark.parametrize("value", [None, True, False, -1, 1.0, "1"])
def test_invalid_intervals_are_not_binned_as_days(value):
    with pytest.raises(ValueError):
        audit._distribution([("family", value)])


def test_two_interleaved_scans_are_paired_by_physical_row_not_event_order():
    case = _case(
        "family", _event("scan1", -3, "IMe10d", "IM.1"), _event("scan2", -1, "IMe10d", "IM.2"),
        _event("read2", -1, "IMe11d", "IM.2"), _event("read1", 5, "IMe11d", "IM.1"),
    )
    assert list(audit._paired_dates(case, "IMe10d", "IMe11d")) == [
        (case.timeline[0].occurred_at, case.timeline[3].occurred_at),
        (case.timeline[1].occurred_at, case.timeline[2].occurred_at),
    ]
    intervals, _ = audit._intervals([case])
    assert intervals["pet_scan_to_read"]["median_days"] == 4
    assert intervals["pet_scan_to_read"]["bins_days"]["0"] == 1


@pytest.mark.parametrize("rows", [
    [("IMe10d", "IM.1")],
    [("IMe11d", "IM.1")],
    [("IMe10d", "IM.1"), ("IMe11d", "IM.2")],
    [("IMe10d", "IM.1"), ("IMe10d", "IM.1"), ("IMe11d", "IM.1")],
    [("IMe10d", None), ("IMe11d", None)],
])
def test_missing_duplicate_or_cross_row_pairs_cannot_support_a_timing_claim(rows):
    case = _case("f", *[_event(str(i), i, column, row) for i, (column, row) in enumerate(rows)])
    with pytest.raises(ValueError):
        list(audit._paired_dates(case, "IMe10d", "IMe11d"))


def test_negative_scan_and_follow_up_intervals_fail_closed():
    bad_scan = _case("f", _event("scan", 2, "IMe10d", "IM.1"), _event("read", 1, "IMe11d", "IM.1"))
    for case in (bad_scan, _case("f", _receipt("r", 3, 4))):
        with pytest.raises(ValueError):
            audit._intervals([case])


@pytest.mark.parametrize("column", ["offset_days", "assessment_offset_days"])
def test_boolean_date_is_rejected_before_integer_subtraction(column):
    receipt = _receipt("r", 1, 0)
    receipt.facts[column] = True
    with pytest.raises(ValueError):
        audit._intervals([_case("f", receipt)])


def test_overlap_keeps_distinct_form_cutoff_pairs_and_deduplicates_within_family():
    assert audit._window_summary([
        ("a", "form1", "trigger"), ("a", "form2", "trigger"),
        ("a", "form2", "other"), ("b", "form1", "trigger"),
    ]) == {"record_cutoff_pairs": 4, "scenarios": 3, "forms": 3, "families": 2}


def test_receipt_day_is_excluded_and_equal_dates_do_not_imply_a_timeline_notice():
    case = _case(
        "f", _event("start", 0), _event("next", 1), _event("x", 2), _event("y", 2),
        _receipt("a", 3, 0), _event("same_day_as_a", 3), _receipt("b", 4, 1),
        _receipt("c", 5, 5), _event("same_day_as_c", 5), _receipt("d", 6, 6),
        _receipt("no_result", 7, 0, has_result=False),
    )
    intervals, _ = audit._intervals([case])
    follow = intervals["follow_up_assessment_to_receipt"]
    assert (follow["records"], follow["positive"], follow["with_progression_assessment"]) == (5, 3, 4)
    assert follow["receipt_order_notices"] == {"zero_interval": 1, "positive_interval": 1}
    # a covers days 0,1,2 (4 events). b covers 1,2,3 (5 events), including a itself.
    assert follow["assessment_day_inclusive_to_before_receipt"] == {
        "record_cutoff_pairs": 9, "scenarios": 6, "forms": 2, "families": 1,
    }
    assert follow["strictly_between_dates"] == {
        "record_cutoff_pairs": 7, "scenarios": 5, "forms": 2, "families": 1,
    }
    assert follow["distinct_family_days"] == {
        "assessment_day_inclusive_to_before_receipt": 4, "strictly_between_dates": 3,
    }


def test_same_receipt_day_order_is_separate_from_date_windows_and_excludes_self():
    case = _case("f", _receipt("b", 5, 5), _event("z", 5), _event("a", 5),
                 _receipt("c", 5, 3), _receipt("d", 5, 2, has_result=False))
    follow = audit._intervals([case])[0]["follow_up_assessment_to_receipt"]
    assert follow["assessment_day_inclusive_to_before_receipt"]["scenarios"] == 0
    assert follow["strictly_between_dates"]["scenarios"] == 0
    # a precedes both b and c, b precedes c. d has no mapped progression value.
    assert follow["receipt_day_before_by_event_id"] == {
        "record_cutoff_pairs": 3, "scenarios": 2, "forms": 2, "families": 1,
    }


def test_reversed_radiotherapy_is_preserved_and_counted_by_form_and_family():
    reversed_case = _case(
        "flagged", _event("first1", 2, "T1e2d", "T1.1"), _event("last1", -2, "T1e3d", "T1.1"),
        _event("first2", 8, "T1e2d", "T1.2"), _event("last2", 1, "T1e3d", "T1.2"),
    )
    normal = _case(
        "other", _event("first", 1, "T1e2d", "T1.1"), _event("last", 5, "T1e3d", "T1.1"),
        _event("first2", 9, "T1e2d", "T1.2"), _event("last2", 9, "T1e3d", "T1.2"),
    )
    before = [(e.event_id, e.occurred_at) for e in reversed_case.timeline]
    intervals, flagged = audit._intervals([reversed_case, normal])
    assert intervals["reversed_radiotherapy"] == {"pairs": 2, "families": 1, "max_reversal_days": 7}
    assert flagged == {"flagged"}
    assert [(e.event_id, e.occurred_at) for e in reversed_case.timeline] == before
    assert audit._intervals([normal])[0]["reversed_radiotherapy"]["max_reversal_days"] is None
