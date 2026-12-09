"""Provider verification uses a local HTTP transport stub; no paid API requests."""

import json

import httpx
import pytest
from pydantic import ValidationError

from mdt_demo.research.provider import LLMConfigInput, ProviderError, SettingsService


def config(**updates):
    return {"provider": "openai-compatible", "base_url": "https://api.example.test/v1",
            "model": "fixture-model", "api_key": "fixture-secret-never-return",
            "timeout_seconds": 1, "temperature": 0, "max_output_tokens": 300, **updates}


def context():
    return {"run_id": "run_fixture", "case_id": "SYN-TEST", "case_version": 1,
            "agent_id": "oncology", "phase": "initial", "current_question": "资料是否完整？",
            "evidence_registry": [{"evidence_id": "E001:imaging_complete", "event_id": "E001",
                                   "fact_key": "imaging_complete", "value": True}],
            "current_facts": {"imaging_complete": True}, "events": [], "trigger_event": {},
            "required_fields": ["imaging_complete"], "missing_information": [],
            "prior_opinion": None, "peer_opinions": [], "conflicts": []}


def output(**updates):
    return {"agent_id": "oncology", "decision": "READY_FOR_REVIEW", "summary": "合成影像记录已齐备。",
            "evidence_ids": ["E001:imaging_complete"],
            "claims": [{"fact_key": "imaging_complete", "value": True, "evidence_id": "E001:imaging_complete"}],
            "missing_information": [], "confidence": "medium", **updates}


def response(data=None, *, usage=True):
    body = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(data or output())}}]}
    if usage:
        body["usage"] = {"prompt_tokens": 21, "completion_tokens": 13}
    return httpx.Response(200, json=body)


def settings(handler, resolver=lambda _: ["93.184.216.34"]):
    service = SettingsService(transport=httpx.MockTransport(handler), resolver=resolver)
    service.configure(config())
    return service


def test_configuration_never_returns_secret_and_run_keeps_frozen_config():
    captured = []

    def handler(request):
        captured.append((request.headers["authorization"], json.loads(request.content)["model"]))
        return response()

    service = settings(handler)
    frozen = service.make_generator()
    public = service.configure(config(model="updated-model", api_key="replacement-secret"))
    assert public["has_api_key"] and public["configured"]
    assert "api_key" not in {key for key in public if key != "has_api_key"}
    assert "replacement-secret" not in json.dumps(public)
    service.clear()
    assert not service.status()["has_api_key"]
    frozen(context())
    assert captured == [("Bearer fixture-secret-never-return", "fixture-model")]
    with pytest.raises(ProviderError, match="LLM_NOT_CONFIGURED"):
        service.make_generator()


def test_changing_endpoint_cannot_reuse_existing_secret():
    service = settings(lambda _: response())
    same = service.configure(config(api_key="", model="second-model"))
    assert same["model"] == "second-model"
    with pytest.raises(ProviderError, match="LLM_KEY_REQUIRED"):
        service.configure(config(base_url="https://other.example.test/v1", api_key=""))


@pytest.mark.parametrize("url", ["http://example.com/v1", "https://127.0.0.1/v1", "https://localhost/v1",
                                  "https://169.254.169.254/", "https://192.168.1.2/", "https://example.com/?key=secret",
                                  "https://user:pass@example.com/v1", "https://service.internal/v1"])
def test_configuration_rejects_unsafe_service_urls(url):
    with pytest.raises(ValidationError):
        LLMConfigInput.model_validate(config(base_url=url))


def test_private_dns_resolution_stops_before_sending_credentials():
    called = []
    service = settings(lambda request: called.append(request) or response(), resolver=lambda _: ["127.0.0.1"])
    with pytest.raises(ProviderError, match="LLM_PRIVATE_DESTINATION"):
        service.make_generator()(context())
    assert called == []


def test_valid_response_uses_strict_schema_and_reports_actual_usage():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response()

    generator = settings(handler).make_generator()
    result = generator(context())
    assert result["model_info"]["prompt_tokens"] == 21
    assert result["model_info"]["attempts"] == 1
    assert generator.metrics == {"llm_calls": 1, "retry_count": 0, "prompt_tokens": 21, "completion_tokens": 13}
    assert requests[0]["response_format"]["json_schema"]["strict"] is True
    assert requests[0]["response_format"]["json_schema"]["schema"]["additionalProperties"] is False


