"""A selected batch must not recover spent request slots after a crash or ledger loss."""

from contextlib import closing
import json
import sqlite3
import sys

import httpx
import pytest

from mdt_demo.research.llm_benchmark import _llm_trajectory
from mdt_demo.research.llm_checkpoint import (
    CHECKPOINT, STATUS, BatchPaused, TrajectoryCheckpoint, check_selection_checkpoint, open_checkpoint,
)
from mdt_demo.research.provider import RunLLM
from mdt_demo.research.seeds import seed_cases
from scripts import run_llm_benchmark as benchmark
from test_pilot_run_selection import pilot_release
from test_research_plan_milestones import _make_llm_config, _public_resolver, _smart_llm_transport


@pytest.mark.parametrize("failure", [KeyboardInterrupt, RuntimeError])
@pytest.mark.parametrize("when", ["initial", "retry", "last_role"])
def test_unexpected_exit_inside_transport_keeps_the_slot_open_and_charged(tmp_path, monkeypatch, failure, when):
    """No receipt can be attributed to the next specialist or counted as a completed attempt."""
    monkeypatch.setattr("time.sleep", lambda _: None)
    case = seed_cases()[0]
    upstream = _smart_llm_transport()
    sent = []
    slots = 1 if when == "initial" else 2
    binding = {"request_limit": slots}
    plan = {"dataset": {"dev_selection": binding}, "scenarios": [{"scenario_id": "sample"}]}

    def handler(request):
        sent.append(1)
        if len(sent) == slots:
            raise failure("private failure detail")
        return httpx.Response(503) if when == "retry" else upstream.handle_request(request)

    with open_checkpoint(tmp_path, plan, resume=False, max_requests=slots) as (db, budget):
        checkpoint = TrajectoryCheckpoint(db, tmp_path, plan, budget, None, False)
        llm = checkpoint.bind_llm(RunLLM(_make_llm_config(), resolver=_public_resolver,
                                         transport=httpx.MockTransport(handler)))
        with pytest.raises(KeyboardInterrupt if failure is KeyboardInterrupt else BatchPaused):
            checkpoint.run("sample", "B3", lambda: _llm_trajectory(case, case, "E003", "B3", llm))
        assert len(sent) == checkpoint.used == slots
        assert len(llm.attempt_log) == slots - 1
        assert [tuple(row) for row in db.execute("SELECT retry, ended IS NULL FROM requests ORDER BY id")] == (
            [(0, 0)] * (slots - 1) + [(int(when == "retry"), 1)]
        )
        state, result, meter, error = db.execute("SELECT state, result, meter, error FROM attempts").fetchone()
        assert state == "interrupted" and result is None and "private" not in error
        assert (json.loads(meter)["llm_calls"] if meter else 0) == slots - 1
    check_selection_checkpoint(tmp_path, binding, resume=True)
    with open_checkpoint(tmp_path, plan, resume=True, max_requests=slots) as (db, budget):
        for retry, reason in ((False, "retry_failed_required"), (True, "request_budget")):
            checkpoint = TrajectoryCheckpoint(db, tmp_path, plan, budget, None, retry)
            assert checkpoint.used == slots
            with pytest.raises(BatchPaused, match=reason):
                checkpoint.run("sample", "B3", lambda: pytest.fail("spent slot reissued"))


def test_deleted_receipt_cannot_reset_budget_before_dns(pilot_release, tmp_path, monkeypatch):
    directory = tmp_path / "batch"
    args = ["benchmark", *pilot_release["args"], "--max-requests", "1", "--output-dir", str(directory),
            "--base-url", "https://fixture.example.com/v1", "--model", "fixture", "--sleep-seconds", "0"]
    monkeypatch.setenv("MDT_LLM_API_KEY", "offline-selection-fixture")
    monkeypatch.setattr(benchmark, "RunLLM", lambda config, **kw: RunLLM(
        config, resolver=_public_resolver, transport=_smart_llm_transport(), **kw))
    monkeypatch.setattr(sys, "argv", args)
    assert benchmark.main() == 3
    status = (directory / STATUS).read_bytes()
    assert json.loads(status)["request_slots_reserved"] == 1
    with closing(sqlite3.connect(directory / CHECKPOINT)) as db, db:
        plan = json.loads(db.execute("SELECT plan FROM manifest").fetchone()[0])
        assert "pilot_run_audit.py" in plan["implementation_sha256"]
        assert db.execute("DELETE FROM requests WHERE ended IS NOT NULL").rowcount == 1

    def forbidden(*args, **kwargs):
        pytest.fail("corrupt checkpoint reached DNS or provider")

    monkeypatch.setattr(benchmark, "public_dns_routing", forbidden)
    monkeypatch.setattr(benchmark, "RunLLM", forbidden)
    monkeypatch.setattr(sys, "argv", [*args, "--resume", "--retry-failed", "--public-dns"])
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    assert exc.value.code == 2
    assert (directory / STATUS).read_bytes() == status


