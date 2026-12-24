import json
import sqlite3
import sys

import httpx
import pytest

from mdt_demo.research.archived_scoring import derive_evidence_ablation_row
from mdt_demo.research.llm_benchmark import run_g01_smoke_suite
from mdt_demo.research.llm_checkpoint import CHECKPOINT, RESULTS
from mdt_demo.research.provider import RunLLM
from mdt_demo.research.role_models import BENCHMARK_ROLES, RoleLLMDispatcher, load_role_configs, role_model_metadata
from scripts import run_llm_benchmark as benchmark
from test_research_plan_milestones import _public_resolver, _smart_llm_transport


def _roles():
    return {
        role: {
            "base_url": f"https://{role.replace('_', '-')}.example.org/v1",
            "model": f"fixture-{role}", "api_key_env": f"FIXTURE_KEY_{role.upper()}",
            "json_mode": "json_object" if role == "pathology" else "json_schema",
            "thinking_mode": "enabled" if role == "general_reviewer" else "disabled",
            "transport_retries": 2 if role == "pathology" else 1,
        }
        for role in BENCHMARK_ROLES
    }


def _fixture_keys():
    return {data["api_key_env"]: f"local-role-secret-{role}" for role, data in _roles().items()}


@pytest.mark.parametrize("contents", [
    {"oncology": {"api_key": "raw-secret"}},
    {"surgery": {"encrypted_api_key": "raw-secret"}},
    {"general_reviewer": {"secret": "raw-secret"}},
    {"oncology": {"unknown": "raw-secret"}},
    {"not_a_role": "raw-secret"},
    {"oncology": {"timeout": 10, "timeout_seconds": 20}},
    {"pathology": 123}, [],
    '{"oncology":{"model":"invalid","model":"raw-secret"}}',
])
def test_role_override_structure_rejects_ambiguous_fields_without_echo(tmp_path, contents):
    path = tmp_path / "roles.json"
    path.write_text(contents if isinstance(contents, str) else json.dumps(contents))
    with pytest.raises(ValueError) as exc:
        load_role_configs(path, defaults={}, environ={})
    assert "raw-secret" not in str(exc.value)


def test_role_config_inheritance_effective_metadata_and_validation(tmp_path):
    path = tmp_path / "roles.json"
    defaults = dict(provider="openai-compatible", base_url="https://fixture.example.com/v1", model="base",
                    api_key_env="GLOBAL", json_mode=None, transport_retries=3, timeout=12, max_tokens=200)
    path.write_text(json.dumps({
        "surgery": {"base_url": "https://api.deepseek.com", "api_key_env": "SURGICAL_KEY", "temperature": 0.5},
        "oncology": {"timeout_seconds": 15, "max_output_tokens": 455},
    }))
    cfgs, issues = load_role_configs(path, defaults=defaults, environ={"GLOBAL": "dummy-1", "SURGICAL_KEY": "dummy-2"})
    assert not issues
    metadata = role_model_metadata(cfgs)
    assert metadata["heterogeneous_roles"]
    assert set(metadata["role_models"]) == set(BENCHMARK_ROLES)
    surgery = metadata["role_models"]["surgery"]
    assert surgery["response_format_mode"] == "json_object"
    assert surgery["thinking_mode"] == "disabled" and surgery["transport_retries"] == 3
    assert cfgs["oncology"].config.max_output_tokens == 455 and cfgs["oncology"].config.timeout_seconds == 15
    assert not any(token in json.dumps(metadata) for token in ("api_key", "dummy-", "SURGICAL_KEY"))
    path.write_text("{}")
    cfgs, issues = load_role_configs(path, defaults=defaults, environ={"GLOBAL": "dummy"})
    assert not issues and role_model_metadata(cfgs)["heterogeneous_roles"] is False
    path.write_text(json.dumps({
        "oncology": {"base_url": "http://localhost/?raw-secret=true", "transport_retries": True},
        "surgery": {"base_url": "https://different.example.com"},
        "pathology": {"api_key_env": "EMPTY", "json_mode": "raw-secret"},
    }))
    _, issues = load_role_configs(path, defaults=defaults, environ={"GLOBAL": "dummy", "EMPTY": " "})
    assert {(r["role"], r["field"]) for r in issues} == {
        ("oncology", "base_url"), ("oncology", "transport_retries"),
        ("surgery", "api_key_env"), ("pathology", "api_key_env"), ("pathology", "json_mode"),
    }
    assert "raw-secret" not in json.dumps(issues)


