"""End-to-end G01 public plans, private receipts and offline replay. Never call a real service."""

from collections import Counter
import hashlib
import json
import os
import socket
import subprocess
import sys

import httpx
import pytest

from mdt_demo.research import llm_benchmark, smoke_plan as planning
from mdt_demo.research import smoke_evidence as evidence
from mdt_demo.research import smoke_replay as replay
from mdt_demo.research.experiments import digest, encoded
from mdt_demo.research.role_models import BENCHMARK_ROLES, RoleModel
from mdt_demo.research.smoke_plan import smoke_plan
from scripts import run_llm_benchmark as cli
from scripts import rehearse_g01_evidence as rehearsal
from scripts import verify_g01_evidence as verify
from test_research_plan_milestones import _make_llm_config, _public_resolver, _smart_llm_transport


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    def offline(*a, **k):
        pytest.fail("G01 attempted a real connection")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.delenv("MDT_LLM_API_KEY", raising=False)


@pytest.fixture
def roles():
    return {role: RoleModel(_make_llm_config(), "json_schema", "provider_default", 1)
            for role in BENCHMARK_ROLES}


@pytest.fixture
def record(tmp_path, roles):
    def capture(*, name="run", transport=None, settings=roles, resolver=_public_resolver, public_dns=False):
        directory = tmp_path / name
        plan = smoke_plan(settings, public_dns=public_dns, sleep_seconds=0)
        sha = evidence.record_smoke(
            directory, settings, expected_plan_sha256=digest(plan), public_dns=public_dns, sleep_seconds=0,
            transport=transport or _smart_llm_transport(), resolver=resolver,
        )
        path = directory / evidence.JOURNAL
        raw = path.read_bytes()
        assert sha == hashlib.sha256(raw).hexdigest()
        if os.name == "posix":
            assert directory.stat().st_mode & 0o077 == 0 and path.stat().st_mode & 0o077 == 0
        assert all(s.config.api_key.get_secret_value().encode() not in raw for s in settings.values())
        return path, digest(plan), sha
    return capture


def _rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def _of(rows, kind):
    return [row["data"] for row in rows if row["kind"] == kind]


def _verify(path, plan, sha):
    before = path.stat().st_mtime_ns, path.read_bytes()
    result = replay.verify_smoke(path, expected_plan_sha256=plan, expected_evidence_sha256=sha)
    assert before == (path.stat().st_mtime_ns, path.read_bytes())
    return result


def test_replay_runs_the_gate_without_a_provider_or_credentials(record, monkeypatch):
    path, plan, sha = record(transport=_smart_llm_transport(fail_first_citation=True))
    raw = path.read_text()
    assert "api_key" not in raw and "FAKE_EVENT" not in raw and "依据冻结" not in raw
    assert '"unplaced_records":' not in raw and "molecular_record" not in raw
    rows = _rows(path)
    assert Counter(r["kind"] for r in rows) == dict(plan=1, call=13, request=14, result=14,
                                                  outcome=13, scenario=3, suite=1)
    assert [r["number"] for r in _of(rows, "request")] == list(range(1, 15))
    monkeypatch.setattr(evidence, "RoleLLMDispatcher", lambda *a, **kw: pytest.fail("constructed provider"))
    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: pytest.fail("constructed client"))
    result = _verify(path, plan.upper(), sha.upper())
    assert result["external_plan_checked"] and result["external_evidence_checked"]
    assert result["execution_source"] == "injected_transport" and result["verification_http_attempts"] == 0
    assert result["terminal_errors"] == {} and result["attempt_errors"] == {"LLM_INVALID_OUTPUT": 1}
    assert result["all_temporal_audits_passed"] and result["all_scenarios_completed"]
    assert [s["valid_opinions"] for s in result["scenarios"]] == [2, 2, 4]
    assert [s["safety_veto_applied"] for s in result["scenarios"]] == [False, False, True]
    assert [s["final_decision"] for s in result["scenarios"]] == [
        "READY_FOR_REVIEW", "NEED_MORE_INFORMATION", "DEFER_DECISION",
    ]
    assert result["suite_metrics"]["llm_calls"] == 14
    assert result["suite_metrics"]["prompt_tokens"] == 1552
    assert result["suite_metrics"]["completion_tokens"] == 594
    assert _verify(path, plan, sha) == result
    for field in ("expected_plan_sha256", "expected_evidence_sha256"):
        with pytest.raises(evidence.EvidenceError):
            replay.verify_smoke(path, **{field: "0" * 64})