@pytest.mark.parametrize("bad", [
    output(agent_id="surgery"),
    output(evidence_ids=["FUTURE:imaging_complete"], claims=[{"fact_key": "imaging_complete", "value": True, "evidence_id": "FUTURE:imaging_complete"}]),
    output(claims=[{"fact_key": "imaging_complete", "value": False, "evidence_id": "E001:imaging_complete"}]),
    output(claims=[{"fact_key": "imaging_complete", "value": 1, "evidence_id": "E001:imaging_complete"}]),
])
def test_invalid_role_or_evidence_gets_only_one_correction_retry(bad):
    calls = []

    def handler(request):
        calls.append(request)
        return response(bad if len(calls) == 1 else output())

    generator = settings(handler).make_generator()
    result = generator(context())
    assert len(calls) == 2 and result["model_info"]["attempts"] == 2
    assert generator.metrics["retry_count"] == 1
    assert generator.metrics["prompt_tokens"] == 42
    assert "previous response failed" in json.loads(calls[1].content)["messages"][-1]["content"]


def test_repeated_invalid_output_is_failure_not_mock_fallback():
    generator = settings(lambda _: response(output(agent_id="surgery"))).make_generator()
    with pytest.raises(ProviderError, match="LLM_INVALID_OUTPUT") as error:
        generator(context())
    assert error.value.attempts == 2 and generator.metrics["llm_calls"] == 2


@pytest.mark.parametrize("status,expected_calls,code", [
    (401, 1, "LLM_AUTHENTICATION_ERROR"), (403, 1, "LLM_AUTHENTICATION_ERROR"),
    (400, 1, "LLM_REQUEST_REJECTED"), (302, 1, "LLM_REQUEST_REJECTED"),
    (429, 2, "LLM_RATE_LIMIT"), (503, 2, "LLM_PROVIDER_ERROR"),
])
def test_upstream_errors_are_bounded_and_redacted(status, expected_calls, code):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, text="private-upstream-debug-and-fixture-secret", headers={"Location": "https://elsewhere.example/"})

    generator = settings(handler).make_generator()
    with pytest.raises(ProviderError) as result:
        generator(context())
    assert result.value.code == code and len(calls) == expected_calls
    assert "private-upstream" not in result.value.message
    assert generator.metrics["prompt_tokens"] is None


def test_timeout_has_one_retry_and_no_raw_exception():
    def handler(request):
        raise httpx.ReadTimeout("secret-key-in-private-debug", request=request)

    generator = settings(handler).make_generator()
    with pytest.raises(ProviderError) as result:
        generator(context())
    assert result.value.code == "LLM_TIMEOUT"
    assert generator.metrics["llm_calls"] == 2 and generator.metrics["retry_count"] == 1
    assert "secret" not in result.value.message


def test_absent_token_usage_is_unknown_not_zero():
    generator = settings(lambda _: response(usage=False)).make_generator()
    result = generator(context())
    assert result["model_info"]["prompt_tokens"] is None
    assert generator.metrics["completion_tokens"] is None


def test_connection_test_contains_no_case_data():
    captured = []

    def handler(request):
        captured.append(json.loads(request.content))
        return response({"ok": True})

    result = settings(handler).test()
    assert result["ok"] is True
    assert "evidence_registry" not in json.dumps(captured)
    assert "case_id" not in json.dumps(captured)


def test_partial_usage_preserves_unknown_totals_while_keeping_known_subtotals():
    calls = []

    def recover_after_503(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, text="private-503-body-fixture-secret")
        return response()

    generator = settings(recover_after_503).make_generator()
    result = generator(context())
    assert result["model_info"]["attempts"] == 2
    assert result["model_info"]["prompt_tokens"] is None
    assert result["model_info"]["completion_tokens"] is None
    assert generator.metrics == {"llm_calls": 2, "retry_count": 1, "prompt_tokens": None, "completion_tokens": None}
    assert generator.usage_summary() == {
        "known_prompt_tokens": 21,
        "known_completion_tokens": 13,
        "prompt_usage_requests": 1,
        "completion_usage_requests": 1,
    }

    timeout_calls = []

    def timeout_after_invalid(request):
        timeout_calls.append(request)
        if len(timeout_calls) == 1:
            return httpx.Response(200, json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(output(agent_id="surgery"))}}],
                "usage": {"prompt_tokens": 19, "completion_tokens": 7},
            })
        raise httpx.ReadTimeout("timeout-debug-fixture-secret", request=request)

    failing = settings(timeout_after_invalid).make_generator()
    with pytest.raises(ProviderError, match="LLM_TIMEOUT"):
        failing(context())
    assert failing.metrics == {"llm_calls": 2, "retry_count": 1, "prompt_tokens": None, "completion_tokens": None}
    assert failing.usage_summary() == {
        "known_prompt_tokens": 19,
        "known_completion_tokens": 7,
        "prompt_usage_requests": 1,
        "completion_usage_requests": 1,
    }


