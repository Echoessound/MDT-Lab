"""Offline G05 public plan, run, transport, resume and archive checks on synthetic cases."""

from copy import deepcopy
import json
import shutil
import socket
import subprocess
import sys

import httpx
import pytest

from mdt_demo.research.experiments import digest
from mdt_demo.research.llm_checkpoint import RESULTS, STATUS
from mdt_demo.research.pilot_execution import IMPLEMENTATION, check_execution, execution_plan
from mdt_demo.research.pilot_planning import build_pilot_plan
from mdt_demo.research.provider import RunLLM
from scripts import run_llm_benchmark as benchmark
from scripts.build_pilot_reader import publish_reader
from scripts.build_repro_pack import build_repro_pack
from scripts.replay_pilot_pack import replay_pack
from test_pilot_pack_replay import _run
from test_pilot_run_checkpoint import _checkpoint, selected_pack
from test_pilot_run_replay import _rewrite
from test_pilot_run_selection import check_selection, pilot_release
from test_pilot_usage_binding import _rehash_execution_plan
from test_research_plan_milestones import _public_resolver
from test_review_replay import _sha, _tree


def _options(release):
    return [*release["args"], "--model", "fixture", "--base-url", "https://fixture.example.com/v1",
            "--interleave", "--interleave-seed", "43", "--rule-hints", "off", "--sleep-seconds", "0"]


def test_read_only_plan_resolves_five_roles_without_any_provider_or_output(check_selection, pilot_release, tmp_path):
    old = check_selection(limit=400)
    assert "execution_plan" not in old
    roles = tmp_path / "private-roles.json"
    roles.write_text(json.dumps({"surgery": {"model": "surgery-v2", "temperature": .6, "max_tokens": 3400,
                                             "api_key_env": "PRIVATE_SURGERY_KEY"}}))
    args = [*_options(pilot_release), "--check-execution", "--role-config", str(roles), "--public-dns",
            "--env-file", str(tmp_path / "missing"), "--output-dir", str(tmp_path / "private-output")]
    result = check_selection(args, limit=400)
    public = result["execution_plan"]
    assert result["execution_plan_sha256"] == digest(public)
    assert public["run_binding_sha256"] == old["run_binding_sha256"] == result["run_binding_sha256"]
    assert not result["credentials_checked"] and result["provider_requests_sent"] == 0
    assert public["public_dns"] and public["interleave_methods"] and public["interleave_seed"] == 43
    assert public["rule_hints_mode"] == "off" and len(public["withheld_rule_hint_keys"]) == 3
    assert set(public["implementation_sha256"]) == set(IMPLEMENTATION)
    assert public["request_limit"] == 400 and public["max_output_tokens_at_request_limit"] == 400 * 3400
    assert public["sleep_seconds"] == 0 and public["repeat_index"] == 1
    assert len(public["role_models"]) == 5 and public["heterogeneous_roles"]
    assert public["role_models"]["surgery"]["model"] == "surgery-v2"
    assert public["role_models"]["general_reviewer"]["max_output_tokens"] == 2000
    assert "PRIVATE_SURGERY_KEY" not in json.dumps(result)
    assert public["specialist_schema_sha256"] != public["general_schema_sha256"]
    assert check_selection([*args, "--expected-execution-plan-sha256", digest(public).upper()], limit=400) == result
    # Formatting, aliases and an env var rename do not change the recipient or actual settings.
    roles.write_text(json.dumps({"surgery": {"model": "surgery-v2", "temperature": .6, "max_output_tokens": 3400,
                                             "api_key_env": "OTHER_ENV"}}, indent=2))
    assert check_selection(args, limit=400) == result
    assert check_selection(args, limit=0)["execution_plan"]["max_output_tokens_at_request_limit"] == 0


