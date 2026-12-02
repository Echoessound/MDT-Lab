import time

from fastapi.testclient import TestClient
import pytest

from mdt_demo.api import create_app


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        yield client


def _wait_run(client: TestClient, run_id: str, targets: set[str], timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/v2/orchestration/runs/{run_id}")
        assert res.status_code == 200
        data = res.json()["data"]
        if data["status"] in targets:
            return data
        time.sleep(0.03)
    pytest.fail(f"Run {run_id} did not reach {targets}; last status={data['status']}")


def test_custom_agent_crud_persona_guard_and_trial(client):
    agents = client.get("/api/v2/orchestration/agents").json()["data"]
    assert len(agents) >= 8

    # Business vars in system_prompt must be rejected (Echo-WorkStation parity)
    bad = client.post("/api/v2/orchestration/agents", json={
        "name": "非法变量 Agent",
        "system_prompt": "请分析 {{node:upstream}}",
        "toolset": "none",
    })
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "INVALID_PERSONA_VARS"

    created = client.post("/api/v2/orchestration/agents", json={
        "name": "放疗科会诊专家",
        "role_tag": "radiation",
        "description": "评估胸部放疗靶区与放射性肺炎风险",
        "system_prompt": "你是放射治疗科专家，当前使用模型 {{model}}。",
        "toolset": "evidence_readonly",
        "output_contract": "artifact_freeform",
    })
    assert created.status_code == 201
    agent_id = created.json()["data"]["id"]

    trial = client.post(f"/api/v2/orchestration/agents/{agent_id}/trial", json={
        "prompt": "请核查 E002 截点资料是否足够放疗。",
        "case_id": "LUNG-SYN-001",
        "case_version": 1,
        "trigger_event_id": "E002",
        "mode": "mock",
    })
    assert trial.status_code == 200
    tdata = trial.json()["data"]
    assert "E003" not in tdata["prompt_rendered"]
    assert tdata["reasoning_text"]
    assert len(tdata["tool_logs"]) == 3

    deleted = client.delete(f"/api/v2/orchestration/agents/{agent_id}")
    assert deleted.status_code == 200 and deleted.json()["data"]["deleted"]


def test_workflow_dag_validation_rejects_cycles_and_non_upstream_refs(client):
    agent_id = client.get("/api/v2/orchestration/agents").json()["data"][0]["id"]

    cycle = client.post("/api/v2/orchestration/workflows", json={
        "name": "环路测试模板",
        "nodes": [
            {"key": "a", "agent_id": agent_id, "prompt_template": "{{input}}"},
            {"key": "b", "agent_id": agent_id, "prompt_template": "{{node:a}}"},
        ],
        "edges": [
            {"source": "a", "target": "b"},
            {"source": "b", "target": "a"},
        ],
    })
    assert cycle.status_code == 422
    assert cycle.json()["error"]["code"] == "WORKFLOW_CYCLE_DETECTED"

    bad_ref = client.post("/api/v2/orchestration/workflows", json={
        "name": "未连接上游引用",
        "nodes": [
            {"key": "a", "agent_id": agent_id, "prompt_template": "{{input}}"},
            {"key": "b", "agent_id": agent_id, "prompt_template": "{{node:a}}"},
        ],
        "edges": [],
    })
    assert bad_ref.status_code == 422
    assert bad_ref.json()["error"]["code"] == "WORKFLOW_INVALID_UPSTREAM_REF"


def test_parallel_mdt_approval_gate_artifact_registration_and_temporal_boundary(client):
    workflows = client.get("/api/v2/orchestration/workflows").json()["data"]
    mdt_tpl = next(w for w in workflows if w["seed_key"] == "mdt-parallel-approval")

    started = client.post("/api/v2/orchestration/runs", json={
        "template_id": mdt_tpl["id"],
        "case_id": "LUNG-SYN-001",
        "case_version": 1,
        "trigger_event_id": "E002",
        "input_text": "请评估当前截点能否推进多学科定案",
        "mode": "mock",
    })
    assert started.status_code == 202
    run_id = started.json()["data"]["id"]

    paused = _wait_run(client, run_id, {"awaiting_approval"})
    nodes_by_key = {n["node_key"]: n for n in paused["nodes"]}
    for k in ("oncology_node", "radiology_node", "surgery_node", "pathology_node"):
        assert nodes_by_key[k]["status"] == "success"
        # E003..E006 occur after E002 and must never leak into rendered prompts
        assert "E003" not in (nodes_by_key[k]["prompt_rendered"] or "")
    assert nodes_by_key["chair_summary"]["status"] == "awaiting_approval"

    approved = client.post(f"/api/v2/orchestration/runs/{run_id}/nodes/chair_summary/approve")
    assert approved.status_code == 200
    done = _wait_run(client, run_id, {"success"})
    assert len(done["artifacts"]) == 1
    assert done["artifacts"][0]["kind"] == "markdown"
    assert "LUNG-SYN-001" in done["artifacts"][0]["name"]


def test_workflow_cancel_recover_and_resume(tmp_path):
    from mdt_demo.research.service import ResearchService

    svc = ResearchService(tmp_path, event_delay=0)
    try:
        wf = next(w for w in svc.orchestration.list_workflows() if w["seed_key"] == "mdt-parallel-approval")
        run = svc.orchestration.start_workflow_run({
            "template_id": wf["id"],
            "case_id": "LUNG-SYN-001",
            "case_version": 1,
            "trigger_event_id": "E002",
            "mode": "mock",
        })
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = svc.orchestration.get_run(run["id"])
            if cur["status"] == "awaiting_approval":
                break
            time.sleep(0.02)
        assert cur["status"] == "awaiting_approval"
    finally:
        svc.close()

    # Re-open service -> startup recover() marks awaiting/running as failed/interrupted
    svc2 = ResearchService(tmp_path, event_delay=0)
    try:
        recovered = svc2.orchestration.get_run(run["id"])
        assert recovered["status"] == "failed"
        chair = next(n for n in recovered["nodes"] if n["node_key"] == "chair_summary")
        assert chair["status"] == "interrupted"

        resumed = svc2.orchestration.resume_run(run["id"])
        assert resumed["status"] in {"running", "awaiting_approval"}
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            cur = svc2.orchestration.get_run(run["id"])
            if cur["status"] == "awaiting_approval":
                break
            time.sleep(0.02)
        assert cur["status"] == "awaiting_approval"

        cancelled = svc2.orchestration.cancel_run(run["id"])
        assert cancelled["status"] == "cancelled"
    finally:
        svc2.close()
