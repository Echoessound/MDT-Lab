from itertools import combinations, product
import json
import sys

import pytest

from scripts import plan_acrin_dev_coverage as coverage
from test_acrin_source_replay import release


def test_history_cells_use_cutoff_inclusive_counts_and_distinct_families():
    pool = [("A", "imaging", n) for n in (1, 3, 4, 8, 9)] + [("B", "imaging", 12)]
    table, families = coverage._cells(pool)
    assert table["imaging"] == {
        "1-3": {"scenarios": 2, "families": 1}, "4-8": {"scenarios": 2, "families": 1},
        "9+": {"scenarios": 2, "families": 2},
    }
    assert not families["observation", "1-3"]
    for bad in (("", "treatment", 1), ("A", "unknown", 1), ("A", "treatment", True),
                ("A", "treatment", 0), ("A", "treatment", 4.5)):
        with pytest.raises(ValueError):
            coverage._cells([bad])


def _can_match(cells, demand, removed):
    # Independent augmenting-path matching, including cases where a greedy
    # assignment has to be displaced by a later, more constrained slot.
    owner = {}

    def assign(cell, visited):
        for family in sorted(cells[cell] - visited - removed):
            visited.add(family)
            if family not in owner or assign(owner[family], visited):
                owner[family] = cell
                return True
        return False

    return all(assign(cell, set()) for cell, count in demand.items() for _ in range(count))


def test_hall_slack_agrees_with_removing_every_subset_and_rematching():
    cells = {"a": set("ABC"), "b": set("AB"), "c": set("CD"), "d": set("DE")}
    constraints = coverage._constraints(cells)
    for counts in product(range(3), repeat=4):
        if not sum(counts):
            continue
        demand = dict(zip(cells, counts))
        slack = coverage._slack(constraints, demand)
        for n in range(6):
            possible = all(_can_match(cells, demand, set(removed)) for removed in combinations("ABCDE", n))
            assert possible == (slack >= n)


def test_overlapping_families_block_quotas_even_when_all_marginal_counts_suffice():
    pool = [(f, kind, 1) for kind in coverage.TRIGGERS[:2] for f in "ABC"]
    pool += [(f, kind, 5) for kind in coverage.TRIGGERS[2:] for f in "DEFGH"]
    _, cells = coverage._cells(pool)
    assert coverage._compare(cells, 2)["closest"] is None
    result = coverage._compare(cells, 1)
    assert result["feasible_quota_tables"] == 1 and result["coverage_with_reserve"] is None
    assert result["closest"]["removable_families_before_matching"] == 1


def _pool():
    common = [(kind, length) for kind, length in zip(coverage.TRIGGERS, (3, 6, 5, 10))]
    common.append(("follow_up", 8))
    return [(f"private-{n}", kind, length) for n in range(25) for kind, length in common] + [
        (f"private-{n}", "treatment", 3) for n in range(3)
    ]


def _source(pool):
    capacity = coverage.sources.packets._capacity([
        {"case_family_id": f, "trigger_event_type": kind, "split": "dev", "temporal_audit_passed": True}
        for f, kind, _ in pool
    ])
    return {"scope_sha256": "abc", "calibration_sha256": "def", "sources": {"zip_sha256": {}},
            "cutoffs": {"capacity": {
        "visible_without_notice": {"exclude_reversed_families": capacity}
    }}}, pool


def test_report_exposes_only_counts_and_stable_quotas(monkeypatch, capsys):
    pool = _pool()
    monkeypatch.setattr(coverage.sources, "_verified_development", lambda: _source(pool))
    monkeypatch.setattr(sys, "argv", ["plan"])
    assert coverage.main() == 0
    raw = capsys.readouterr().out
    pool.reverse()
    assert coverage.main() == 0 and capsys.readouterr().out == raw
    assert "private-" not in raw
    data = json.loads(raw)
    assert data["sample_drawn"] is False and data["provider_requests_sent"] == 0
    design = next(d for d in data["designs"] if d["families"] == 24)
    assert design["feasible_quota_tables"] == 28 and design["coverage_with_reserve_tables"] == 3
    assert design["closest"]["by_history"] == {"1-3": 9, "4-8": 9, "9+": 6}
    assert design["closest"]["removable_families_before_matching"] == 0
    candidate = design["coverage_with_reserve"]
    assert candidate["by_history"] == {"1-3": 8, "4-8": 12, "9+": 4}
    assert candidate["removable_families_before_matching"] == 1
    assert design["request_bounds"]["routed_request_bound"] == 984
    assert data["designs"][-1]["request_bounds"] is None


def test_abort_on_source_or_capacity_drift_without_disclosing_details(monkeypatch, capsys):
    source, pool = _source(_pool())
    monkeypatch.setattr(sys, "argv", ["plan"])
    monkeypatch.setattr(coverage.sources, "_verified_development", lambda: (source, pool[1:]))
    assert coverage.main() == 2
    output = capsys.readouterr()
    assert not output.out and "失败" in output.err and "private-" not in output.err
    monkeypatch.setattr(sys, "argv", ["plan", "--repeats", "0"])
    with pytest.raises(SystemExit):
        coverage.main()


def test_verified_pool_excludes_all_calibration_and_reversed_family_rows(release, monkeypatch):
    cases, rows, tasks = release
    excluded = {cases[0].case_id, cases[1].case_id}
    _, pool = coverage.sources._cutoffs_and_pool(cases, rows, tasks, {cases[1].case_id})
    expected = []
    for case in cases:
        if case.case_id in excluded:
            continue
        day = next(e.occurred_at for e in case.timeline if e.event_id.endswith("_register"))
        for index, trigger in enumerate(case.timeline, 1):
            if trigger.occurred_at < day or sum(e.occurred_at == trigger.occurred_at for e in case.timeline) > 1:
                continue
            expected.append((case.case_id, trigger.event_type, index))
    assert pool and sorted(pool) == sorted(expected)
    # The release fixture sets up a public, non-study example and rejects network access.
    inspect = coverage.sources.audit_source_events
    monkeypatch.setattr(coverage.sources, "audit_source_events",
                        lambda *args: {**inspect(*args), "zip_sha256": {}})
    result = coverage.plan()
    assert result["pool"]["families"] == len(cases) - 1
    assert all(not design["feasible_quota_tables"] for design in result["designs"])