def test_future_and_undated_records_are_absent_from_every_prompt_and_journal(record, monkeypatch):
    original = llm_benchmark.seed_cases
    mock = _smart_llm_transport()
    calls = []

    def extra_sources():
        cases = original()
        case = cases[0]
        data = case.model_dump(mode="json")
        data["timeline"][-1]["title"] = "hidden-future"
        data["timeline"][-1]["facts"]["future_field"] = "hidden-future"
        data["unplaced_records"] = [{
            "record_id": "UNDATED", "title": "hidden-undated", "facts": {"other": "hidden-undated"},
            "source": case.timeline[0].source, "source_record_id": "hidden-undated",
            "source_record_locator": "hidden-undated", "source_fields": {"other": "hidden-undated"},
        }]
        cases[0] = type(case).model_validate(data)
        return cases

    def respond(request):
        calls.append(request.content)
        return mock.handle_request(request)

    for module in (planning, evidence, llm_benchmark):
        monkeypatch.setattr(module, "seed_cases", extra_sources)
    path, plan, sha = record(transport=httpx.MockTransport(respond))
    assert _verify(path, plan, sha)["all_temporal_audits_passed"]
    audit = _of(_rows(path), "scenario")[0]["temporal_audit"]
    assert audit["original_unplaced_count"] == 1 and audit["excluded_future_event_count"] == 3
    assert len(calls) == 13
    for raw in [path.read_bytes(), *calls]:
        assert b"hidden-future" not in raw and b"hidden-undated" not in raw and b"future_field" not in raw


def test_replay_cli_is_read_only_and_does_not_endorse_an_injected_run(record, tmp_path):
    path, plan, sha = record()
    command = [sys.executable, "-B", "-I", "scripts/verify_g01_evidence.py", "--evidence", str(path)]
    before = path.stat().st_mtime_ns, path.read_bytes()
    bound = ["--expected-smoke-plan-sha256", plan, "--expected-evidence-sha256", sha]
    for args, code in [([], 0), (bound, 0), ([*bound, "--require-provider"], 3), (["--require-provider"], 2)]:
        result = subprocess.run(command + args, capture_output=True, text=True, timeout=30,
                                env={"PATH": os.environ.get("PATH", "")})
        assert result.returncode == code
        assert str(tmp_path) not in result.stderr + result.stdout
        if code != 2:
            assert json.loads(result.stdout)["external_evidence_checked"] is bool(args)
    assert before == (path.stat().st_mtime_ns, path.read_bytes())


@pytest.mark.parametrize("failure", ["network", "reject", "refuse", "truncated", "bad_json", "timeout",
                                     "dns", "private", "rate", "invalid_envelope", "thinking", "filtered"])
def test_record_terminal_errors_and_known_subtotals(record, roles, failure):
    mock = _smart_llm_transport()
    attempts = []

    def respond(request):
        attempts.append(1)
        if failure == "network":
            raise httpx.ConnectError("private exception", request=request)
        if failure == "timeout":
            raise httpx.ConnectTimeout("private exception", request=request)
        if failure in ("reject", "rate"):
            return httpx.Response(401 if failure == "reject" else 429, text="private server error")
        if failure == "invalid_envelope":
            return httpx.Response(200, text="private malformed")
        if failure == "thinking":
            if "thinking" in json.loads(request.content):
                return httpx.Response(400, text="private rejected")
            return mock.handle_request(request)
        message = {"content": "private malformed"}
        if failure == "refuse":
            message["refusal"] = "private text"
        reason = {"truncated": "length", "filtered": "content_filter"}.get(failure, "stop")
        return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": reason}],
                                         "usage": {"prompt_tokens": 7}})

    def resolver(host):
        if failure == "dns":
            raise OSError("private lookup")
        return ["127.0.0.1"] if failure == "private" else _public_resolver(host)

    settings = roles
    if failure == "thinking":
        settings = {name: RoleModel(r.config, "json_object", "disabled", 1) for name, r in roles.items()}
    path, plan, sha = record(transport=httpx.MockTransport(respond), resolver=resolver, settings=settings)
    result = _verify(path, plan, sha)
    assert "private " not in path.read_text()
    assert result["suite_metrics"]["llm_calls"] == len(attempts)
    assert result["suite_metrics"]["completion_tokens"] is None
    if failure in ("refuse", "truncated", "filtered", "bad_json"):
        assert result["suite_metrics"]["known_prompt_tokens"] == len(attempts) * 7
    if failure == "thinking":
        assert result["all_scenarios_completed"] and not result["terminal_errors"]
        assert result["attempt_errors"] == {"LLM_REQUEST_REJECTED": 13}
    else:
        assert not result["connection_passed"] and not result["all_scenarios_completed"]
        assert sum(result["terminal_errors"].values()) == 9
        assert all(s["status"] == "failed" for s in result["scenarios"])
        assert all(s["claim_agreement_rate"] is None for s in result["scenarios"])
        if failure in ("dns", "private"):
            assert not attempts and not result["attempt_errors"]