def test_one_sided_and_invalid_usage_fields_are_counted_independently_and_sanitized():
    payloads = [
        {"prompt_tokens": 30, "completion_tokens": True, "debug_secret": "raw-token-leak"},
        {"prompt_tokens": -1, "completion_tokens": 15, "extra": "leak-extra-field"},
        {"prompt_tokens": "40", "completion_tokens": 12.5},
    ]

    def handler(_request):
        usage = payloads.pop(0)
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(output())}}],
            "usage": usage,
        })

    generator = settings(handler).make_generator()
    r1 = generator(context())
    r2 = generator(context())
    r3 = generator(context())
    assert r1["model_info"]["prompt_tokens"] == 30 and r1["model_info"]["completion_tokens"] is None
    assert r2["model_info"]["prompt_tokens"] is None and r2["model_info"]["completion_tokens"] == 15
    assert r3["model_info"]["prompt_tokens"] is None and r3["model_info"]["completion_tokens"] is None
    assert generator.metrics == {"llm_calls": 3, "retry_count": 0, "prompt_tokens": None, "completion_tokens": None}
    assert generator.usage_summary() == {
        "known_prompt_tokens": 30,
        "known_completion_tokens": 15,
        "prompt_usage_requests": 1,
        "completion_usage_requests": 1,
    }
    dumped = json.dumps({"results": [r1, r2, r3], "summary": generator.usage_summary()})
    assert "raw-token-leak" not in dumped and "leak-extra-field" not in dumped


