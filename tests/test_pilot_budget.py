import pytest

from mdt_demo.research import pilot_budget as budget

KINDS = ("observation", "imaging", "treatment", "follow_up")


def test_budget_keeps_shared_trajectory_and_retry_costs_separate():
    # B0 once, B1 four, A3 up to eight. B3 and A1 each visit up to 2k,
    # A4 visits k. B2 never makes additional calls.
    assert budget.balanced_request_bounds(KINDS, 6) == {
        "by_trigger": dict(zip(KINDS, (36, 46, 36, 46))),
        "planned_trajectories": 144, "routed_request_bound": 984, "default_request_limit": 1584,
    }
    result = budget.balanced_request_bounds(KINDS, 6, transport_retries=4, repeats=2)
    assert result["by_trigger"] == dict(zip(KINDS, (90, 115, 90, 115)))
    assert result["planned_trajectories"] == 288
    assert result["routed_request_bound"] == 4920 and result["default_request_limit"] == 7920


@pytest.mark.parametrize("triggers,quota,retries,repeats", [
    ((), 1, 1, 1), (("unknown",), 1, 1, 1), (KINDS * 2, 1, 1, 1),
    (KINDS, 0, 1, 1), (KINDS, True, 1, 1), (KINDS, 1, 0, 1),
    (KINDS, 1, 5, 1), (KINDS, 1, True, 1), (KINDS, 1, 1, False), (KINDS, 1, 1, -1),
])
def test_bad_budget_parameters(triggers, quota, retries, repeats):
    with pytest.raises(ValueError):
        budget.balanced_request_bounds(triggers, quota, transport_retries=retries, repeats=repeats)


@pytest.mark.parametrize("method,config", [
    ("B2", {}), ("B0", {"routing": "event"}), ("A1", {"routing": "adaptive"}),
    ("B3", {"discussion": 2}), ("A3", {"another_round": True}),
])
def test_rejects_unmodeled_work(monkeypatch, method, config):
    monkeypatch.setitem(budget.TRAJECTORY_SETTINGS, method, config)
    with pytest.raises(ValueError):
        budget.balanced_request_bounds(KINDS, 1)
