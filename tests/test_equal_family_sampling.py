"""Check the equal-inclusion design against an independent weighted Hall oracle."""

from collections import Counter
from fractions import Fraction
from itertools import combinations, product
import sys

import pytest

from mdt_demo.research.pilot_sampling import EqualFamilyAssignments, InfeasibleFamilyBalance
from scripts import prepare_acrin_pilot as pilot


_SHORT = ("treatment", "1-3")
_MEDIUM = ("treatment", "4-8")


def _hall(options, quotas):
    # For each nonempty set of cells, their eligible families must supply
    # at least the sum of the quotas at the common marginal probability.
    for size in range(1, len(quotas) + 1):
        for cells in combinations(quotas, size):
            available = sum(not eligible.isdisjoint(cells) for eligible in options.values())
            if available * sum(quotas.values()) < len(options) * sum(quotas[c] for c in cells):
                return False
    return True


def _verify_all_rounds(options, quotas):
    space = EqualFamilyAssignments(options, quotas)
    rate = Fraction(sum(quotas.values()), len(options))
    assert space.count == rate.denominator
    assert space.inclusion_counts() == dict.fromkeys(options, rate.numerator)
    for order in (sorted(options), sorted(options, reverse=True)):
        totals = Counter()
        for rank in range(space.count):
            draw = space.unrank(rank, order=order)
            assert Counter(draw.values()) == Counter(quotas)
            assert all(cell in options[f] for f, cell in draw.items())
            totals.update(draw.keys())
        assert totals == space.inclusion_counts()


def test_all_four_family_eligibility_graphs_including_reduced_fractions_and_census():
    choices = (set(), {_SHORT}, {_MEDIUM}, {_SHORT, _MEDIUM})
    for groups in product(choices, repeat=4):
        options = dict(zip("dcba", groups))
        for a, b in ((1, 1), (2, 1), (2, 2), (0, 3)):
            quotas = {_SHORT: a, _MEDIUM: b}
            if _hall(options, quotas):
                _verify_all_rounds(options, quotas)
            else:
                with pytest.raises(InfeasibleFamilyBalance):
                    EqualFamilyAssignments(options, quotas)


def test_three_short_treatment_families_cannot_fill_two_slots_at_24_of_37():
    # Synthetic eligibility, no actual family IDs, cutoffs or roster.
    common = {("observation", "1-3"), ("imaging", "4-8"), _MEDIUM,
              ("follow_up", "4-8"), ("follow_up", "9+")}
    options = {str(i): common | ({_SHORT} if i < 3 else set()) for i in range(37)}
    for k in (6, 7):
        quotas = {("observation", "1-3"): k, ("imaging", "4-8"): k, _SHORT: 2, _MEDIUM: k - 2,
                  ("follow_up", "4-8"): 2, ("follow_up", "9+"): k - 2}
        assert _hall(options, quotas) == (k == 7)
        if k == 6:
            with pytest.raises(InfeasibleFamilyBalance):
                EqualFamilyAssignments(options, quotas)
        else:
            _verify_all_rounds(options, quotas)


def test_invalid_rank_order_and_input_shape():
    options = {f: {_SHORT} for f in "abc"}
    space = EqualFamilyAssignments(options, {_SHORT: 2})
    for rank in (-1, 3, True, 1.0, "0"):
        with pytest.raises(ValueError):
            space.unrank(rank)
    for order in ("ab", "aba", "abcd", "abd"):
        with pytest.raises(ValueError):
            space.unrank(0, order=order)
    for quotas in ({}, {_SHORT: 4}, {_SHORT: True}, {_SHORT: 1.0}, {"bad": 1}):
        with pytest.raises(ValueError):
            EqualFamilyAssignments(options, quotas)
    for invalid in ({}, {"": {_SHORT}}, {"a": [_SHORT]}, {"a": {"bad"}}):
        with pytest.raises(ValueError):
            EqualFamilyAssignments(invalid, {_SHORT: 1})


def test_impossible_balance_has_specific_safe_cli_error(monkeypatch, capsys):
    def impossible(*args):
        raise InfeasibleFamilyBalance("private-family")

    monkeypatch.setattr(sys, "argv", ["pilot", "plan", "--assignment", "equal-family", "--families", "24"])
    monkeypatch.setattr(pilot.sources, "_verified_candidates", lambda _: ({}, [], []))
    monkeypatch.setattr(pilot, "_design", impossible)
    assert pilot.main() == 2
    out, err = capsys.readouterr()
    assert not out and "无法让每个候选族等概率入选" in err and "private" not in err


def test_swapped_cutoff_ids_rejected_even_if_the_selected_set_is_unchanged(monkeypatch):
    rows = [{"scenario_id": sid, "case_family_id": family, "trigger_event_type": "treatment",
             "visible_event_count": size} for sid, family, size in (("x", "a", 2), ("y", "b", 4))]
    monkeypatch.setattr(pilot, "_manifest_sha", lambda rows: "fixture")
    design = {"families": 2, "algorithm": pilot._ALGORITHMS["equal-family"], "candidate_manifest_sha256": "fixture",
              "coverage_with_reserve": {"by_trigger": {"treatment": {"1-3": 1, "4-8": 1}}}}
    space = EqualFamilyAssignments({"a": {_SHORT}, "b": {_MEDIUM}}, {_SHORT: 1, _MEDIUM: 1})
    swapped = {"a": {_SHORT: ["y"]}, "b": {_MEDIUM: ["x"]}}
    with pytest.raises(ValueError, match="与病例族分格不符"):
        pilot._draw(design, space, swapped, rows, [], b"01" * 32)
