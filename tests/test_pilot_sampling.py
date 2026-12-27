"""Small exhaustive oracles for the development family assignment space."""

from collections import Counter
from itertools import product
from math import comb

import pytest

from mdt_demo.research.pilot_sampling import FamilyAssignments


SHORT = ("treatment", "1-3")
MEDIUM = ("treatment", "4-8")
OTHER = ("imaging", "4-8")


def _enumerate(options, quotas):
    """Brute force all family choices, independent of the counting recurrence."""
    names = sorted(options)
    assignments = []
    for choices in product(*[[None, *options[name]] for name in names]):
        pairs = [(name, cell) for name, cell in zip(names, choices) if cell is not None]
        if Counter(cell for _, cell in pairs) == Counter(quotas):
            assignments.append(pairs)
    return [dict(pairs) for pairs in sorted(assignments)]


def test_every_two_cell_assignment_has_one_rank_and_exact_inclusion_counts():
    eligibility = [set(), {SHORT}, {MEDIUM}, {SHORT, MEDIUM}]
    for allowed in product(eligibility, repeat=3):
        options = dict(zip(("c", "a", "b"), allowed))
        for a, b in product(range(3), repeat=2):
            quotas = {MEDIUM: b, SHORT: a}
            expected = _enumerate(options, quotas)
            space = FamilyAssignments(options, quotas)
            assert space.count == len(expected)
            assert [space.unrank(i) for i in range(space.count)] == expected
            inclusion = space.inclusion_counts()
            assert inclusion == {f: sum(f in row for row in expected) for f in options}
            assert sum(inclusion.values()) == (a + b) * space.count


def test_counting_ignores_slot_permutations_and_unused_cells():
    options = {"a": {SHORT, MEDIUM}, "b": {SHORT}, "c": {MEDIUM}, "d": {OTHER}}
    space = FamilyAssignments(options, {SHORT: 1, MEDIUM: 1})
    assert space.count == 3
    assert space.inclusion_counts() == {"a": 2, "b": 2, "c": 2, "d": 0}
    assert space.unrank(0) == {"a": SHORT, "c": MEDIUM}
    assert space.unrank(1) == {"a": MEDIUM, "b": SHORT}
    assert space.unrank(2) == {"b": SHORT, "c": MEDIUM}
    # 80 choose 40 exceeds the exact range of an IEEE 754 double.
    uniform = FamilyAssignments({str(i): {SHORT} for i in range(80)}, {SHORT: 40})
    assert uniform.count == comb(80, 40)
    assert set(uniform.inclusion_counts().values()) == {comb(79, 39)}
    assert len(uniform.unrank(uniform.count - 1)) == 40


def test_no_completion_and_empty_sample_are_distinct():
    for options, quotas in [
        ({"a": {SHORT, MEDIUM}, "b": set()}, {SHORT: 1, MEDIUM: 1}),
        ({"a": {SHORT, MEDIUM}, "b": {OTHER}, "c": {OTHER}}, {SHORT: 1, MEDIUM: 1, OTHER: 1}),
    ]:
        impossible = FamilyAssignments(options, quotas)
        assert impossible.count == 0 and impossible.inclusion_counts() == dict.fromkeys(options, 0)
        with pytest.raises(ValueError):
            impossible.unrank(0)
    for quotas in ({}, {SHORT: 0}):
        empty = FamilyAssignments({}, quotas)
        assert empty.count == 1 and empty.unrank(0) == {} and empty.inclusion_counts() == {}


def test_six_cell_design_matches_multinomial_when_all_families_can_fill_any_cell():
    quotas = {("group", str(i)): n for i, n in enumerate([6, 6, 2, 4, 2, 4])}
    space = FamilyAssignments({str(i): set(quotas) for i in range(37)}, quotas)
    count, remaining = 1, 37
    for quota in quotas.values():
        count *= comb(remaining, quota)
        remaining -= quota
    assert space.count == count
    assert set(space.inclusion_counts().values()) == {count * 24 // 37}
    for rank in (0, count // 2, count - 1):
        assert Counter(space.unrank(rank).values()) == Counter(quotas)


def test_results_are_independent_of_input_order_and_later_mutation():
    options = {"b": {SHORT, MEDIUM}, "a": {SHORT, MEDIUM}, "c": {OTHER, SHORT}}
    quotas = {SHORT: 1, OTHER: 0, MEDIUM: 1}
    normal = FamilyAssignments(options, quotas)
    reverse = FamilyAssignments(dict(reversed(options.items())), dict(reversed(quotas.items())))
    options["b"].clear()
    quotas[MEDIUM] = 0
    normal.unrank(0).clear()
    normal.inclusion_counts().clear()
    assert normal.count == reverse.count == 4
    assert [normal.unrank(i) for i in range(4)] == [reverse.unrank(i) for i in range(4)]
    assert normal.inclusion_counts() == reverse.inclusion_counts() == {"a": 3, "b": 3, "c": 2}


@pytest.mark.parametrize("rank", [-1, 1, False, 0.0, None, "0"])
def test_rank_must_be_an_in_range_integer(rank):
    with pytest.raises(ValueError):
        FamilyAssignments({"a": {SHORT}}, {SHORT: 1}).unrank(rank)


@pytest.mark.parametrize("options,quotas", [
    ({"": {SHORT}}, {}), ({"  ": {SHORT}}, {}), ({1: {SHORT}}, {}), ({"a": [SHORT]}, {}),
    ({"a": {("a",)}}, {}), ({"a": {("a", 4)}}, {}), ({"a": {"xy"}}, {}),
    ({}, {(" ", "z"): 0}), ({}, {SHORT: False}), ({}, {SHORT: -1}), ({}, {MEDIUM: 1.5}),
    ([], {}), ({}, None),
])
def test_invalid_specification_is_rejected_before_counting(options, quotas):
    with pytest.raises(ValueError):
        FamilyAssignments(options, quotas)