def _transport(sent):
    upstream = _smart_llm_transport(fail_first_citation=True)
    roles = _roles()
    keys = _fixture_keys()

    def handler(request):
        body = json.loads(request.content)
        connection = len(body["messages"]) == 1
        role = "general_reviewer" if connection else json.loads(body["messages"][1]["content"])["agent_id"]
        settings = roles[role]
        assert str(request.url) == settings["base_url"] + "/chat/completions"
        assert body["model"] == settings["model"]
        assert request.headers["Authorization"] == "Bearer " + keys[settings["api_key_env"]]
        assert body["response_format"]["type"] == settings["json_mode"]
        assert body["thinking"] == {"type": settings["thinking_mode"]}
        sent.append(role)
        response = upstream.handle_request(request)
        if role == "surgery":
            payload = response.json()
            del payload["usage"]["completion_tokens"]
            return httpx.Response(200, json=payload)
        return response

    return httpx.MockTransport(handler)


def test_preflight_checks_five_effective_configs_offline_and_smoke_uses_role_endpoints(monkeypatch, tmp_path):
    path = tmp_path / "roles.json"
    roles = _roles()
    keys = _fixture_keys()
    path.write_text(json.dumps(roles))
    env_file = tmp_path / ".fixture.env"
    env_file.write_text("\n".join(f"{name}={value}" for name, value in keys.items()))
    for name in keys:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "argv", [
        "benchmark", "--mode", "preflight", "--role-config", str(path), "--env-file", str(env_file),
        "--output-dir", str(tmp_path / "out"),
    ])
    assert benchmark.main() == 0
    text = (tmp_path / "out" / "g01_preflight.json").read_text()
    report = json.loads(text)
    assert report["configuration_ready"] and report["http_attempts_made"] == 0
    assert report["suite_max_http_attempts"] == 38
    assert report["heterogeneous_roles"] and set(report["role_models"]) == set(BENCHMARK_ROLES)
    assert not any(key in text for key in keys.values())
    monkeypatch.setenv(roles["surgery"]["api_key_env"], " ")
    assert benchmark.main() == 1
    not_ready = json.loads((tmp_path / "out" / "g01_preflight.json").read_text())
    assert [(r["role"], r["field"]) for r in not_ready["configuration_issues"]] == [("surgery", "api_key_env")]
    sent = []
    configs, issues = load_role_configs(path, defaults={}, environ=keys)
    assert not issues
    result = run_g01_smoke_suite(configs["general_reviewer"].config, role_configs=configs,
                                 transport=_transport(sent), resolver=_public_resolver)
    assert result["connection_test"]["ok"] and result["compatibility"]["all_scenarios_completed"]
    assert result["compatibility"]["all_temporal_audits_passed"] and result["heterogeneous_roles"]
    assert result["execution_source"] == "injected_transport"
    assert result["role_models"] == role_model_metadata(configs)["role_models"]
    assert set(sent) == set(BENCHMARK_ROLES)
    suite = result["suite_metrics"]
    assert suite["llm_calls"] == len(sent)
    assert suite["completion_tokens"] is None and suite["known_completion_tokens"] > 0
    assert suite["completion_usage_requests"] == len(sent) - sent.count("surgery")
    assert result["compatibility"]["validation_totals"]["retry_recovered"] == 1
    assert not any(key in json.dumps(result) for key in keys.values())


