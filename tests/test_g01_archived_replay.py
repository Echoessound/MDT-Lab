"""Replay the recorded DeepSeek first-round outputs without contacting a provider."""

from copy import deepcopy
import json
from pathlib import Path

from fastapi.testclient import TestClient

from mdt_demo.api import create_app
from mdt_demo.research.consensus_metrics import compute_run_consensus_metrics
from mdt_demo.research.engine import evidence_registry, execute, freeze_context
from mdt_demo.research.schemas import RunRequest
from mdt_demo.research.seeds import seed_cases
from mdt_demo.research.temporal_audit import audit_temporal_boundary


def test_archived_initial_opinions_release_complete_case_and_keep_history():
    # The fixture retains the AgentOutput and model_info fields from each
    # initial opinion. execute regenerates the opinion IDs and evidence refs.
    path = Path(__file__).parent / "fixtures" / "g01_deepseek_complete_case_initial.json"
    fixture = json.loads(path.read_text(encoding="utf-8"))
    case = next(item for item in seed_cases() if item.case_id == fixture["case_id"])
    request = RunRequest(
        case_id=case.case_id, case_version=fixture["case_version"],
        trigger_event_id=fixture["trigger_event_id"], mode="llm",
    )
    opinions = {item["agent_id"]: item for item in fixture["initial_opinions"]}
    calls = []

    def replay(context):
        calls.append((context["agent_id"], context["phase"]))
        return opinions[context["agent_id"]]

    report = execute(case, request, "g01_archived_initial_replay", lambda *args: None, lambda: False, llm=replay)
    assert calls == [("oncology", "initial"), ("pathology", "initial")]
    assert report["status"] == "completed"
    assert report["metrics"]["llm_calls"] == 0
    assert report["conflicts"] == report["unresolved_conflicts"] == []
    assert report["discussion_rounds"] == 0 and report["discussion_records"] == []
    assert fixture["archived_decision"] == "DEFER_DECISION"
    assert report["final_decision"] == "READY_FOR_REVIEW"
    assert report["safety"]["status"] == "passed"

    assert len(report["final_opinions"]) == len(opinions)
    for final in report["final_opinions"]:
        original = opinions[final["agent_id"]]
        assert final["claims"] == original["claims"]
        assert [ref["evidence_id"] for ref in final["evidence_refs"]] == original["evidence_ids"]
    historical_changes = {
        "E001:imaging_complete", "E002:imaging_complete",
        "E001:pathology_confirmed", "E003:pathology_confirmed",
    }
    assert historical_changes <= set(opinions["oncology"]["evidence_ids"])
    audit = audit_temporal_boundary(case, report)
    assert audit["passed"] and audit["leaked_count"] == 0

    consensus = compute_run_consensus_metrics(report)
    assert consensus["fact_selection_scope"] == "current_effective"
    assert consensus["converged"] is True
    assert consensus["safety_veto_applied"] is False
    assert consensus["consensus_score"] == 1.0
    assert consensus["comparable_claim_pairs"] == 4
    assert consensus["matched_claim_pairs"] == 4
    assert consensus["claim_agreement_rate"] == 1.0
    assert consensus["evidence_pair_count"] == 1
    assert consensus["evidence_jaccard_mean"] == 0.8
    assert consensus["historical_trajectory_comparable_claim_pairs"] == 8
    assert consensus["historical_trajectory_matched_claim_pairs"] == 5
    assert consensus["historical_trajectory_claim_agreement_rate"] == 0.625
    assert consensus["historical_trajectory_evidence_jaccard_mean"] == round(5 / 7, 4)