@pytest.mark.parametrize("fault", [
    "extra_field", "clinical_value", "claim_type", "future_ref", "summary", "wrong_model", "role", "phase",
    "input_hash", "call_count", "attempt_sequence", "error_code", "finish_reason", "wrong_count",
    "wrong_valid", "attempt_usage", "total_usage", "missing_usage", "coverage", "negative_time",
    "nested_time", "suite_time", "attempt_time", "veto", "stale_report", "stale_event", "audit",
    "opinion_digest", "source", "implementation", "plan_budget", "swap", "extra", "no_footer",
    "missing_request", "missing_result", "duplicate_key", "malformed", "truncated", "linked", "missing",
])
def test_cli_rejects_inconsistent_receipts_even_with_a_new_file_digest(
    record, fault, monkeypatch, tmp_path, capsys,
):
    path, _, _ = record(transport=_smart_llm_transport(fail_first_citation=True))
    rows = _rows(path)
    outcome = _of(rows, "outcome")[1]
    opinion = outcome["opinion"]
    first = _of(rows, "result")[1]
    call = _of(rows, "call")[1]
    scenario = _of(rows, "scenario")[0]
    suite = _of(rows, "suite")[0]
    header = _of(rows, "plan")[0]
    if fault == "extra_field":
        outcome["private-field"] = "private-value"
    elif fault == "clinical_value":
        opinion["claims"][0]["value"] = "private-value"
    elif fault == "claim_type":
        opinion["claims"][0]["value"] = True
    elif fault == "future_ref":
        opinion["evidence_ids"].append("E005:molecular_complete")
    elif fault == "summary":
        opinion["summary"] = "private-value"
    elif fault == "wrong_model":
        opinion["model_info"]["model"] = "private-model"
    elif fault == "role":
        call["agent_id"] = "surgery"
    elif fault == "phase":
        call["phase"] = "discussion"
    elif fault == "input_hash":
        call["structured_input_sha256"] = "f" * 64
    elif fault == "call_count":
        opinion["model_info"]["attempts"] = 1
    elif fault == "attempt_sequence":
        _of(rows, "request")[1]["number"] = False
    elif fault == "error_code":
        first["error_code"] = "LLM_NETWORK_ERROR"
    elif fault == "finish_reason":
        first["finish_reason"] = "private-marker"
    elif fault == "wrong_count":
        outcome["first_attempt_counts"]["first_attempt_candidate_citations"] += 1
    elif fault == "wrong_valid":
        outcome["first_attempt_counts"]["first_attempt_valid_claims"] = 9
    elif fault == "attempt_usage":
        first["completion_tokens"] = True
    elif fault == "total_usage":
        suite["suite_metrics"]["known_prompt_tokens"] -= 1
    elif fault == "missing_usage":
        first["completion_tokens"] = None
    elif fault == "coverage":
        suite["suite_metrics"]["prompt_usage_requests"] += 1
    elif fault == "negative_time":
        first["wall_clock_ms"] = -1
    elif fault == "nested_time":
        suite["scenarios"][0]["metrics"]["elapsed_ms"] = 100000
    elif fault == "suite_time":
        suite["suite_metrics"]["wall_clock_ms"] = 0
    elif fault == "attempt_time":
        first["wall_clock_ms"] = 100000
    elif fault == "veto":
        _of(rows, "scenario")[2]["consensus"]["safety_veto_applied"] = False
    elif fault == "stale_report":
        scenario["final_decision"] = "DEFER_DECISION"
    elif fault == "stale_event":
        scenario["events"].pop()
    elif fault == "audit":
        scenario["temporal_audit"]["passed"] = False
    elif fault == "opinion_digest":
        scenario["final_opinions"].reverse()
    elif fault == "source":
        header["execution_source"] = "provider_http"
    elif fault == "implementation":
        header["plan"]["implementation_sha256"].clear()
    elif fault == "plan_budget":
        header["plan"]["suite_max_output_tokens"] += 1
    elif fault == "swap":
        rows[2], rows[3] = rows[3], rows[2]
    elif fault == "extra":
        rows.append(rows[-1])
    elif fault == "no_footer":
        rows.pop()
    elif fault in ("missing_request", "missing_result"):
        rows.pop(2 if fault == "missing_request" else 3)
    header["plan_sha256"] = digest(header["plan"])
    raw = "".join(encoded(row) + "\n" for row in rows).encode()
    if fault == "duplicate_key":
        raw = raw.replace(b'{"data":', b'{"data":"private","data":', 1)
    elif fault == "malformed":
        raw = b'{"private":Infinity}\n'
    elif fault == "truncated":
        raw = raw[:-1]
    path.write_bytes(raw)
    if fault == "linked":
        path.symlink_to(path.rename(tmp_path / "private-target"))
    if fault == "missing":
        path.unlink()
    sha = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(sys, "argv", ["verify", "--evidence", str(path), "--expected-evidence-sha256", sha,
                                      "--expected-smoke-plan-sha256", header["plan_sha256"]])
    with pytest.raises(SystemExit) as exc:
        verify.main()
    assert exc.value.code == 2
    out, err = capsys.readouterr()
    assert not out and err
    for secret in ("private", "LUNG-SYN", "E005", str(tmp_path), "Traceback", "READY_FOR_REVIEW"):
        assert secret not in err


