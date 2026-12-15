from collections import Counter
import csv
import io
import json

import httpx
import pytest

from mdt_demo.research import evaluation, experiments
from mdt_demo.research.llm_benchmark import evaluate_llm_ablation_matrix
from mdt_demo.research.provider import RunLLM
from mdt_demo.research.seeds import seed_cases
from test_research_plan_milestones import _make_llm_config, _public_resolver, _smart_llm_transport


@pytest.fixture
def injected():
    case = seed_cases()[0]
    upstream = _smart_llm_transport()

    def respond(request):
        envelope = upstream.handle_request(request).json()
        opinion = json.loads(envelope["choices"][0]["message"]["content"])
        # Observable model output distinct from the deterministic rule's assessment.
        opinion["missing_information"] = ["source_pathology_report"]
        envelope["choices"][0]["message"]["content"] = json.dumps(opinion)
        return httpx.Response(200, json=envelope)

    matrix = evaluate_llm_ablation_matrix(
        case, "E003", lambda: RunLLM(_make_llm_config(), transport=httpx.MockTransport(respond),
                                     resolver=_public_resolver),
    )
    sid = f"{case.case_id}:v{case.version}:E003"
    return case, sid, matrix


def test_seven_readouts_score_independent_reference_offline(injected, monkeypatch):
    case, sid, matrix = injected
    ref = {"required_agents": ["oncology"], "expected_decision": "NEED_MORE_INFORMATION",
           "missing_fields": ["source_pathology_report"]}
    # Reject any model or deterministic rerun during scoring.
    monkeypatch.setattr(RunLLM, "_request", lambda *a, **k: pytest.fail("model request in scorer"))
    monkeypatch.setattr(evaluation, "evaluate_ablation_matrix", lambda *a, **k: pytest.fail("mock rerun"))
    result = evaluation.evaluate_library([case], annotations={sid: ref}, matrices={sid: matrix},
                                         trigger_scope="archived")
    assert result["execution_mode"] == "llm"
    assert result["execution_source"] == "injected_transport"
    assert "注入响应" in result["latex_table"]
    assert result["annotated_scenario_count"] == result["scenario_count"] == 1
    assert len(result["methods"]) == 7
    b3 = next(m for m in result["methods"] if m["method_id"] == "B3")
    assert b3["model_missing_field_f1"] == 1
    assert b3["rule_missing_field_f1"] == b3["missing_field_f1"] == 0
    assert b3["first_attempt_valid_rate"] == 1
    assert b3["temporal_audit_coverage_rate"] == 1
    assert b3["temporal_audit_leak_rate"] == 0
    missing_comparison = next(c for c in result["paired_statistics"]["contrasts"]
                              if c["contrast_id"] == "B3_vs_A2")
    assert missing_comparison["status"] == missing_comparison["mcnemar_status"] == "not_applicable"
    assert missing_comparison["point_estimate"] is missing_comparison["mcnemar_exact_p"] is None
    rows = list(csv.DictReader(io.StringIO(result["scores_csv"])))
    assert [r["method_id"] for r in rows] == ["B0", "B1", "B2", "B3", "A1", "A3", "A4"]
    assert rows[0]["required_agent_hits"] == ""
    assert json.loads(rows[0]["model_missing_fields"]) == ["source_pathology_report"]
    assert all("missed_specialist" not in e["error_types"] for e in result["error_analysis"] if e["method_id"] == "B0")