@pytest.fixture
def run_fixture(pilot_release, monkeypatch, tmp_path, capsys, request):
    args = _options(pilot_release)
    target = tmp_path / "batch"
    key = "offline-execution-fixture"
    monkeypatch.setenv("MDT_LLM_API_KEY", key)
    roles = tmp_path / "run-roles.json"
    roles.write_text(json.dumps({"general_reviewer": {"thinking_mode": "disabled"},
                                 "radiology": {"model": "radiology-fixture", "json_mode": "json_object",
                                               "temperature": .1, "max_tokens": 2200}}))
    cap = 1148 if len(pilot_release["ids"]) == 28 else 400
    args.extend(["--role-config", str(roles), "--max-requests", str(cap)])
    requests = []
    retry = getattr(request, "param", None)
    pilot_release["fault"] = retry

    def respond(req):
        body = json.loads(req.content)
        ctx = json.loads(body["messages"][1]["content"])
        assert req.headers["Authorization"] == f"Bearer {key}"
        assert str(req.url) == "https://fixture.example.com/v1/chat/completions"
        assert "missing_information" not in ctx and "unplaced_records" not in ctx
        role = ctx["agent_id"]
        if role == "radiology":
            assert body["model"] == "radiology-fixture" and body["response_format"]["type"] == "json_object"
            assert body["temperature"] == .1 and body["max_tokens"] == 2200
        else:
            assert body["model"] == "fixture" and body["response_format"]["type"] == "json_schema"
        requests.append((role, body.get("thinking")))
        if retry == "thinking" and role == "general_reviewer" and "thinking" in body:
            return httpx.Response(400, json={"error": "sensitive-response"})
        if retry == "fail" and role == "radiology":
            return httpx.Response(401, json={"error": "sensitive-response"})
        evidence = ctx["evidence_registry"][-1]
        reply = {
            "agent_id": role, "decision": "NEED_MORE_INFORMATION", "confidence": "medium",
            "summary": "synthetic", "missing_information": [], "evidence_ids": [evidence["evidence_id"]],
            "claims": [{k: evidence[k] for k in ("evidence_id", "fact_key", "value")}],
        }
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}],
                                          "usage": {"prompt_tokens": 120, "completion_tokens": 45}})

    def generator(config, **kw):
        def resolve(host):
            if retry == "dns" or retry == "mixed-dns" and config.model == "radiology-fixture":
                raise OSError("sensitive-response")
            if retry == "private":
                return ["127.0.0.1"]
            return _public_resolver(host)

        return RunLLM(config, resolver=resolve, transport=httpx.MockTransport(respond), **kw)

    monkeypatch.setattr(benchmark, "RunLLM", generator)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a: pytest.fail("unexpected DNS"))

    def run(*extra, code=0):
        monkeypatch.setattr(sys, "argv", ["benchmark", *args, "--output-dir", str(target), *extra])
        if code == 2:
            with pytest.raises(SystemExit) as exc:
                benchmark.main()
            assert exc.value.code == 2
        else:
            assert benchmark.main() == code
        out, err = capsys.readouterr()
        assert all(x not in out + err for x in (key, "sensitive-response", "private-family-", "SYN_EVT_", "Traceback"))
        if code == 2:
            assert not out and err and str(tmp_path) not in err
        return out

    report = json.loads(run("--check-execution"))
    assert not target.exists() and not requests
    pilot_release["preflight"] = report
    approval = ["--expected-execution-plan-sha256", report["execution_plan_sha256"]]
    return run, approval, target, roles, requests