def test_paired_role_models_share_checkpoint_meters_and_first_attempt_candidates(monkeypatch, tmp_path):
    roles = _roles()
    keys = _fixture_keys()
    path = tmp_path / "roles.json"
    path.write_text(json.dumps(roles))
    for name, value in keys.items():
        monkeypatch.setenv(name, value)
    sent = []
    transport = _transport(sent)
    monkeypatch.setattr(benchmark, "RunLLM", lambda config, **kw: RunLLM(
        config, transport=transport, resolver=_public_resolver, **kw))
    args = [
        "benchmark", "--mode", "paired", "--role-config", str(path), "--source", "seed", "--max-cases", "1",
        "--triggers", "all", "--scenario-id", "LUNG-SYN-001:v1:E002", "--sleep-seconds", "0", "--output-dir", str(tmp_path / "out"),
    ]
    monkeypatch.setattr(sys, "argv", [*args, "--max-trajectories", "2"])
    assert benchmark.main() == 3
    with sqlite3.connect(tmp_path / "out" / CHECKPOINT) as db:
        b1 = json.loads(db.execute("select meter from attempts where trajectory='B1'").fetchone()[0])
    assert b1["llm_calls"] == 4 and b1["prompt_usage_requests"] == 4
    assert b1["completion_usage_requests"] == 3 and b1["known_completion_tokens"] == 135
    assert b1["completion_tokens"] is None
    count_before_resume = len(sent)
    path.write_text(json.dumps({**roles, "surgery": {**roles["surgery"], "model": "changed-model"}}))
    monkeypatch.setattr(sys, "argv", [*args, "--resume"])
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    assert exc.value.code == 2 and len(sent) == count_before_resume
    path.write_text(json.dumps(roles))
    assert benchmark.main() == 0
    archive = json.loads((tmp_path / "out" / RESULTS).read_text())
    assert archive["max_requests"] == 74  # 66 baseline slots plus one extra retry on 8 pathology calls.
    matrix, = archive["matrices"].values()
    assert archive["role_models"] == matrix["role_models"]
    assert matrix["heterogeneous_roles"] and matrix["execution_source"] == "injected_transport"
    assert set(sent) == set(BENCHMARK_ROLES) and sent.count("general_reviewer") == 2
    assert archive["suite_metrics"]["llm_calls"] == matrix["suite_metrics"]["llm_calls"] == len(sent)
    assert archive["suite_metrics"]["completion_usage_requests"] == len(sent) - sent.count("surgery")
    assert archive["suite_metrics"]["known_completion_tokens"] == matrix["suite_metrics"]["known_completion_tokens"]
    for trace in matrix["trajectories"].values():
        assert trace["temporal_audit_passed"]
        calls = trace["model_calls"]
        assert trace["validation_telemetry"]["first_attempt_calls"] == len(calls)
        assert all(call["first_attempt_candidate"]["agent_id_matched"] for call in calls)
        assert sum(len(call["http_attempts"]) for call in calls) == trace["llm_calls"]
    b0 = matrix["trajectories"]["B0"]
    assert b0["validation_telemetry"]["retry_recovered"] == 1
    assert b0["model_calls"][0]["first_attempt_candidate"]["error_kind"] == "invalid_role_or_evidence"
    assert derive_evidence_ablation_row(matrix)["status"] == "derived"
    for output in (tmp_path / "out").iterdir():
        assert not any(key.encode() in output.read_bytes() for key in keys.values())


def test_dispatcher_rejects_mixed_execution_sources(tmp_path):
    path = tmp_path / "roles.json"
    path.write_text(json.dumps(_roles()))
    configs, _ = load_role_configs(path, defaults={}, environ=_fixture_keys())

    def inconsistent(config, **kwargs):
        transport = None if config.model.endswith("surgery") else httpx.MockTransport(lambda _: pytest.fail())
        return RunLLM(config, resolver=_public_resolver, transport=transport, **kwargs)

    with pytest.raises(ValueError):
        RoleLLMDispatcher(configs, llm_class=inconsistent)