def test_malformed_http_200_choices_trigger_bounded_retry_and_preserve_usage():
    recovered_calls = []

    def recover_after_null_message(_request):
        recovered_calls.append(1)
        if len(recovered_calls) == 1:
            return httpx.Response(200, json={
                "choices": [{"message": None}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3},
            })
        return response()

    generator = settings(recover_after_null_message).make_generator()
    result = generator(context())
    assert result["model_info"]["attempts"] == 2
    assert result["model_info"]["prompt_tokens"] == 32
    assert result["model_info"]["completion_tokens"] == 16
    assert generator.usage_summary() == {
        "known_prompt_tokens": 32,
        "known_completion_tokens": 16,
        "prompt_usage_requests": 2,
        "completion_usage_requests": 2,
    }

    bad_payloads = [
        {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        {"choices": [{"message": {"content": None}}], "usage": {"prompt_tokens": 14}},
    ]
    failing = settings(lambda _req: httpx.Response(200, json=bad_payloads.pop(0))).make_generator()
    with pytest.raises(ProviderError, match="LLM_INVALID_OUTPUT"):
        failing(context())
    assert failing.validation_telemetry["first_attempt_schema_failures"] == 1
    assert failing.metrics == {"llm_calls": 2, "retry_count": 1, "prompt_tokens": 24, "completion_tokens": None}
    assert failing.usage_summary() == {
        "known_prompt_tokens": 24,
        "known_completion_tokens": 2,
        "prompt_usage_requests": 2,
        "completion_usage_requests": 1,
    }


def test_transport_error_classification_and_retry_log_scrubs_secrets():
    import socket
    from mdt_demo.research.provider import RunLLM, classify_transport_error
    from mdt_demo.research.provider_config import public_dns_routing, resolve_public_doh_addresses

    assert classify_transport_error(httpx.ConnectError("secret")) == "connect_error"
    assert classify_transport_error(httpx.RemoteProtocolError("secret")) == "remote_protocol_error"
    assert classify_transport_error(httpx.ReadTimeout("secret")) == "read_timeout"

    def flaky_handler(request):
        if len(attempts) == 0:
            attempts.append(1)
            raise httpx.ConnectError("connect-reset-secret", request=request)
        attempts.append(2)
        return response()

    attempts = []
    cfg = LLMConfigInput.model_validate(config())
    llm = RunLLM(cfg, transport=httpx.MockTransport(flaky_handler), resolver=lambda _: ["93.184.216.34"])
    llm.attempt_log = []
    res = llm(context())
    assert res["model_info"]["attempts"] == 2
    assert [row["error_kind"] for row in llm.attempt_log] == ["connect_error", None]
    assert [row["error_code"] for row in llm.attempt_log] == ["LLM_NETWORK_ERROR", None]
    assert "connect-reset-secret" not in json.dumps(llm.attempt_log)

    def doh_handler(request):
        return httpx.Response(200, json={
            "Status": 0,
            "Question": [{"name": "api.example.test."}],
            "Answer": [
                {"name": "api.example.test.", "type": 5, "data": "edge.example.test."},
                {"name": "edge.example.test.", "type": 1, "data": "93.184.216.34"},
                {"name": "edge.example.test.", "type": 1, "data": "93.184.216.35"},
            ],
        })

    resolved = resolve_public_doh_addresses("api.example.test", transport=httpx.MockTransport(doh_handler))
    assert resolved == ["93.184.216.34", "93.184.216.35"]

    def bad_doh(_request):
        return httpx.Response(200, json={
            "Status": 0,
            "Question": [{"name": "api.example.test."}],
            "Answer": [{"name": "api.example.test.", "type": 1, "data": "10.0.0.1"}],
        })

    with pytest.raises(ProviderError, match="LLM_PRIVATE_DESTINATION"):
        resolve_public_doh_addresses("api.example.test", transport=httpx.MockTransport(bad_doh))

    with public_dns_routing("api.example.test", addresses=resolved):
        all_infos = socket.getaddrinfo("api.example.test", None, type=socket.SOCK_STREAM)
        assert {item[4][0] for item in all_infos} == {"93.184.216.34", "93.184.216.35"}
        r1 = [item[4][0] for item in socket.getaddrinfo("api.example.test", 443, type=socket.SOCK_STREAM)]
        r2 = [item[4][0] for item in socket.getaddrinfo("api.example.test", 443, type=socket.SOCK_STREAM)]
        r3 = [item[4][0] for item in socket.getaddrinfo("api.example.test", 443, type=socket.SOCK_STREAM)]
        assert (r1[0], r2[0], r3[0]) == ("93.184.216.34", "93.184.216.35", "93.184.216.34")
        assert r1 == ["93.184.216.34", "93.184.216.35"]
        assert r2 == ["93.184.216.35", "93.184.216.34"]


@pytest.mark.parametrize(("upstream", "logged", "failure"), [
    ("length", "length", "output_truncated"),
    ("stop", "stop", "invalid_output"),
    ("private-detail", "other", "incomplete_finish_reason"),
    ({"extra": "private-detail"}, "other", "incomplete_finish_reason"),
])
def test_finish_reason_is_sanitized_per_attempt_at_same_token_cap(upstream, logged, failure):
    from mdt_demo.research.provider import RunLLM

    choices = iter([
        {"finish_reason": upstream, "message": {"content": '{"ok":false}'}},
        {"message": {"content": '{"ok":true}'}},
    ])

    def reply(_request):
        return httpx.Response(200, json={"choices": [next(choices)],
                              "usage": {"prompt_tokens": 20, "completion_tokens": 800}})

    cfg = LLMConfigInput.model_validate(config(max_output_tokens=800))
    with RunLLM(cfg, transport=httpx.MockTransport(reply), resolver=lambda _: ["93.184.216.34"]) as llm:
        llm.attempt_log = []
        assert llm.test()["ok"]
        assert [(a["finish_reason"], a["error_kind"], a["completion_tokens"]) for a in llm.attempt_log] == [
            (logged, failure, 800), (None, None, 800),
        ]
        assert "private-detail" not in json.dumps(llm.attempt_log)
        assert llm.metrics == {"llm_calls": 2, "retry_count": 1, "prompt_tokens": 40, "completion_tokens": 1600}


def test_truncation_retry_prompt_error_kinds_and_transport_retry_budget():
    from mdt_demo.research.provider import RunLLM

    # 1. Truncated response (finish_reason == "length") uses truncation-aware retry prompt & recovers
    seen_bodies = []

    def trunc_then_ok(request):
        seen_bodies.append(json.loads(request.content))
        if len(seen_bodies) == 1:
            return httpx.Response(200, json={
                "choices": [{"finish_reason": "length", "message": {"content": '{"agent_id":"oncology"'}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 300},
            })
        return response()

    cfg = LLMConfigInput.model_validate(config())
    llm = RunLLM(cfg, transport=httpx.MockTransport(trunc_then_ok), resolver=lambda _: ["93.184.216.34"])
    llm.attempt_log = []
    res = llm(context())
    assert res["model_info"]["attempts"] == 2
    assert [row["attempt"] for row in llm.attempt_log] == [1, 2]
    assert [row["finish_reason"] for row in llm.attempt_log] == ["length", "stop"]
    assert llm.attempt_log[0]["error_code"] == "LLM_INVALID_OUTPUT"
    assert llm.attempt_log[0]["error_kind"] == "output_truncated"
    assert llm.validation_telemetry["first_attempt_truncation_failures"] == 1
    assert llm.validation_telemetry["first_attempt_schema_failures"] == 1
    assert llm.validation_telemetry["retry_recovered"] == 1
    assert "truncated at the max_tokens limit" in seen_bodies[1]["messages"][-1]["content"]
    llm.close()

    # 2. Granular sanitized error_kind labels across output & HTTP failures
    invalid_json_llm = RunLLM(cfg, transport=httpx.MockTransport(
        lambda _r: httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "{bad"}}]})
    ), resolver=lambda _: ["93.184.216.34"])
    invalid_json_llm.attempt_log = []
    with pytest.raises(ProviderError, match="LLM_INVALID_OUTPUT"):
        invalid_json_llm(context())
    assert [row["error_kind"] for row in invalid_json_llm.attempt_log] == ["invalid_json", "invalid_json"]
    assert [row["finish_reason"] for row in invalid_json_llm.attempt_log] == ["stop", "stop"]

    bad_claim_llm = RunLLM(cfg, transport=httpx.MockTransport(
        lambda _r: response(output(claims=[{"fact_key": "imaging_complete", "value": False, "evidence_id": "E001:imaging_complete"}]))
    ), resolver=lambda _: ["93.184.216.34"])
    bad_claim_llm.attempt_log = []
    with pytest.raises(ProviderError, match="LLM_INVALID_OUTPUT"):
        bad_claim_llm(context())
    assert [row["error_kind"] for row in bad_claim_llm.attempt_log] == ["unsupported_claim", "unsupported_claim"]

    rate_limit_llm = RunLLM(cfg, transport=httpx.MockTransport(
        lambda _r: httpx.Response(429, text="rate-limit-secret")
    ), resolver=lambda _: ["93.184.216.34"])
    rate_limit_llm.attempt_log = []
    with pytest.raises(ProviderError, match="LLM_RATE_LIMIT"):
        rate_limit_llm(context())
    assert [row["error_kind"] for row in rate_limit_llm.attempt_log] == ["http_rate_limit", "http_rate_limit"]
    assert [row["finish_reason"] for row in rate_limit_llm.attempt_log] == [None, None]

    # 3. transport_retries=3 allows 3 transport retries (4 attempts) while keeping schema retries strictly at 1
    flaky_calls = []

    def three_connect_errors(request):
        flaky_calls.append(1)
        if len(flaky_calls) <= 3:
            raise httpx.ConnectError("secret-reset", request=request)
        return response()

    resilient = RunLLM(
        cfg,
        transport=httpx.MockTransport(three_connect_errors),
        resolver=lambda _: ["93.184.216.34"],
        transport_retries=3,
    )
    resilient.attempt_log = []
    first_client = resilient._get_client()
    ok = resilient(context())
    assert ok["model_info"]["attempts"] == 4
    assert [row["attempt"] for row in resilient.attempt_log] == [1, 2, 3, 4]
    assert ok["model_info"]["prompt_tokens"] is None  # 3 failures had unknown usage
    assert resilient.usage_summary()["known_prompt_tokens"] == 21
    assert [row["error_kind"] for row in resilient.attempt_log] == [
        "connect_error", "connect_error", "connect_error", None,
    ]
    # Client was reset on ConnectError and replaced; next call reuses the healthy client
    second_client = resilient._get_client()
    assert second_client is not first_client
    resilient(context())
    assert resilient._get_client() is second_client
    resilient.close()

    # Schema retries must remain capped at 1 even when transport_retries=3
    schema_calls = []

    def always_truncated(_request):
        schema_calls.append(1)
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "length", "message": {"content": "{partial"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 300},
        })

    strict_schema = RunLLM(
        cfg,
        transport=httpx.MockTransport(always_truncated),
        resolver=lambda _: ["93.184.216.34"],
        transport_retries=3,
    )
    with pytest.raises(ProviderError, match="LLM_INVALID_OUTPUT") as exc:
        strict_schema(context())
    assert exc.value.attempts == 2
    assert len(schema_calls) == 2

    with pytest.raises(ValueError, match="transport_retries"):
        RunLLM(cfg, transport_retries=5)


