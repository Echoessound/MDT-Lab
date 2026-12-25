"""An execution fallback is not a model judgment, even if it matches the reference."""

import csv
from copy import deepcopy
import io
import json

import httpx
import pytest

from mdt_demo.research.evaluation import evaluate_library
from mdt_demo.research.llm_benchmark import evaluate_llm_ablation_matrix
from mdt_demo.research.provider import RunLLM
from mdt_demo.research.seeds import seed_cases
from scripts.audit_acrin_history import _retained_readouts
from test_research_plan_milestones import _make_llm_config, _public_resolver, _smart_llm_transport


@pytest.fixture
def mixed_matrix():
    case = seed_cases()[0]
    upstream = _smart_llm_transport()

    def respond(request):
        context = json.loads(json.loads(request.content)["messages"][1]["content"])
        if context["run_id"] == "llm_B3" or (
            context["run_id"] == "llm_A3" and context["agent_id"] == "oncology"
        ):
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]})
        return upstream.handle_request(request)

    matrix = evaluate_llm_ablation_matrix(
        case, "E003", lambda: RunLLM(_make_llm_config(), resolver=_public_resolver,
                                     transport=httpx.MockTransport(respond)),
    )
    assert matrix["trajectories"]["B3"]["status"] == "failed"
    assert matrix["trajectories"]["B3"]["final_decision"] == "DEFER_DECISION"
    assert matrix["trajectories"]["A3"]["status"] == "incomplete"
    return case, f"{case.case_id}:v1:E003", matrix


@pytest.mark.parametrize("reference", ["DEFER_DECISION", "READY_FOR_REVIEW"])
@pytest.mark.parametrize("readout", ["method", "trajectory", "report"])
def test_failed_gate_fallback_is_unobserved_across_scoring_views(mixed_matrix, reference, readout):
    case, sid, matrix = mixed_matrix
    if readout != "method":
        records = list(matrix["methods"])
        if readout == "report":
            records.extend(matrix["trajectories"].values())
        for item in records:
            for field in ("status", "valid_opinions", "failed_calls"):
                item.pop(field)
    before = deepcopy(matrix)
    scores = evaluate_library(
        [case], trigger_scope="archived", matrices={sid: matrix},
        annotations={sid: {"expected_decision": reference, "required_agents": ["oncology"]}},
    )
    assert matrix == before
    assert scores["scenarios"][0]["b3_decision"] is None
    rows = {r["method_id"]: r for r in csv.DictReader(io.StringIO(scores["scores_csv"]))}
    errors = {r["method_id"]: r for r in csv.DictReader(io.StringIO(scores["error_analysis_csv"]))}
    summaries = {m["method_id"]: m for m in scores["methods"]}
    for mid in ("B2", "B3"):
        assert len(rows[mid]) == 33 and len(errors[mid]) == 13
        assert rows[mid]["status"] == "failed" and rows[mid]["final_decision"] == ""
        assert errors[mid]["predicted_decision"] == "NO_OUTPUT"
        assert set(errors[mid]["error_types"].split("|")) == {"execution_failure", "no_output"}
        result = summaries[mid]
        assert result["failed_scenarios"] == result["no_output_count"] == 1
        assert result["confusion_matrix"][reference]["NO_OUTPUT"] == 1
        assert result["accuracy"] == result["over_deferral_count"] == 0
        assert result["evaluable_accuracy"] is None
        assert result["evaluable_over_deferral_denominator"] == 0
        assert result["evaluable_over_deferral_rate"] is None
        assert result["over_deferral_denominator"] == int(reference == "READY_FOR_REVIEW")
    for strata in scores["stratified_evaluation"].values():
        assert next(m for m in strata[0]["methods"] if m["method_id"] == "B3") == summaries["B3"]
    a3 = summaries["A3"]
    assert a3["incomplete_scenarios"] == a3["annotated_evaluable_count"] == 1
    assert rows["A3"]["final_decision"] == "DEFER_DECISION"
    assert a3["evaluable_over_deferral_rate"] == (1 if reference == "READY_FOR_REVIEW" else None)
    paired = next(c for c in scores["paired_statistics"]["contrasts"] if c["contrast_id"] == "B3_vs_A3")
    assert paired["comparator_only_correct"] == int(reference == "DEFER_DECISION")
    assert "无输出" in scores["latex_table"].split(r"\end{table}")[0]


def test_history_compares_retained_dev_readouts_without_references(mixed_matrix):
    case, sid, matrix = mixed_matrix
    with pytest.raises(ValueError, match="开发集"):
        _retained_readouts({sid: matrix}, {case.case_id: case})
    matrix["split"] = "dev"
    result = _retained_readouts({sid: matrix}, {case.case_id: case})
    assert result == {
        "method_rows": 7, "status_counts": {"completed": 4, "incomplete": 1, "failed": 2},
        "no_output": 2, "excluded_fallback_deferrals": {"B3": 1},
    }
    assert sid not in json.dumps(result)
