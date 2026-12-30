"""Check cutoff isolation across persisted workflow branches and approvals."""

from contextlib import closing
import json
import time

import pytest

from mdt_demo.api_schemas import APIError
from mdt_demo.research.engine import freeze_context
from mdt_demo.research.schemas import ResearchCase
from mdt_demo.research.seeds import seed_cases
from mdt_demo.research.service import ResearchService


@pytest.fixture
def studio(tmp_path):
    case = seed_cases()[0].model_dump(mode="json")
    case.update(case_id="SYN-CUTOFF", title="STATIC_TITLE", data_notes=["STATIC_NOTE"])
    # Both a later technical ID on the same day and a later date must be excluded.
    case["timeline"][2].update(occurred_at=case["timeline"][1]["occurred_at"], title="SAME_DAY_LATER")
    case["timeline"][3]["facts"]["record_note"] = "FUTURE_ONLY"
    case["unplaced_records"] = [{
        "record_id": "UNDATED", "title": "UNDATED_TITLE", "facts": {"note": "UNDATED_ONLY"},
        "source": case["provenance"][0]["source_name"], "source_record_id": "UNDATED",
        "source_record_locator": "fixture", "source_fields": {"note": "note"},
    }]
    with closing(ResearchService(tmp_path, event_delay=0)) as service:
        service.store.seed([ResearchCase.model_validate(case).model_dump(mode="json")])
        yield service.orchestration


_BOUND = {"case_id": "SYN-CUTOFF", "case_version": 1, "trigger_event_id": "E002"}


def _wait(studio, run_id, expected):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run = studio.get_run(run_id)
        if run["status"] == expected:
            return run
        assert run["status"] != "failed", run["error"]
        time.sleep(0.01)
    pytest.fail(f"Expected {expected}, last state {run['status']}")


def _pause(studio, *, bound=True):
    template = next(w for w in studio.list_workflows() if w["seed_key"] == "mdt-parallel-approval")
    run = studio.start_workflow_run({
        "template_id": template["id"], "input_text": "核对当前资料", "mode": "mock",
        **(_BOUND if bound else {}),
    })
    _wait(studio, run["id"], "awaiting_approval")
    return run["id"]


def _snapshot(studio, run_id):
    with studio.store._lock:
        raw = studio.store._db.execute(
            "SELECT input_snapshot_json FROM workflow_runs WHERE id=?", (run_id,),
        ).fetchone()[0]
    return json.loads(raw)


def _assert_isolated(value):
    text = json.dumps(value, ensure_ascii=False)
    for marker in (
        '"patient"', '"age"', '"sex"', "58岁", "female", "STATIC_TITLE", "STATIC_NOTE",
        "E003", "E004", "E005", "E006", "SAME_DAY_LATER", "FUTURE_ONLY", "UNDATED",
        "可见事件 2/6", "隔离 1 组",
    ):
        assert marker not in text


def test_cutoff_only_snapshot_parallel_prompts_and_artifact_survive_resume(studio):
    run_id = _pause(studio)
    snapshot = _snapshot(studio, run_id)
    ctx = snapshot["context"]
    assert snapshot["context_version"] == "cutoff-only-v1"
    assert "frozen" not in ctx and "unplaced_records" not in ctx
    assert ctx["visible_event_count"] == 2
    assert {item["event_id"] for item in ctx["registry"]} == {"E001", "E002"}
    _assert_isolated(snapshot)

    assert studio.recover() == 1
    studio.resume_run(run_id)
    _wait(studio, run_id, "awaiting_approval")
    studio.approve_node(run_id, "chair_summary")
    done = _wait(studio, run_id, "success")
    nodes = {node["node_key"]: node for node in done["nodes"]}
    assert "[E002]" in nodes["oncology_node"]["prompt_rendered"]
    assert "E002:imaging_complete" in nodes["radiology_node"]["prompt_rendered"]
    assert nodes["oncology_node"]["output_text"] in nodes["chair_summary"]["prompt_rendered"]
    assert "E002" in done["artifacts"][0]["content"]
    assert _snapshot(studio, run_id) == snapshot
    _assert_isolated(done)


@pytest.mark.parametrize("bound", [True, False], ids=["case", "text-only"])
def test_legacy_recovery_preserves_archive_and_only_allows_text_tasks(studio, bound):
    run_id = _pause(studio, bound=bound)
    legacy = _snapshot(studio, run_id)
    legacy.pop("context_version")
    ctx = legacy["context"]
    ctx.pop("visible_event_count")
    ctx["frozen"] = None
    if bound:
        case = ResearchCase.model_validate(studio.research.case(ctx["case_id"], ctx["case_version"]))
        ctx["frozen"] = freeze_context(case, ctx["trigger_event_id"]).model_dump(mode="json")
        ctx["case_summary"] += " · 患者 58岁/female"
    with studio.store._lock, studio.store._db:
        studio.store._db.execute(
            "UPDATE workflow_runs SET input_snapshot_json=? WHERE id=?", (json.dumps(legacy), run_id),
        )
        if bound:
            studio.store._db.execute(
                "UPDATE workflow_run_nodes SET output_text=? WHERE run_id=? AND node_key='oncology_node'",
                (ctx["case_summary"], run_id),
            )

    if bound:
        waiting = studio.get_run(run_id)
        with pytest.raises(APIError) as blocked:
            studio.approve_node(run_id, "chair_summary")
        assert (blocked.value.status_code, blocked.value.code) == (409, "LEGACY_CASE_CONTEXT")
        assert studio.get_run(run_id) == waiting

    assert studio.recover() == 1
    if bound:
        before = studio.get_run(run_id)
        assert before["status"] == "failed"
        assert "重新运行" in before["error"] and "resume" not in before["error"]
        with pytest.raises(APIError) as exc:
            studio.resume_run(run_id)
        assert (exc.value.status_code, exc.value.code) == (409, "LEGACY_CASE_CONTEXT")
        assert studio.get_run(run_id) == before
    else:
        studio.resume_run(run_id)
        _wait(studio, run_id, "awaiting_approval")
        studio.approve_node(run_id, "chair_summary")
        done = _wait(studio, run_id, "success")
        chair = next(node for node in done["nodes"] if node["node_key"] == "chair_summary")
        assert "0 条事件" in chair["tool_logs"][0]["summary"]
    assert _snapshot(studio, run_id) == legacy


@pytest.mark.parametrize("previous", [None, "canonical-mdt-rules-v2"])
def test_review_cannot_resume_with_old_partial_readiness_logic(studio, previous):
    run_id = _pause(studio)
    stored = _snapshot(studio, run_id)
    context = stored["context"]
    assert context["canonical_rule_version"] == "canonical-mdt-rules-v3"
    if previous is None:
        context.pop("canonical_rule_version")
    else:
        context["canonical_rule_version"] = previous
    with studio.store._lock, studio.store._db:
        studio.store._db.execute(
            "UPDATE workflow_runs SET input_snapshot_json=? WHERE id=?", (json.dumps(stored), run_id),
        )
    with pytest.raises(APIError) as blocked:
        studio.approve_node(run_id, "chair_summary")
    assert blocked.value.code == "LEGACY_CASE_CONTEXT"
    assert studio.recover() == 1
    with pytest.raises(APIError) as blocked:
        studio.resume_run(run_id)
    assert blocked.value.code == "LEGACY_CASE_CONTEXT"
    assert _snapshot(studio, run_id) == stored
