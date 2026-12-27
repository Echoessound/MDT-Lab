"""Follow transport recovery into actual opinions, gates and paired readouts."""

import json

import httpx
from pydantic import ValidationError
import pytest

from mdt_demo.research.llm_benchmark import evaluate_llm_ablation_matrix, run_g01_smoke_suite
from mdt_demo.research.provider import RunLLM
from mdt_demo.research.schemas import ModelInfo, Report
from mdt_demo.research.seeds import seed_cases
from test_research_plan_milestones import _make_llm_config, _public_resolver, _smart_llm_transport


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    monkeypatch.setattr("mdt_demo.research.provider.time.sleep", lambda _: None)


def _transient_failures(count, phase="initial"):
    upstream = _smart_llm_transport()
    failures = []

    def respond(request):
        messages = json.loads(request.content)["messages"]
        if len(messages) > 1 and len(failures) < count:
            context = json.loads(messages[1]["content"])
            if context["phase"] == phase:
                failures.append(context["agent_id"])
                return httpx.Response(503)
        return upstream.handle_request(request)

    return httpx.MockTransport(respond), failures


@pytest.mark.parametrize("retries", [1, 2, 3, 4])
@pytest.mark.parametrize("phase", ["initial", "discussion"])
def test_g01_recovers_the_same_valid_opinion_after_each_allowed_retry(retries, phase):
    transport, failures = _transient_failures(retries, phase)
    result = run_g01_smoke_suite(_make_llm_config(), transport=transport, resolver=_public_resolver,
                                 transport_retries=retries)
    assert len(failures) == retries and len(set(failures)) == 1
    affected = result["scenarios"][0 if phase == "initial" else 2]
    assert affected["validation_telemetry"]["retry_recovered"] == 1
    assert affected["metrics"]["retry_count"] == retries
    assert affected["metrics"]["prompt_tokens"] is None
    assert affected["metrics"]["prompt_usage_requests"] == affected["metrics"]["agent_calls"]
    assert affected["valid_opinions"] == len(affected["selected_agents"])
    assert result["compatibility"]["all_scenarios_completed"]
    assert [s["final_decision"] for s in result["scenarios"]] == [
        "READY_FOR_REVIEW", "NEED_MORE_INFORMATION", "DEFER_DECISION",
    ]
    assert result["compatibility"]["all_temporal_audits_passed"]


def test_paired_trajectories_keep_fifth_attempt_and_known_usage_once():
    def make_llm():
        transport, _ = _transient_failures(4)
        return RunLLM(_make_llm_config(), resolver=_public_resolver, transport=transport, transport_retries=4)

    case = next(case for case in seed_cases() if case.case_id == "LUNG-SYN-001")
    matrix = evaluate_llm_ablation_matrix(case, "E003", make_llm)
    assert matrix["suite_metrics"]["retry_count"] == 6 * 4
    assert len(matrix["methods"]) == 7
    for key, trace in matrix["trajectories"].items():
        assert trace["status"] == "completed" and trace["failed_calls"] == 0
        assert trace["llm_calls"] == trace["agent_calls"] + 4
        assert trace["prompt_tokens"] is None
        assert trace["known_prompt_tokens"] == 120 * trace["agent_calls"]
        assert trace["temporal_audit_passed"]
        if key != "B0":
            Report.model_validate(trace["report"])
        opinion = trace["report"]["initial_opinions"][0]
        assert opinion["model_info"]["attempts"] == 5
        assert opinion["model_info"]["completion_tokens"] is None
        attempts = trace["model_calls"][0]["http_attempts"]
        assert [a["attempt"] for a in attempts] == [1, 2, 3, 4, 5]
        assert [a["error_kind"] for a in attempts] == ["http_server_error"] * 4 + [None]


def test_exhausted_retry_budget_remains_a_failure():
    transport, failures = _transient_failures(5)
    result = run_g01_smoke_suite(_make_llm_config(), transport=transport, resolver=_public_resolver,
                                 transport_retries=4)
    assert len(failures) == 5
    affected = result["scenarios"][0]
    assert affected["validation_telemetry"]["final_failed_calls"] == 1
    assert affected["metrics"]["retry_count"] == 4
    assert affected["status"] == "incomplete" and affected["valid_opinions"] == 1
    assert affected["final_decision"] == "DEFER_DECISION"


@pytest.mark.parametrize("attempts", [-1, 0, 6, "3", 3.0, True])
def test_opinion_attempt_count_is_strict_and_bounded(attempts):
    with pytest.raises(ValidationError):
        ModelInfo(model="fixture", provider="fixture", prompt_version="v1", attempts=attempts)
