"""Capacity is an aggregate of disjoint development families, not a proposed draw."""

import json
import sys
from types import SimpleNamespace

import pytest

from scripts import prepare_acrin_calibration as organizer


def _row(family, event, *, ambiguous=False):
    return {
        "case_family_id": family, "trigger_event_type": event, "split": "dev",
        "temporal_audit_passed": True,
        "temporal_audit_warnings": ["same_day_ordering_notice"] if ambiguous else [],
    }


def test_balancing_needs_joint_family_capacity_not_just_per_type_counts():
    # Two types can both use A and B, but cannot both fill two slots with them.
    rows = [_row(family, event) for family in "AB" for event in ("observation", "imaging")]
    rows.extend(_row(family, event) for family in "CDEFGH" for event in ("follow_up", "treatment"))
    result = organizer._capacity(rows)
    assert result["families"] == 8
    assert min(group["families"] for group in result["by_trigger"].values()) == 2
    assert result["max_balanced_per_trigger"] == 1 and result["max_balanced_total"] == 4
    assert organizer._capacity(rows * 3)["max_balanced_total"] == 4
    assert organizer._capacity(rows + [_row("C", "imaging"), _row("D", "imaging")])["max_balanced_total"] == 8
    assert organizer._capacity(rows[4:])["max_balanced_total"] == 0
    assert organizer._capacity([])["max_balanced_total"] == 0


@pytest.mark.parametrize("change", [{"split": "test"}, {"temporal_audit_passed": False},
                                     {"trigger_event_type": "other"}])
def test_unknown_or_ineligible_records_are_rejected(change):
    with pytest.raises(ValueError, match="开发截点"):
        organizer._capacity([{**_row("one", "imaging"), **change}])


def test_capacity_excludes_every_cutoff_in_calibration_family_and_emits_only_counts(tmp_path, monkeypatch, capsys):
    rows = {f"private_{i}": _row(f"private_family_{i}", event)
            for i, event in enumerate(organizer.TRIGGERS)}
    rows["private_extra"] = _row("private_family_0", "imaging")
    rows["private_4"] = _row("private_family_4", "observation", ambiguous=True)
    scope = SimpleNamespace(dev=rows, subset_sha=organizer.SCOPE_SHA256)
    monkeypatch.setattr(organizer, "_development_index", lambda *args: scope)
    monkeypatch.setattr(organizer, "_verified_tasks", lambda: ({"private_0": {}}, b""))
    monkeypatch.setattr(organizer, "DESTINATION", tmp_path / "packets")
    monkeypatch.setattr(sys, "argv", ["organizer", "--capacity"])
    organizer.main()
    raw = capsys.readouterr().out
    assert "private_" not in raw and not organizer.DESTINATION.exists()
    data = json.loads(raw)
    assert data["excluded_scenarios"] == 2 and data["excluded_families"] == 1
    assert data["remaining_dev"]["max_balanced_total"] == 4
    assert data["without_same_day_notice"]["scenarios"] == 3
    assert data["without_same_day_notice"]["max_balanced_total"] == 0
    scope.subset_sha = "1" * 64
    with pytest.raises(ValueError, match="发布版"):
        organizer.development_capacity()
    monkeypatch.setattr(sys, "argv", ["organizer", "--capacity", "--build"])
    with pytest.raises(SystemExit):
        organizer.main()
    assert not organizer.DESTINATION.exists()