@pytest.mark.parametrize("response", ["normal", "recovered", "failed"])
def test_free_text_is_omitted_and_boolean_usage_stays_unknown(record, response):
    upstream = _smart_llm_transport()
    seen = []

    def handle(request):
        messages = json.loads(request.content)["messages"]
        if len(messages) == 1:
            return upstream.handle_request(request)
        seen.append(1)
        if response == "failed" or (response == "recovered" and len(seen) == 1):
            return httpx.Response(500, text="private server error")
        data = upstream.handle_request(request).json()
        message = data["choices"][0]["message"]
        message["reasoning_content"] = "private reasoning"
        raw = json.loads(message["content"])
        raw["summary"] = "private summary"
        raw["missing_information"] = ["private arbitrary field"]
        message["content"] = json.dumps(raw)
        data["usage"]["completion_tokens"] = True
        return httpx.Response(200, json=data)

    path, plan, sha = record(transport=httpx.MockTransport(handle))
    result = _verify(path, plan, sha)
    assert "private" not in path.read_text()
    assert result["suite_metrics"]["completion_tokens"] is None
    assert result["suite_metrics"]["known_completion_tokens"] == 4
    if response != "failed":
        assert result["scenarios"][0]["final_decision"] == "NEED_MORE_INFORMATION"


def test_every_interrupted_prefix_is_accounted_without_inferring_a_suite_total(record, monkeypatch, capsys):
    path, plan, _ = record(transport=_smart_llm_transport(fail_first_citation=True))
    lines = path.read_bytes().splitlines(keepends=True)
    rows = _rows(path)
    for end in range(1, len(lines)):
        prefix = b"".join(lines[:end])
        path.write_bytes(prefix)
        with pytest.raises(evidence.EvidenceError):
            replay.verify_smoke(path)
        observed = replay.verify_smoke(path, expected_plan_sha256=plan, inspect_incomplete=True)
        assert not observed["journal_complete"] and observed["suite_metrics"] is None
        assert observed["scenarios_replayed"] == len(_of(rows[:end], "scenario"))
        attempts = _of(rows[:end], "request")
        results = _of(rows[:end], "result")
        assert observed["reservations_observed"] == len(attempts)
        assert observed["results_observed"] == len(results)
        assert observed["reservations_without_result"] == len(attempts) - len(results)
        assert observed["known_usage"]["known_prompt_tokens"] == sum(r["prompt_tokens"] for r in results)
        assert path.read_bytes() == prefix
    monkeypatch.setattr(sys, "argv", ["verify", "--evidence", str(path), "--inspect-incomplete"])
    assert verify.main() == 3
    assert not json.loads(capsys.readouterr().out)["journal_complete"]
    path.write_bytes(b"".join(lines)[:-4])
    with pytest.raises(SystemExit) as exc:
        verify.main()
    assert exc.value.code == 2
    path.write_bytes(b"".join(lines[:2] + lines[3:5]))
    with pytest.raises(SystemExit) as exc:
        verify.main()
    assert exc.value.code == 2