def test_locked_resume_requires_the_same_plan_even_before_credentials(run_fixture, pilot_release, monkeypatch):
    run, approval, output, _, requests = run_fixture
    run(*approval, "--max-trajectories", "1", code=3)
    assert json.loads((output / STATUS).read_bytes())["pause_reason"] == "trajectory_limit"
    before = _tree(output)
    plan, cap, used = _checkpoint(output)
    assert cap == 400 and used == len(requests) > 0
    assert check_execution(plan) == json.loads((output / STATUS).read_bytes())["execution_plan_sha256"] == approval[1]
    assert execution_plan(plan) == pilot_release["preflight"]["execution_plan"]
    other = json.loads(run("--check-execution", "--public-dns"))

    def forbidden(*args, **kwargs):
        pytest.fail("mismatch reached credentials or network")

    monkeypatch.setattr(benchmark, "dotenv_values", forbidden)
    monkeypatch.setattr(benchmark, "public_dns_routing", forbidden)
    monkeypatch.setattr(benchmark, "RunLLM", forbidden)
    for options in ([], [approval[0], "0" * 64], [approval[0], other["execution_plan_sha256"], "--public-dns"]):
        run(*options, "--resume", "--env-file", __file__, code=2)
        assert _tree(output) == before and len(requests) == used


@pytest.fixture
def selected_batch(run_fixture, pilot_release):
    run, approval, target, _, requests = run_fixture
    run(*approval, "--max-trajectories", "3", code=3)
    assert json.loads((target / STATUS).read_bytes())["pause_reason"] == "trajectory_limit"
    plan, limit, used = _checkpoint(target)
    assert len(requests) == used and 0 <= used < limit
    failed = pilot_release["fault"] in ("fail", "dns", "mixed-dns", "private")
    run(*approval, "--resume", code=int(failed))
    assert _checkpoint(target) == (plan, limit, len(requests))
    path = target / RESULTS
    archive = json.loads(path.read_bytes())
    assert check_execution(archive, approval[1]) == approval[1]
    assert (archive["batch_status"] == "completed_with_failures") == failed
    assert archive["execution_source"] == "injected_transport"
    assert archive["suite_metrics"]["llm_calls"] == len(requests)
    assert "offline-execution-fixture" not in path.read_text() and "sensitive-response" not in path.read_text()
    attempts = [a for m in archive["matrices"].values() for t in m["trajectories"].values()
                for c in t["model_calls"] for a in c["http_attempts"]]
    assert len(attempts) == len(requests) and all(len(a["request_settings_sha256"]) == 64 for a in attempts)
    return path, dict(scope_manifest=pilot_release["scope"], selection_path=pilot_release["selection"],
                      expected_selection_sha256=pilot_release["selection_sha256"],
                      expected_execution_plan_sha256=approval[1])


@pytest.mark.parametrize("run_fixture", [None, "thinking", "fail"], indirect=True)
def test_preflight_reaches_archive_planning_scoring_and_independent_reader(selected_pack, pilot_release, run_fixture):
    pack, plan = selected_pack
    _, approval, target, _, requests = run_fixture
    assert plan["execution_plan_sha256"] == approval[1]
    assert plan["external_execution_plan_checked"] and "execution_plan_not_verified" not in plan["unseal_gate"]["blockers"]
    assert approval[1] in (target.parent / "report" / "pilot_report.md").read_text()
    assert "--expected-execution-plan-sha256" in (pack / "reproduce.md").read_text()
    assert not replay_pack(pack)["external_execution_plan_checked"]
    preview = pilot_release["preflight"]
    replay = replay_pack(pack, expected_selection_sha256=pilot_release["selection_sha256"],
                         expected_execution_plan_sha256=approval[1].upper(),
                         expected_run_binding_sha256=preview["run_binding_sha256"])
    assert replay["external_execution_plan_checked"] and replay["execution_plan_sha256"] == approval[1]
    assert replay["dev_run_usage"]["cumulative_usage"]["llm_calls"] == len(requests)
    if pilot_release["fault"] == "thinking":
        general = [setting for role, setting in requests if role == "general_reviewer"]
        assert general == [{"type": "disabled"}, None] * 8
        assert replay["dev_run_usage"]["cumulative_usage"]["retry_count"] == 8
    assert replay["dev_run_usage"]["execution_by_cell"] == plan["execution_by_cell"]
    assert all(s not in json.dumps(replay) for s in ("fixture.example.com", "radiology-fixture", "private-family-"))
    with pytest.raises(ValueError):
        replay_pack(pack, expected_execution_plan_sha256="0" * 64)


