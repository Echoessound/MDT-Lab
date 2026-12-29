"""Public G01 parameters can be checked before touching secrets or reserving requests."""

import json
import socket
import sys

import httpx
import pytest

from mdt_demo.research import smoke_evidence as evidence
from mdt_demo.research import smoke_replay as replay
from mdt_demo.research.provider_config import LLMConfigInput
from mdt_demo.research.experiments import digest
from mdt_demo.research.role_models import RoleModel, BENCHMARK_ROLES
from mdt_demo.research.smoke_plan import smoke_plan, replay_roles
from scripts import run_llm_benchmark as cli
from test_research_plan_milestones import _make_llm_config, _public_resolver, _smart_llm_transport


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def fail(*a, **kw):
        pytest.fail("Unexpected network or .env access")

    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    monkeypatch.setattr(cli, "dotenv_values", fail)
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.delenv("MDT_LLM_API_KEY", raising=False)


_BASE = ["benchmark", "--base-url", "https://api.deepseek.com", "--model", "deepseek-flash"]
_CHECK = [*_BASE, "--mode", "preflight", "--check-smoke"]


def _cli(args, monkeypatch, capsys, *, expected=0):
    monkeypatch.setattr(sys, "argv", list(map(str, args)))
    capsys.readouterr()
    if expected == 2:
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
    else:
        assert cli.main() == expected
    out, err = capsys.readouterr()
    for marker in ("private", "test-secret", "Traceback"):
        assert marker not in out + err
    if expected == 2:
        assert not out and err
        return err
    assert not err
    return json.loads(out)


def test_plan_is_repeatable_without_credentials_dns_or_writes(monkeypatch, tmp_path, capsys):
    env = tmp_path / "private.env"
    env.write_text("MDT_LLM_API_KEY=test-secret\n")
    out = tmp_path / "not-created"
    first = _cli([*_CHECK, "--output-dir", out, "--env-file", env], monkeypatch, capsys)
    monkeypatch.setenv("MDT_LLM_API_KEY", "test-secret-in-env")
    second = _cli([*_CHECK, "--expected-smoke-plan-sha256", first["plan_sha256"]], monkeypatch, capsys)
    assert first == second and first["http_attempts_made"] == 0 and not first["credentials_checked"]
    plan = first["plan"]
    assert digest(plan) == first["plan_sha256"]
    assert plan["suite_max_http_attempts"] == 34 and plan["suite_max_output_tokens"] == 27200
    assert [s["visible_events"] for s in plan["scenarios"]] == [3, 2, 4]
    assert plan["connection_max_http_attempts"] == 2 and plan["connection_max_output_tokens"] == 1600
    assert all(m["thinking_mode"] == "disabled" and m["response_format_mode"] == "json_object"
               for m in plan["role_models"].values())
    assert not plan["heterogeneous_roles"] and not out.exists()
    assert all(not r.config.api_key for r in replay_roles(plan).values())
    assert "api_key" not in json.dumps(first) and "MDT_LLM" not in json.dumps(first)


@pytest.mark.parametrize("change", [
    ["--model", "changed"], ["--base-url", "https://different.example.org"],
    ["--timeout", "33"], ["--max-tokens", "1200"], ["--transport-retries", "3"],
    ["--temperature", ".2"], ["--json-mode", "json_schema"], ["--public-dns"],
    ["--sleep-seconds", "1"], ["--sleep-seconds", "-1"], ["--sleep-seconds", "nan"],
    ["--base-url", "https://example.org/?key=private"],
])
def test_plan_mismatch_precedes_credentials_and_dns(change, tmp_path, monkeypatch, capsys):
    plan = _cli(_CHECK, monkeypatch, capsys)
    env = tmp_path / "private.env"
    env.touch()
    output = tmp_path / "private-result"
    monkeypatch.setattr(evidence, "record_smoke", lambda *a, **kw: pytest.fail("reached provider"))
    _cli([*_BASE, "--mode", "smoke", "--expected-smoke-plan-sha256", plan["plan_sha256"],
          "--output-dir", output, "--env-file", env, *change], monkeypatch, capsys, expected=2)
    assert not output.exists()


@pytest.mark.parametrize("options", [
    ["--mode", "preflight", "--expected-smoke-plan-sha256", "not-a-digest"],
    ["--mode", "paired", "--check-smoke"], ["--mode", "smoke", "--check-smoke"],
    ["--mode", "preflight", "--check-smoke", "--source", "seed"],
    ["--mode", "preflight", "--check-smoke", "--max-requests", "1"],
    ["--mode", "preflight", "--check-smoke", "--check-selection"],
    ["--mode", "preflight", "--check-smoke", "--rule-hints", "off"],
    ["--mode", "preflight", "--check-smoke", "--scenario-id", "private"],
])
def test_smoke_modes_cannot_mix_with_paired_or_default_runs(options, tmp_path, monkeypatch, capsys):
    _cli([*_BASE, *options, "--output-dir", tmp_path / "private"], monkeypatch, capsys, expected=2)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failed", [False, True])