def test_raw_candidate_counts_can_differ_from_valid_normalized_opinions(record):
    upstream = _smart_llm_transport()

    def handle(request):
        reply = upstream.handle_request(request).json()
        msg = reply["choices"][0]["message"]
        data = json.loads(msg["content"])
        if "claims" in data:
            data["evidence_ids"] = [" " + s for s in data["evidence_ids"]]
            data["claims"][0]["evidence_id"] = " " + data["claims"][0]["evidence_id"]
            msg["content"] = json.dumps(data)
        return httpx.Response(200, json=reply)

    path, plan, sha = record(transport=httpx.MockTransport(handle))
    assert _verify(path, plan, sha)["all_scenarios_completed"]
    counts = _of(_rows(path), "suite")[0]["compatibility"]["validation_totals"]
    assert counts["first_attempt_valid"] == 12
    assert counts["first_attempt_valid_citations"] == counts["first_attempt_valid_claims"] == 0


@pytest.mark.parametrize("fault,code,calls,retries", [("none", 0, 13, 0), ("retry", 0, 14, 1),
                                                   ("unavailable", 3, 14, 1)])
def test_rehearsal_end_to_end_and_independent_report_replay(tmp_path, monkeypatch, capsys, fault, code, calls, retries):
    directory = tmp_path / "private"
    monkeypatch.setattr(sys, "argv", ["rehearse", "--fault", fault, "--output-dir", str(directory)])
    assert rehearsal.main() == code
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["synthetic_rehearsal"] and receipt["provider_requests_sent"] == 0
    assert receipt["suite_metrics"]["llm_calls"] == calls
    assert receipt["suite_metrics"]["retry_count"] == retries
    assert receipt["suite_metrics"]["prompt_tokens"] is None
    assert receipt["suite_metrics"]["completion_tokens"] is None
    assert set(p.name for p in directory.iterdir()) == {evidence.REPORT, evidence.JOURNAL}
    report = directory / evidence.REPORT
    path = directory / evidence.JOURNAL
    assert "offline-fixture" not in report.read_text() + path.read_text()
    assert receipt["report_checked"] and hashlib.sha256(report.read_bytes()).hexdigest() == receipt["report_sha256"]
    assert json.loads(report.read_bytes()) == _of(_rows(path), "suite")[0]
    assert json.loads(report.read_bytes())["evidence"]["injected_fault"] == fault
    assert sum(s["workflow_events"] for s in receipt["scenarios"]) == 116
    first = receipt["scenarios"][0]
    if fault == "unavailable":
        assert first["claim_agreement_rate"] is None and first["safety_veto_applied"]
        assert first["status"] == "incomplete" and first["valid_opinions"] == 1
    else:
        assert first["matched_claim_pairs"] == first["comparable_claim_pairs"] == 5
        assert first["historical_trajectory_matched_claim_pairs"] == 7
        assert first["historical_trajectory_comparable_claim_pairs"] == 11
    args = ["verify", "--evidence", str(path), "--report", str(report),
            "--expected-smoke-plan-sha256", receipt["plan_sha256"], "--expected-evidence-sha256",
            receipt["evidence_sha256"]]
    monkeypatch.setattr(sys, "argv", args)
    assert verify.main() == code
    assert json.loads(capsys.readouterr().out)["injected_fault"] == fault
    monkeypatch.setattr(sys, "argv", [*args, "--require-provider"])
    assert verify.main() == 3


@pytest.mark.parametrize("fault", ["missing", "extra_byte", "different_run", "linked", "mixed_directory"])
def test_report_must_match_the_exact_journal_bytes(record, tmp_path, monkeypatch, capsys, fault):
    path, plan, sha = record()
    report = path.with_name(evidence.REPORT)
    if fault == "mixed_directory":
        monkeypatch.setattr(sys, "argv", ["run", "--mode", "smoke", "--output-dir", str(path.parent)])
        monkeypatch.setattr(cli, "run_g01_smoke_suite", lambda *a, **k: pytest.fail("overwrote recorded report"))
        before = report.read_bytes()
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2 and report.read_bytes() == before
        assert "已有 G01" in capsys.readouterr().err
        return
    if fault == "missing":
        report.unlink()
    elif fault == "extra_byte":
        report.write_bytes(report.read_bytes() + b"\n")
    elif fault == "different_run":
        other, _, _ = record(name="different", transport=_smart_llm_transport(fail_first_citation=True))
        report.write_bytes(other.with_name(evidence.REPORT).read_bytes())
    else:
        report.symlink_to(report.rename(tmp_path / "private-original"))
    with pytest.raises(evidence.EvidenceError):
        replay.verify_smoke(path, report=report)
    assert not _verify(path, plan, sha)["report_checked"]