def test_failed_request_insert_rolls_back_counter_and_permits_retry(tmp_path):
    binding = {"request_limit": 1}
    plan = {"dataset": {"dev_selection": binding}, "scenarios": [{"scenario_id": "sample"}]}
    with open_checkpoint(tmp_path, plan, resume=False, max_requests=1) as (db, budget):
        checkpoint = TrajectoryCheckpoint(db, tmp_path, plan, budget, None, False)
        db.execute("""CREATE TEMP TRIGGER reject_slot BEFORE INSERT ON requests
                      BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END""")
        with pytest.raises(BatchPaused, match="trajectory_exception"):
            checkpoint.run("sample", "B0", lambda: checkpoint.before_request(0))
        assert checkpoint.used == 0
    check_selection_checkpoint(tmp_path, binding, resume=True)
    with open_checkpoint(tmp_path, plan, resume=True, max_requests=1) as (db, budget):
        checkpoint = TrajectoryCheckpoint(db, tmp_path, plan, budget, None, True)

        def retry():
            checkpoint.before_request(0)
            checkpoint.after_request({"llm_calls": 1, "retry_count": 0})
            return {"status": "completed"}

        checkpoint.run("sample", "B0", retry)
        assert checkpoint.used == 1
    check_selection_checkpoint(tmp_path, binding, resume=True)


@pytest.fixture
def interrupted(tmp_path):
    binding = {"request_limit": 2}
    plan = {"dataset": {"dev_selection": binding}, "scenarios": [{"scenario_id": "sample"}]}
    with open_checkpoint(tmp_path, plan, resume=False, max_requests=2) as (db, budget):
        checkpoint = TrajectoryCheckpoint(db, tmp_path, plan, budget, None, False)
        checkpoint.publish_status("running")

        def crash_during_retry():
            checkpoint.before_request(0)
            checkpoint.after_request({"llm_calls": 1, "retry_count": 0})
            checkpoint.before_request(1)
            raise SystemExit

        with pytest.raises(SystemExit):
            checkpoint.run("sample", "B0", crash_during_retry)
    assert json.loads((tmp_path / STATUS).read_bytes())["request_slots_reserved"] == 0
    check_selection_checkpoint(tmp_path, binding, resume=True)
    return plan


def test_unconfirmed_retry_remains_charged_despite_stale_status(interrupted, tmp_path):
    with open_checkpoint(tmp_path, interrupted, resume=True, max_requests=2) as (db, budget):
        checkpoint = TrajectoryCheckpoint(db, tmp_path, interrupted, budget, None, True)
        assert checkpoint.used == 2
        assert checkpoint.counts()["interrupted"] == 1
        with pytest.raises(BatchPaused, match="request_budget"):
            checkpoint.run("sample", "B0", lambda: pytest.fail("spent slot reused"))


@pytest.mark.parametrize("fault", [
    "DELETE FROM requests WHERE ended IS NULL",
    "UPDATE requests SET attempt=99 WHERE ended IS NULL",
    "UPDATE attempts SET meter=NULL",
    "UPDATE requests SET retry=1 WHERE ended IS NOT NULL",
    "UPDATE selection_budget SET reserved=1",
    "DROP TABLE selection_budget",
])
def test_ledger_rechecked_under_lock_after_successful_preflight(interrupted, tmp_path, fault):
    with closing(sqlite3.connect(tmp_path / CHECKPOINT)) as db, db:
        db.execute(fault)
    with pytest.raises(ValueError):
        check_selection_checkpoint(tmp_path, interrupted["dataset"]["dev_selection"], resume=True)
    with pytest.raises(ValueError, match="账本"), open_checkpoint(tmp_path, interrupted, True, 2):
        pytest.fail("damaged ledger opened for execution")


def test_status_cannot_show_more_reservations_than_restored_ledger(interrupted, tmp_path):
    status_path = tmp_path / STATUS
    status = json.loads(status_path.read_bytes())
    status["request_slots_reserved"] = 2
    status_path.write_text(json.dumps(status))
    with closing(sqlite3.connect(tmp_path / CHECKPOINT)) as db, db:
        db.execute("DELETE FROM requests WHERE ended IS NULL")
        db.execute("UPDATE selection_budget SET reserved=1")
    with pytest.raises(ValueError):
        check_selection_checkpoint(tmp_path, interrupted["dataset"]["dev_selection"], resume=True)