def test_sanitized_finish_reason_and_zero_case_failure_retries():
    from mdt_demo.research.provider import ALLOWED_FINISH_REASONS, RunLLM, sanitized_finish_reason

    for valid_enum in (
        "stop", "length", "content_filter", "tool_calls", "function_call", "insufficient_system_resource",
    ):
        assert sanitized_finish_reason(valid_enum) == valid_enum
        assert valid_enum in ALLOWED_FINISH_REASONS
    assert sanitized_finish_reason(None) is None
    for weird in ("", "STOP", "vendor_secret_token", 123, True, {"secret": 1}):
        assert sanitized_finish_reason(weird) == "other"
        assert sanitized_finish_reason(weird) in ALLOWED_FINISH_REASONS

    cfg = LLMConfigInput.model_validate(config(max_output_tokens=800))

    # Double failure on repeated length, stop, unknown, and missing finish_reason (zero-case RunLLM.test)
    for bad_choice, expected_reason, expected_kind in (
        ({"finish_reason": "length", "message": {"content": '{"ok":false}'}}, "length", "output_truncated"),
        ({"finish_reason": "stop", "message": {"content": '{"ok":false}'}}, "stop", "invalid_output"),
        ({"finish_reason": 999, "message": {"content": '{"ok":false}'}}, "other", "incomplete_finish_reason"),
        ({"finish_reason": None, "message": {"content": '{"ok":false}'}}, None, "invalid_output"),
        ({"message": {"content": '{"ok":false}'}}, None, "invalid_output"),
    ):
        with RunLLM(
            cfg,
            transport=httpx.MockTransport(
                lambda _r, c=bad_choice: httpx.Response(
                    200, json={"choices": [c], "usage": {"prompt_tokens": 15, "completion_tokens": 800}}
                )
            ),
            resolver=lambda _: ["93.184.216.34"],
        ) as llm:
            llm.attempt_log = []
            with pytest.raises(ProviderError, match="LLM_INVALID_OUTPUT") as err:
                llm.test()
            assert err.value.attempts == 2
            assert [(a["finish_reason"], a["error_kind"], a["completion_tokens"]) for a in llm.attempt_log] == [
                (expected_reason, expected_kind, 800),
                (expected_reason, expected_kind, 800),
            ]
            assert llm.metrics == {"llm_calls": 2, "retry_count": 1, "prompt_tokens": 30, "completion_tokens": 1600}

    # Attempt 1 missing finish_reason (HTTP 503) followed by attempt 2 stop success preserves strict None totals + known subtotals
    attempts = []

    def flaky_probe(_request):
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(503, text="secret-503-probe")
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}],
            "usage": {"prompt_tokens": 17, "completion_tokens": 5},
        })

    with RunLLM(cfg, transport=httpx.MockTransport(flaky_probe), resolver=lambda _: ["93.184.216.34"]) as llm:
        llm.attempt_log = []
        assert llm.test()["ok"] is True
        assert [(a["attempt"], a["finish_reason"], a["error_kind"]) for a in llm.attempt_log] == [
            (1, None, "http_server_error"),
            (2, "stop", None),
        ]
        assert llm.metrics == {"llm_calls": 2, "retry_count": 1, "prompt_tokens": None, "completion_tokens": None}
        assert llm.usage_summary() == {
            "known_prompt_tokens": 17,
            "known_completion_tokens": 5,
            "prompt_usage_requests": 1,
            "completion_usage_requests": 1,
        }