def test_subset_failures_and_legacy_unavailable_fields_are_distinct(injected):
    case, sid, matrix = injected
    matrix.pop("execution_source")
    failed = {**matrix["methods"][0], "status": "failed", "failed_calls": 1,
              "valid_opinions": 0, "pre_gate_decision": None, "final_decision": None}
    del failed["model_missing_fields"]
    matrix["methods"] = [failed]
    result = evaluation.evaluate_library(
        [case], trigger_scope="archived", matrices={sid: matrix},
        annotations={sid: {"required_agents": ["oncology"], "expected_decision": "NEED_MORE_INFORMATION"}},
    )
    assert result["execution_source"] == "unknown"
    assert "来源未记录" in result["latex_table"]
    only, = result["methods"]
    assert only["status_counts"] == {"failed": 1}
    assert only["decisions"]["NO_OUTPUT"] == only["annotated_count"] == 1
    assert only["model_missing_field_scored_scenarios"] == 0
    assert only["model_missing_field_f1"] is only["call_saving_vs_fixed_pct"] is None
    assert result["memory_impact_scenarios"] is None
    assert all(c["status"] == "not_applicable" for c in result["paired_statistics"]["contrasts"])
    error, = result["error_analysis"]
    assert set(error["error_types"]) == {"no_output", "execution_failure"}


def test_archive_rejects_duplicate_methods_or_incorrect_cutoffs(injected):
    case, sid, matrix = injected
    with pytest.raises(ValueError, match="重复"):
        evaluation.evaluate_library([case], trigger_scope="archived",
                                    matrices={sid: {**matrix, "methods": matrix["methods"] * 2}})
    with pytest.raises(ValueError, match="不符"):
        evaluation.evaluate_library([case], trigger_scope="archived",
                                    matrices={sid: {**matrix, "trigger_event_id": "E001"}})
    with pytest.raises(ValueError, match="无法匹配"):
        evaluation.evaluate_library([case], trigger_scope="archived", matrices={"missing:v1:e": matrix})


def test_archive_scores_retries_partial_usage_and_conflict_reference(monkeypatch):
    case = seed_cases()[0]
    sid = f"{case.case_id}:v{case.version}:E003"
    upstream = _smart_llm_transport()
    attempts = Counter()

    def respond(request):
        payload = json.loads(request.content)
        user_message = next(message for message in payload["messages"] if message["role"] == "user")
        inputs = json.loads(user_message["content"])
        response = upstream.handle_request(request)
        if inputs["run_id"] != "llm_B3":
            return response
        agent = inputs["agent_id"]
        attempts[agent] += 1
        if attempts[agent] > 1:
            return response

        envelope = response.json()
        message = envelope["choices"][0]["message"]
        if agent == "oncology":
            message["content"] = "{}"
            del envelope["usage"]["prompt_tokens"]
        elif agent == "pathology":
            opinion = json.loads(message["content"])
            opinion["evidence_ids"].append("unknown_fixture_evidence")
            message["content"] = json.dumps(opinion)
            del envelope["usage"]["completion_tokens"]
        return httpx.Response(200, json=envelope)

    matrix = evaluate_llm_ablation_matrix(
        case, "E003", lambda: RunLLM(_make_llm_config(), transport=httpx.MockTransport(respond),
                                    resolver=_public_resolver),
    )
    archived_b3 = next(row for row in matrix["methods"] if row["method_id"] == "B3")
    assert archived_b3["temporal_audit_passed"] is True
    archived_b3["temporal_audit_passed"] = False
    ref = {
        "required_agents": ["oncology", "pathology"],
        "expected_decision": "READY_FOR_REVIEW",
        "evidence_ids": ["E003:histology", "E003:pathology_confirmed"],
        "expected_conflicts": ["组织学病理分型"],
    }
    monkeypatch.setattr(RunLLM, "_request", lambda *a, **k: pytest.fail("model request in scorer"))
    result = evaluation.evaluate_library([case], annotations={sid: ref}, matrices={sid: matrix},
                                         trigger_scope="archived")
    b3 = next(method for method in result["methods"] if method["method_id"] == "B3")
    expected = {
        "first_attempt_calls": 2,
        "first_attempt_valid_rate": 0,
        "first_attempt_schema_failure_rate": 0.5,
        "first_attempt_evidence_failure_rate": 0.5,
        "first_attempt_citation_valid_rate": 0.5,
        "first_attempt_claim_valid_rate": 1,
        "retry_recovery_rate": 1,
        "total_llm_calls": 4,
        "avg_llm_calls": 4,
        "total_retries": 2,
        "avg_retries": 2,
        "known_prompt_tokens": 360,
        "known_completion_tokens": 135,
        "prompt_usage_requests": 3,
        "completion_usage_requests": 3,
        "unknown_prompt_usage_rate": 0.25,
        "unknown_completion_usage_rate": 0.25,
        "avg_wall_clock_ms": archived_b3["wall_clock_ms"],
        "median_wall_clock_ms": archived_b3["wall_clock_ms"],
        "temporal_audit_audited_scenarios": 1,
        "temporal_audit_coverage_rate": 1,
        "temporal_audit_leak_scenarios": 1,
        "temporal_audit_leak_rate": 1,
        "key_evidence_recall": 0.5,
        "key_evidence_recall_scenarios": 1,
        "conflict_fact_scored_scenarios": 1,
        "conflict_fact_exact_match_rate": 0,
    }
    assert {key: b3[key] for key in expected} == expected
    error, = [row for row in result["error_analysis"] if row["method_id"] == "B3"]
    assert error["error_types"] == ["conflict_mismatch"]
    assert "冲突" in error["root_cause_hint"]


