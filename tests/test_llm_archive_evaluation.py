import csv
import io
import json

import httpx
import pytest

from mdt_demo.research import evaluation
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