@pytest.mark.parametrize("flags", [
    ["--model", "unexpected"], ["--base-url", "https://alternate.example.com/v1"],
    ["--temperature", ".25"], ["--timeout", "42"], ["--json-mode", "json_object"],
    ["--interleave-seed", "42"], ["--rule-hints", "on"], ["--max-tokens", "2400"],
    ["--sleep-seconds", ".1"], ["--public-dns"], ["--max-requests", "401"],
    ["--sleep-seconds", "nan"], ["--sleep-seconds", "inf"], ["--sleep-seconds", "-1"],
    ["--transport-retries", "2"], ["--repeat-index", "2"], ["--split-filter", "test"],
])
def test_changed_public_settings_cannot_consult_secrets_dns_or_create_directory(run_fixture, monkeypatch, flags):
    run, approval, output, _, requests = run_fixture

    def forbidden(*a, **kw):
        pytest.fail("unexpected credential, DNS, provider or checkpoint access")

    class NoEnvironment:
        environ = property(forbidden)

    monkeypatch.setattr(benchmark, "os", NoEnvironment())
    for name in ("dotenv_values", "public_dns_routing", "RunLLM", "open_checkpoint"):
        monkeypatch.setattr(benchmark, name, forbidden)
    run(*approval, *flags, "--env-file", __file__, code=2)
    assert not output.exists() and not requests


def test_all_role_settings_are_resolved_once_and_key_material_is_excluded(run_fixture, monkeypatch):
    run, approval, target, roles, requests = run_fixture
    original = roles.read_bytes()
    for invalid in ({"radiology": {"model": "different"}}, {"oncology": {"transport_retries": 2}},
                    {"pathology": {"thinking_mode": "enabled"}}, {"surgery": {"api_key": "illegal"}},
                    {"surgery": {"base_url": "https://new.example.com"}},
                    {"surgery": {"model": "sk-" + "x" * 19}}):
        roles.write_text(json.dumps(invalid))
        run(*approval, code=2)
        if invalid.get("surgery", {}).get("model"):
            run("--check-execution", code=2)
    assert not target.exists() and not requests
    roles.write_bytes(original)
    with monkeypatch.context() as mismatch:
        mismatch.setenv("MDT_LLM_API_KEY", "radiology-fixture")
        run(*approval, code=2)
    assert not target.exists() and not requests
    # Even if the file changes during credential resolution, the approved settings are the only ones used.
    def swap(*args, **kwargs):
        roles.write_text(json.dumps({"radiology": {"model": "unapproved"}}))
        return {}

    monkeypatch.setattr(benchmark, "dotenv_values", swap)
    run(*approval, "--env-file", __file__, "--max-trajectories", "6", code=3)
    assert any(role == "radiology" for role, _ in requests)
    assert _checkpoint(target)[0]["role_models"]["radiology"]["model"] == "radiology-fixture"
    run(*approval, "--resume", code=2)


@pytest.mark.parametrize("fault", ["model", "temperature", "cap", "format", "timeout", "prompt", "retry", "host"])
def test_changed_outgoing_parameters_pause_the_entire_batch_without_a_reservation(run_fixture, monkeypatch, fault):
    run, approval, output, _, requests = run_fixture
    from mdt_demo.research import provider

    original = benchmark.RunLLM

    def generator(config, **options):
        instance = original(config, **options)
        if fault == "format":
            instance._response_format_mode = "json_object" if instance._response_format_mode == "json_schema" else "json_schema"
        elif fault == "retry":
            instance._transport_retries = 2
        elif fault != "prompt":
            key, value = {"model": ("model", "unplanned"), "temperature": ("temperature", 1.1),
                          "cap": ("max_output_tokens", 1999), "host": ("base_url", "https://new.example.com"),
                          "timeout": ("timeout_seconds", 1.0)}[fault]
            instance._config = config.model_copy(update={key: value})
        return instance

    monkeypatch.setattr(benchmark, "RunLLM", generator)
    if fault == "prompt":
        # The specialist dispatcher has a different prompt from the one frozen by the CLI.
        monkeypatch.setattr(provider, "SYSTEM_PROMPT", "unplanned")
    run(*approval, code=3)
    status = json.loads((output / STATUS).read_bytes())
    assert status["pause_reason"] == "execution_plan_mismatch"
    assert status["attempts_this_invocation"] == 1 + int(fault == "prompt" and bool(requests))
    assert status["request_slots_reserved"] == len(requests) == _checkpoint(output)[2]
    assert not requests or fault == "prompt" and requests == [("general_reviewer", {"type": "disabled"})]
    assert not (output / RESULTS).exists()