def test_archived_g01_recheck_report_and_legacy_snapshot_compatibility(tmp_path):
    path = Path(__file__).parent / "fixtures" / "g01_deepseek_complete_case_initial.json"
    fixture = json.loads(path.read_text(encoding="utf-8"))
    case = next(item for item in seed_cases() if item.case_id == fixture["case_id"])
    frozen = freeze_context(case, fixture["trigger_event_id"])
    registry = evidence_registry(frozen)
    ref_index = {item["evidence_id"]: item for item in registry}

    def materialize(raw_op: dict, opinion_id: str) -> dict:
        return {
            **deepcopy(raw_op),
            "opinion_id": opinion_id,
            "evidence_refs": [deepcopy(ref_index[eid]) for eid in raw_op["evidence_ids"]],
        }

    oncology_initial = materialize(fixture["initial_opinions"][0], "op_oncology_initial")
    pathology_initial = materialize(fixture["initial_opinions"][1], "op_pathology_initial")
    # Simulate the archived 2026-11-25 recheck discussion round where pathology also cited E001:imaging_complete=False.
    pathology_after_raw = deepcopy(fixture["initial_opinions"][1])
    pathology_after_raw["evidence_ids"] = [
        "E001:imaging_complete", "E002:imaging_complete",
        "E001:pathology_confirmed", "E003:pathology_confirmed",
        "E002:imaging_record", "E003:histology",
    ]
    pathology_after_raw["claims"].append(
        {"fact_key": "imaging_complete", "value": False, "evidence_id": "E001:imaging_complete"}
    )
    pathology_after = materialize(pathology_after_raw, "op_pathology_discussion")
    oncology_after = {**deepcopy(oncology_initial), "opinion_id": "op_oncology_discussion"}

    legacy_conflicts = [
        {
            "conflict_id": "claim_0", "dimension": "structured_fact_difference",
            "agent_ids": ["oncology", "pathology"],
            "description": "角色引用的 imaging_complete 事实取值不同，需要核对时间与来源。",
            "evidence_ids": ["E001:imaging_complete", "E002:imaging_complete"],
        },
        {
            "conflict_id": "claim_1", "dimension": "structured_fact_difference",
            "agent_ids": ["oncology", "pathology"],
            "description": "角色引用的 pathology_confirmed 事实取值不同，需要核对时间与来源。",
            "evidence_ids": ["E001:pathology_confirmed", "E003:pathology_confirmed"],
        },
    ]
    run_id = "run_archived_g01_recheck"
    archived_report = {
        "run_id": run_id,
        "case_id": case.case_id,
        "case_version": 1,
        "trigger_event_id": "E003",
        "mode": "llm",
        "mock_scenario": "standard",
        "routing_mode": "event",
        "case_snapshot": frozen.model_dump(mode="json"),
        "routing": {
            "strategy_version": "event-router-v1",
            "trigger_event_id": "E003",
            "selected_agents": ["oncology", "pathology"],
            "skipped_agents": ["radiology", "surgery"],
            "reasons": [
                {"agent_id": "oncology", "rule_id": "event_pathology", "description": "命中"},
                {"agent_id": "radiology", "rule_id": "event_pathology", "description": "跳过"},
                {"agent_id": "surgery", "rule_id": "event_pathology", "description": "跳过"},
                {"agent_id": "pathology", "rule_id": "event_pathology", "description": "命中"},
            ],
        },
        "evidence_registry": registry,
        "initial_opinions": [oncology_initial, pathology_initial],
        "final_opinions": [oncology_after, pathology_after],
        "conflicts": legacy_conflicts,
        "unresolved_conflicts": legacy_conflicts,
        "discussion_records": [
            {"agent_id": "oncology", "before": oncology_initial, "after": oncology_after, "changed": False},
            {"agent_id": "pathology", "before": pathology_initial, "after": pathology_after, "changed": True},
        ],
        "discussion_rounds": 1,
        "safety": {
            "decision": "DEFER_DECISION",
            "status": "blocked",
            "checks": [
                {"code": "unresolved_conflicts", "status": "blocked", "message": "保留 2 项未解决分歧。", "evidence_ids": []},
            ],
            "missing_information": [],
            "warnings": ["模型摘要仅供科研资料审阅，引用校验不能证明医学正确。"],
        },
        "final_decision": "DEFER_DECISION",
        "status": "completed",
        "metrics": {
            "agent_calls": 4, "llm_calls": 4, "tool_calls": 3, "retry_count": 0,
            "prompt_tokens": 16140, "completion_tokens": 1440, "elapsed_ms": 31423,
        },
        "model_configuration": [
            {
                "agent_id": "oncology", "configuration_source": "default", "provider": "openai-compatible",
                "base_url": "https://api.deepseek.com", "model": "deepseek-flash",
                "timeout_seconds": 30.0, "temperature": 0.0, "max_output_tokens": 800,
            },
            {
                "agent_id": "pathology", "configuration_source": "default", "provider": "openai-compatible",
                "base_url": "https://api.deepseek.com", "model": "deepseek-flash",
                "timeout_seconds": 30.0, "temperature": 0.0, "max_output_tokens": 800,
            },
        ],
        "disclaimer": "科研模拟系统，仅用于合成或合法公开研究数据上的算法实验，不构成医疗建议，不用于真实患者诊断、治疗、处方或临床处置。证据校验仅验证输入引用和事实一致性，不证明医学有效性。",
    }

    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        service = client.app.state.research
        snapshot = {
            "run_id": run_id,
            "case_id": case.case_id,
            "case_version": 1,
            "trigger_event_id": "E003",
            "mode": "llm",
            "mock_scenario": "standard",
            "routing_mode": "event",
            "status": "running",
            "stage": "REPORTING",
            "created_at": "2026-11-25T15:36:00+00:00",
            "updated_at": "2026-11-25T15:36:31+00:00",
            "last_seq": 0,
            "routing": deepcopy(archived_report["routing"]),
            "agents": [
                {"agent_id": "oncology", "status": "completed", "opinion": oncology_after, "previous_opinion": oncology_initial, "error": None},
                {"agent_id": "radiology", "status": "skipped", "opinion": None, "previous_opinion": None, "error": None},
                {"agent_id": "surgery", "status": "skipped", "opinion": None, "previous_opinion": None, "error": None},
                {"agent_id": "pathology", "status": "completed", "opinion": pathology_after, "previous_opinion": pathology_initial, "error": None},
            ],
            "conflicts": legacy_conflicts,
            "safety": deepcopy(archived_report["safety"]),
            "report_ready": False,
            "cancel_requested": False,
            "completed_nodes": ["case_validation", "routing"],
            "running_nodes": ["report"],
            "pending_nodes": [],
            "metrics": deepcopy(archived_report["metrics"]),
            "error": None,
            "model_configuration": deepcopy(archived_report["model_configuration"]),
        }
        service.store.create_run(
            snapshot,
            {"case_id": case.case_id, "case_version": 1, "trigger_event_id": "E003", "mode": "llm", "mock_scenario": "standard", "routing_mode": "event"},
            archived_report["case_snapshot"],
        )
        service.store.complete(run_id, archived_report, service._update)

        rep_res = client.get(f"/api/v2/runs/{run_id}/report")
        assert rep_res.status_code == 200
        assert rep_res.json()["data"]["final_decision"] == "DEFER_DECISION"

        metrics_res = client.get(f"/api/v2/runs/{run_id}/consensus-metrics")
        assert metrics_res.status_code == 200
        metrics = metrics_res.json()["data"]
        assert metrics["fact_selection_scope"] == "current_effective"
        assert metrics["safety_veto_applied"] is True
        assert metrics["consensus_score"] == 0.0
        assert metrics["comparable_claim_pairs"] == 4
        assert metrics["matched_claim_pairs"] == 4
        assert metrics["claim_agreement_rate"] == 1.0
        assert metrics["evidence_jaccard_mean"] == 0.8
        assert metrics["historical_trajectory_comparable_claim_pairs"] == 10
        assert metrics["historical_trajectory_matched_claim_pairs"] == 6
        assert metrics["historical_trajectory_claim_agreement_rate"] == 0.6
        assert metrics["historical_trajectory_evidence_jaccard_mean"] == round(6 / 7, 4)

        audit_res = client.get(f"/api/v2/runs/{run_id}/temporal-audit")
        assert audit_res.status_code == 200
        assert audit_res.json()["data"]["passed"] is True

    # Legacy early V0.3 payloads omitting newer optional fields remain readable by consensus & temporal audit.
    legacy_trimmed = deepcopy(archived_report)
    del legacy_trimmed["model_configuration"]
    legacy_trimmed["case_snapshot"].pop("unplaced_records", None)
    legacy_trimmed["case_snapshot"].pop("data_notes", None)
    for ev in legacy_trimmed["case_snapshot"]["timeline"]:
        ev.pop("source_fields", None)
        ev.pop("original_timestamp", None)
        ev.pop("introduced_in_version", None)
    trimmed_metrics = compute_run_consensus_metrics(legacy_trimmed)
    assert trimmed_metrics["claim_agreement_rate"] == 1.0
    assert trimmed_metrics["historical_trajectory_claim_agreement_rate"] == 0.6
    assert audit_temporal_boundary(case, legacy_trimmed)["passed"] is True