def test_archive_legacy_b0_reuses_undiscussed_source_conflicts():
    case = seed_cases()[2]
    sid = f"{case.case_id}:v{case.version}:E004"
    matrix = evaluate_llm_ablation_matrix(
        case, "E004", lambda: RunLLM(_make_llm_config(), transport=_smart_llm_transport(),
                                    resolver=_public_resolver),
    )
    archived_b0 = next(row for row in matrix["methods"] if row["method_id"] == "B0")
    trajectory = matrix["trajectories"][archived_b0["trajectory_id"]]
    for readout in (archived_b0, trajectory):
        for key in ("initial_conflicts", "initial_conflict_fact_keys", "initial_conflict_evidence_pairs"):
            readout.pop(key, None)
    trajectory["report"].pop("conflicts", None)
    ref = {
        "required_agents": [],
        "expected_decision": "DEFER_DECISION",
        "expected_conflicts": ["E003:progression_confirmed|E002:progression_confirmed"],
    }

    result = evaluation.evaluate_library([case], annotations={sid: ref}, matrices={sid: matrix},
                                         trigger_scope="archived")

    b0 = next(method for method in result["methods"] if method["method_id"] == "B0")
    assert b0["total_initial_conflicts"] == b0["total_unresolved_conflicts"] == 1
    assert b0["resolved_conflicts_count"] == b0["conflict_resolution_rate"] == 0
    for prefix in ("conflict_fact", "initial_conflict_fact", "conflict_pair", "initial_conflict_pair"):
        assert b0[f"{prefix}_scored_scenarios"] == 1
        assert b0[f"{prefix}_precision"] == b0[f"{prefix}_recall"] == b0[f"{prefix}_f1"] == 1


def test_paper_export_persists_stratified_statistics(injected, tmp_path):
    case, sid, matrix = injected
    result = evaluation.evaluate_library([case], matrices={sid: matrix}, trigger_scope="archived")

    experiments.export_paper_artifacts(tmp_path, result)

    assert {path.name for path in tmp_path.iterdir()} == {
        "scores.csv", "error_analysis.csv", "ablation_table.tex", "statistics_summary.json",
    }
    summary = json.loads((tmp_path / "statistics_summary.json").read_text(encoding="utf-8"))
    for key in ("stratified_evaluation", "stratified_latex_tables", "conflict_scoring_rules"):
        assert summary[key] == result[key]
    latex = (tmp_path / "ablation_table.tex").read_text(encoding="utf-8")
    assert latex == result["latex_table"] + "\n"
    assert all(table in latex for table in result["stratified_latex_tables"].values())