def test_rehashed_archive_cannot_change_plan_request_or_returned_model_identity(selected_batch, pilot_release, tmp_path):
    path, binding = selected_batch
    old = json.loads(path.read_bytes())
    cohort = pilot_release["cohort"]
    original = binding["expected_execution_plan_sha256"]
    writable = tmp_path / "variant.json"
    unverified = {k: v for k, v in binding.items() if k != "expected_execution_plan_sha256"}
    plan = build_pilot_plan(cohort, [path], **unverified)
    assert not plan["external_execution_plan_checked"]
    assert "execution_plan_not_verified" in plan["unseal_gate"]["blockers"]
    for fault in ("changed_url", "seed", "limit", "schema", "dns", "hint_keys", "implementation", "runtime",
                  "commit", "env_key", "missing_file", "type", "controls", "primary", "sleep", "role", "attempt",
                  "omitted", "before", "after", "count", "token", "removed", "both", "digest"):
        data = deepcopy(old)
        control = data["execution_controls"]
        trace = next(iter(data["matrices"].values()))["trajectories"]["B1"]
        attempt = trace["model_calls"][0]["http_attempts"][0]
        report = trace["report"]
        info = report["initial_opinions"][0]["model_info"]
        if fault == "changed_url":
            data["role_models"]["radiology"]["base_url"] = "https://alternate.example.com"
        elif fault == "seed":
            data["interleave_seed"] += 1
        elif fault == "limit":
            data["role_models"]["radiology"]["max_output_tokens"] += 1
        elif fault == "schema":
            control["general_schema_sha256"] = "0" * 64
        elif fault == "dns":
            control["public_dns"] = True
        elif fault == "hint_keys":
            data["withheld_rule_hint_keys"] = []
        elif fault == "implementation":
            data["implementation_sha256"][IMPLEMENTATION[-1]] = "f" * 64
        elif fault == "runtime":
            data["runtime"]["python"] = "3.0"
        elif fault == "commit":
            data["code_commit"] = "a" * 40
        elif fault == "env_key":
            data["role_models"]["pathology"]["api_key_env"] = "extra"
        elif fault == "missing_file":
            data["implementation_sha256"].pop(IMPLEMENTATION[0])
        elif fault == "type":
            control["public_dns"] = 0
        elif fault == "controls":
            control["unrecognized"] = False
        elif fault == "primary":
            data["model"] = "changed"
        elif fault == "sleep":
            control["sleep_seconds"] = 1.0
        elif fault == "role":
            trace["withheld_rule_hint_keys"] = []
        elif fault == "attempt":
            attempt["request_settings_sha256"] = "0" * 64
        elif fault == "omitted":
            del attempt["request_settings_sha256"]
        elif fault == "before":
            info["model"] = "changed"
        elif fault == "after":
            report["final_opinions"][0]["model_info"]["prompt_version"] = "changed"
        elif fault in ("count", "token"):
            for stage in ("initial_opinions", "final_opinions"):
                report[stage][0]["model_info"]["attempts" if fault == "count" else "prompt_tokens"] += 1
        elif fault == "digest":
            data["execution_plan_sha256"] = "c" * 64
        elif fault in ("removed", "both"):
            del data["execution_plan_sha256"]
            if fault == "both":
                del data["execution_controls"]
        _rehash_execution_plan(data)
        writable.write_text(json.dumps(data))
        with pytest.raises(ValueError):
            build_pilot_plan(cohort, [writable], **binding)
        # The request-level commitment also prevents removing both markers on the raw batch.
        if fault == "both":
            with pytest.raises(ValueError):
                build_pilot_plan(cohort, [writable], **unverified)
    updated = deepcopy(old)
    updated["execution_controls"]["sleep_seconds"] = .5
    updated["execution_plan_sha256"] = digest(execution_plan(updated))
    assert updated["execution_plan_sha256"] != original
    _rehash_execution_plan(updated)
    writable.write_text(json.dumps(updated))
    with pytest.raises(ValueError):
        build_pilot_plan(cohort, [writable], **binding)