def test_per_role_limits_and_cli_recording_use_one_config_snapshot(failed, monkeypatch, tmp_path, capsys):
    rolefile = tmp_path / "private.json"
    rolefile.write_text(json.dumps({
        "general_reviewer": {"model": "probe", "max_tokens": 400, "transport_retries": 2},
        "oncology": {"model": "other", "base_url": "https://other.example.org", "api_key_env": "ROLE_TEST",
                     "transport_retries": 4, "max_tokens": 900, "json_mode": "json_schema"},
    }))
    public = _cli([*_CHECK, "--role-config", rolefile], monkeypatch, capsys)
    plan = public["plan"]
    assert plan["suite_max_http_attempts"] == 34 + 1 + 3 * 2 * 3
    assert plan["suite_max_output_tokens"] == 27200 - 1600 + 1200 + 3 * 2 * (4500 - 1600)
    assert plan["heterogeneous_roles"]
    path = tmp_path / "private-results"
    args = [*_BASE, "--mode", "smoke", "--expected-smoke-plan-sha256", public["plan_sha256"],
            "--role-config", rolefile, "--output-dir", path]
    _cli(args, monkeypatch, capsys, expected=2)
    assert not path.exists()
    main_token, other_token = "test-secret-main", "test-secret-role"
    monkeypatch.setenv("MDT_LLM_API_KEY", main_token)
    monkeypatch.setenv("ROLE_TEST", other_token)
    attempts = []
    mock = _smart_llm_transport()
    real_record = evidence.record_smoke

    def respond(request):
        body = json.loads(request.content)
        model = body["model"]
        if model == "other":
            assert request.url.host == "other.example.org" and body["max_tokens"] == 900
            assert request.headers["authorization"] == f"Bearer {other_token}"
        else:
            assert request.headers["authorization"] == f"Bearer {main_token}"
        attempts.append(model)
        if model == "other" and (failed or attempts.count("other") < 5):
            return httpx.Response(503)
        return mock.handle_request(request)

    def inject(*a, **kw):
        rolefile.write_text("private changed after validation")
        return real_record(*a, transport=httpx.MockTransport(respond), resolver=_public_resolver, **kw)

    monkeypatch.setattr(evidence, "record_smoke", inject)
    receipt = _cli(args, monkeypatch, capsys, expected=int(failed))
    assert receipt["external_plan_checked"] and not receipt["external_evidence_checked"]
    assert receipt["execution_source"] == "injected_transport"
    assert len(attempts) == receipt["suite_metrics"]["llm_calls"] <= plan["suite_max_http_attempts"]
    assert attempts[0] == "probe"
    assert receipt["all_scenarios_completed"] is (not failed)
    raw = (path / evidence.JOURNAL).read_text()
    assert "test-secret" not in raw and "ROLE_TEST" not in raw and "private" not in raw
    if not failed:
        assert receipt["suite_metrics"]["retry_count"] == 4
        assert receipt["scenarios"][0]["valid_opinions"] == 2
    else:
        assert receipt["terminal_errors"] == {"LLM_PROVIDER_ERROR": 3}
        assert receipt["scenarios"][0]["status"] == "incomplete"


def test_interruption_leaves_only_a_reservation_and_cannot_restart_in_place(tmp_path):
    roles = {role: RoleModel(_make_llm_config(), "json_schema", "provider_default", 1) for role in BENCHMARK_ROLES}
    plan = smoke_plan(roles, public_dns=False, sleep_seconds=0)
    path = tmp_path / "interrupted"
    journal = path / evidence.JOURNAL
    calls = []

    def interrupt(request):
        calls.append(1)
        assert json.loads(journal.read_bytes().splitlines()[-1]) == {
            "kind": "request", "data": {"number": 1, "attempt": 1},
        }
        raise KeyboardInterrupt

    def run():
        return evidence.record_smoke(path, roles, expected_plan_sha256=digest(plan),
                                     transport=httpx.MockTransport(interrupt), sleep_seconds=0, resolver=_public_resolver)

    with pytest.raises(KeyboardInterrupt):
        run()
    first = journal.read_bytes()
    assert [json.loads(line)["kind"] for line in first.splitlines()] == ["plan", "call", "request"]
    with pytest.raises(evidence.EvidenceError):
        replay.verify_smoke(journal)
    with pytest.raises(FileExistsError):
        run()
    assert first == journal.read_bytes() and len(calls) == 1


def test_failed_fsync_aborts_before_the_request(tmp_path, monkeypatch):
    roles = {role: RoleModel(_make_llm_config(), "json_schema", "provider_default", 1) for role in BENCHMARK_ROLES}
    plan = smoke_plan(roles, public_dns=False, sleep_seconds=0)
    writes = []

    def fail(fd):
        writes.append(1)
        if len(writes) == 3:
            raise OSError("private-failure")

    monkeypatch.setattr(evidence.os, "fsync", fail)
    with pytest.raises(evidence.EvidenceError):
        evidence.record_smoke(tmp_path / "blocked", roles, expected_plan_sha256=digest(plan),
                              transport=httpx.MockTransport(lambda req: pytest.fail("request not durable")),
                              sleep_seconds=0, resolver=_public_resolver)
    assert len(writes) == 3


def test_defaults_and_explicit_float_settings_share_one_public_digest():
    config = LLMConfigInput(model="fixture")
    explicit = LLMConfigInput(model="fixture", temperature=0.0, timeout_seconds=20.0)

    def plan_for(cfg):
        roles = {role: RoleModel(cfg, "json_schema", "provider_default", 1) for role in BENCHMARK_ROLES}
        return smoke_plan(roles, public_dns=False, sleep_seconds=0)

    assert digest(plan_for(config)) == digest(plan_for(explicit))
    assert replay_roles(plan_for(config))["pathology"].config == explicit