def test_score_checks_external_digest_and_bound_pilot_settings_before_publication(selected_pack, selected_batch, tmp_path):
    pack, report = selected_pack
    path, options = selected_batch
    plan_path = tmp_path / "report" / "pilot_plan.json"
    correct = options["expected_execution_plan_sha256"]
    args = dict(llm_archive=path, annotations_path=tmp_path / "review" / "adjudication.jsonl",
                pilot_plan_path=plan_path)
    fresh = tmp_path / "four"
    build_repro_pack(**args, expected_execution_plan_sha256=correct.upper(), output_dir=fresh)
    assert len(list(fresh.iterdir())) == 4
    published = json.loads((fresh / "statistics_summary.json").read_bytes())
    assert published["provenance"]["archive"]["execution_plan_sha256"] == correct
    before = _tree(pack)
    with pytest.raises(ValueError):
        build_repro_pack(**args, expected_execution_plan_sha256="0" * 64, full_repro_pack=True, output_dir=pack)
    with pytest.raises(ValueError):
        build_repro_pack(expected_execution_plan_sha256=correct, output_dir=pack)
    for field in ("model", "implementation", "digest", "removed"):
        wrong = deepcopy(report)
        gate = wrong.pop("unseal_gate")
        if field == "model":
            wrong["settings"]["role_models"]["surgery"]["model"] = "changed"
        if field == "implementation":
            wrong["source_archives"][0]["implementation_digest"] = "0" * 64
        if field == "digest":
            wrong["execution_plan_sha256"] = "f" * 64
        if field == "removed":
            del wrong["execution_plan_sha256"]
        gate["pilot_plan_sha256"] = digest(wrong)
        altered = tmp_path / "different.json"
        altered.write_text(json.dumps({**wrong, "unseal_gate": gate}))
        with pytest.raises(ValueError):
            build_repro_pack(**{**args, "pilot_plan_path": altered}, full_repro_pack=True, output_dir=pack)
        assert _tree(pack) == before


def test_reader_checks_public_settings_despite_synchronized_copies_and_rehashed_files(selected_pack, tmp_path):
    pack, plan = selected_pack
    expected = plan["execution_plan_sha256"]
    for fault in ("credentials", "digest", "timeout", "schema", "runtime", "dns", "source", "removed", "regenerated"):
        def mutate(entry, *_):
            if fault == "credentials":
                entry["role_models"]["pathology"]["api_key"] = "extra"
            elif fault == "digest":
                entry["execution_plan_sha256"] = "0" * 64
            elif fault == "timeout":
                entry["role_models"]["surgery"]["timeout_seconds"] = 22.0
            elif fault == "schema":
                entry["execution_controls"]["general_schema_sha256"] = "0" * 64
            elif fault == "runtime":
                entry["runtime"]["httpx"] = "1.2.3"
            elif fault == "dns":
                entry["execution_controls"]["public_dns"] = True
            elif fault == "source":
                entry["implementation_sha256"][IMPLEMENTATION[0]] = "1" * 64
            elif fault == "removed":
                del entry["execution_plan_sha256"]
                del entry["execution_controls"]
            elif fault == "regenerated":
                entry["execution_controls"]["sleep_seconds"] = 1.0
                entry["execution_plan_sha256"] = digest(execution_plan(entry))

        directory = tmp_path / fault
        shutil.copytree(pack, directory)
        _rewrite(directory, mutate, sync_settings=True)
        with pytest.raises(ValueError):
            replay_pack(directory, expected_execution_plan_sha256=expected)
        if fault not in ("removed", "regenerated"):
            with pytest.raises(ValueError):
                replay_pack(directory)


@pytest.mark.parametrize("pilot_release", ["six-cells"], indirect=True)
def test_detached_reader_replays_bound_six_cell_batch_without_the_repo(selected_pack, pilot_release, tmp_path):
    pack, plan = selected_pack
    approval = pilot_release["preflight"]
    args = ["--expected-reproduce-sha256", _sha(pack / "reproduce.md"),
            "--expected-selection-sha256", approval["selection_sha256"],
            "--expected-run-binding-sha256", approval["run_binding_sha256"],
            "--expected-execution-plan-sha256", approval["execution_plan_sha256"]]
    source = _run(pack, *args)
    assert source["passed"] and source["external_execution_plan_checked"]
    assert source["scenario_count"] == source["family_count"] == 28 and source["method_rows"] == 196
    assert source["dev_run_usage"]["latest_trajectory_count"] == 168
    assert plan["execution_by_cell"] == source["dev_run_usage"]["execution_by_cell"]
    assert len(plan["execution_by_cell"]) == 6
    assert source["dev_run_usage"]["cumulative_usage"]["llm_calls"] == 378
    reader = tmp_path / "offline" / "g05-reader.pyz"
    publish_reader(reader)
    pack.rename(reader.parent / "pack")
    for name in ("batch", "report", "review", "private-release", "private-frozen"):
        (tmp_path / name).rename(tmp_path / (name + "-removed"))
    command = [sys.executable, "-I", "-B", "-S", reader.name, "--pack", "pack", *args]
    before = _tree(reader.parent)
    result = subprocess.run(command, cwd=reader.parent, timeout=20, capture_output=True, check=True)
    assert not result.stderr and json.loads(result.stdout) == source
    failed = subprocess.run([*command[:-1], "invalid"], cwd=reader.parent, timeout=20, capture_output=True)
    assert failed.returncode == 2 and not failed.stdout and b"invalid" not in failed.stderr
    assert before == _tree(reader.parent)


@pytest.mark.parametrize("run_fixture", ["dns", "mixed-dns", "private"], indirect=True)
def test_pre_http_failures_keep_all_scenarios_and_do_not_inflate_http_counts(selected_pack, pilot_release, run_fixture):
    pack, plan = selected_pack
    _, approval, target, _, requests = run_fixture
    fixture = pilot_release["fault"]
    result = _run(pack, *approval)
    usage = result["dev_run_usage"]
    assert result["scenario_count"] == result["family_count"] == 8
    assert result["method_rows"] == 56 and usage["attempt_count"] == usage["latest_trajectory_count"] == 48
    assert usage["cumulative_usage"]["llm_calls"] == len(requests) == _checkpoint(target)[2]
    assert usage["request_slots_remaining"] == 400 - len(requests)
    code = "LLM_PRIVATE_DESTINATION" if fixture == "private" else "LLM_DNS_ERROR"
    calls = sum(t["agent_calls"] for m in json.loads((target / RESULTS).read_bytes())["matrices"].values()
                for t in m["trajectories"].values())
    count = sum(cell["failed_role_calls"][code] for cell in plan["execution_by_cell"])
    assert count == calls - len(requests) == usage["failed_before_http"] > 0
    assert usage["unconfirmed_http_attempts"] == 0
    if fixture != "mixed-dns":
        assert not requests and plan["trajectory_status_counts"] == {"failed": 48}
        assert usage["cumulative_usage"]["prompt_tokens"] is None
    else:
        assert requests and plan["trajectory_status_counts"]["incomplete"] > 0
