"""Offline G05 draw → checkpoint → archive → reviewed nine-file pack."""

from contextlib import closing
import json
import sqlite3
import sys

import httpx
import pytest

from mdt_demo.research.blind_csv import BLANK_COLUMNS, build_blind_adjudication_bundle
from mdt_demo.research.experiments import digest
from mdt_demo.research.llm_checkpoint import CHECKPOINT, RESULTS, TrajectoryCheckpoint
from mdt_demo.research.pilot_planning import build_pilot_plan
from mdt_demo.research.provider import RunLLM
from scripts import run_llm_benchmark as benchmark
from scripts.build_repro_pack import build_repro_pack
from scripts.plan_formal_experiment import publish_plan
from scripts.replay_pilot_pack import replay_pack
from test_pilot_run_selection import pilot_release
from test_research_plan_milestones import _public_resolver, _smart_llm_transport
from test_review_replay import _sha, _write_csv


def _checkpoint(directory):
    uri = (directory / CHECKPOINT).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        plan, budget = db.execute("SELECT plan, budget FROM manifest").fetchone()
        used, = db.execute("SELECT count(*) FROM requests").fetchone()
    return json.loads(plan), budget, used


@pytest.fixture
def selected_batch(pilot_release, tmp_path, monkeypatch, request, capsys):
    release = pilot_release
    output = tmp_path / "batch"
    requests = 0
    upstream = _smart_llm_transport()
    mixed = getattr(request, "param", None) == "failures"

    def respond(request):
        nonlocal requests
        requests += 1
        if mixed:
            context = json.loads(json.loads(request.content)["messages"][1]["content"])
            if requests == 1:
                return httpx.Response(500, json={"error": "private-network-detail"})
            if (context["run_id"] == "llm_B3" or
                    (context["run_id"] == "llm_A3" and context["agent_id"] == "oncology")):
                return httpx.Response(401, json={"error": "private-auth-detail"})
        return upstream.handle_request(request)

    monkeypatch.setenv("MDT_LLM_API_KEY", "offline-selection-fixture")
    monkeypatch.setattr(benchmark, "RunLLM", lambda config, **kwargs: RunLLM(
        config, resolver=_public_resolver, transport=httpx.MockTransport(respond), **kwargs))

    cap = 1148 if len(release["ids"]) == 28 else 400

    def run(*extra, limit=cap, args=release["args"]):
        monkeypatch.setattr(sys, "argv", [
            "benchmark", *args, "--base-url", "https://fixture.example.com/v1", "--model", "fixture",
            "--sleep-seconds", "0", "--output-dir", str(output), "--max-requests", str(limit), *extra,
        ])
        return benchmark.main()

    assert run("--check-selection") == 0
    release["preflight"] = json.loads(capsys.readouterr().out)
    assert not output.exists()
    interrupted = getattr(request, "param", None) == "interrupted"
    if interrupted:
        # Kill the process after the first HTTP request but before it can persist any receipt.
        def crash_before_receipt(*args):
            raise SystemExit(87)
        with monkeypatch.context() as crash:
            crash.setattr(TrajectoryCheckpoint, "after_request", crash_before_receipt)
            with pytest.raises(SystemExit) as exc:
                run()
            assert exc.value.code == 87 and requests == 1
    assert run("--max-trajectories", "1", *(["--resume", "--retry-failed"] if interrupted else [])) == 3
    plan, budget, used = _checkpoint(output)
    assert budget == cap and 0 < used == requests < budget
    assert not (output / RESULTS).exists()
    binding = plan["dataset"]["dev_selection"]
    assert digest(binding) == release["preflight"]["run_binding_sha256"]
    assert binding["request_limit"] == budget and binding["scope_sha256"] == _sha(release["scope"])
    for key in ("selection_sha256", "design_sha256", "selected_scenario_manifest_sha256"):
        assert binding[key] == release[key]
    assert plan["dataset"]["scenario_filter"] == release["ids"]
    assert [s["scenario_id"] for s in plan["scenarios"]] == release["ids"]
    assert all(s["split"] == "dev" for s in plan["scenarios"])
    monkeypatch.setattr(benchmark, "public_dns_routing", lambda *a: pytest.fail("mismatch reached DNS"))
    for changed in (cap - 1, cap + 1):
        with pytest.raises(SystemExit) as exc:
            run("--resume", "--public-dns", limit=changed)
        assert exc.value.code == 2
        assert _checkpoint(output) == (plan, budget, used)
        assert requests == used
    # A different external commitment is still a different run, even with identical IDs.
    other = tmp_path / "alternate-release"
    other.mkdir()
    changed = other / "selection.json"
    changed.write_bytes(release["selection"].read_bytes() + b"\n")
    args = release["args"].copy()
    args[args.index("--selection") + 1] = str(changed)
    args[args.index("--expected-selection-sha256") + 1] = _sha(changed)
    with pytest.raises(SystemExit) as exc:
        run("--resume", "--public-dns", args=args)
    assert exc.value.code == 2 and requests == used
    assert _checkpoint(output) == (plan, budget, used)
    assert run("--resume", "--expected-run-binding-sha256", release["preflight"]["run_binding_sha256"]) == int(mixed)
    assert _checkpoint(output) == (plan, budget, requests)
    path = output / RESULTS
    archive = json.loads(path.read_bytes())
    assert archive["dataset"] == plan["dataset"] and archive["plan_sha256"] == digest(plan)
    assert archive["max_requests"] == budget and archive["suite_metrics"]["llm_calls"] == requests <= budget
    assert list(archive["matrices"]) == release["ids"]
    assert len(archive["attempt_history"]) == release["request_bounds"]["planned_trajectories"] + int(interrupted)
    assert "offline-selection-fixture" not in path.read_text()
    options = dict(scope_manifest=release["scope"], selection_path=release["selection"],
                   expected_selection_sha256=release["selection_sha256"])
    return path, options


@pytest.fixture
def selected_pack(selected_batch, pilot_release, tmp_path):
    path, options = selected_batch
    tasks = pilot_release["directory"] / "dev_tasks.jsonl"
    raters = [tmp_path / "a.csv", tmp_path / "b.csv"]
    for i, target in enumerate(raters):
        _write_csv(target, BLANK_COLUMNS, [
            {"scenario_id": row["scenario_id"], "input_sha256": row["input_sha256"],
             "annotator_id": f"synthetic_reader_{i}", "rationale": "synthetic_reason",
             "expected_decision": "NEED_MORE_INFORMATION", "required_agents": "surgery"}
            for row in map(json.loads, tasks.read_bytes().splitlines())
        ])
    review = tmp_path / "review"
    assert build_blind_adjudication_bundle(tasks, raters, review)["gold_emitted"]
    consensus = review / "adjudication.jsonl"
    plan = build_pilot_plan(
        pilot_release["cohort"], [path], **options, annotations_path=consensus, review_tasks_path=tasks,
        rater_csvs=raters, expected_report_sha256=_sha(review / "agreement_report.json"),
        expected_run_binding_sha256=pilot_release["preflight"]["run_binding_sha256"],
    )
    assert plan["dev_selection"]["request_limit"] == pilot_release["preflight"]["request_limit"]
    assert plan["dev_selection"]["selection_sha256"] == pilot_release["selection_sha256"]
    assert plan["test_scenarios_evaluated"] == 0 and plan["unseal_gate"]["status"] == "locked"
    assert plan["family_count"] == plan["annotated_scenarios"] == len(pilot_release["ids"])
    assert "private-family-" not in json.dumps(plan)
    report = tmp_path / "report"
    publish_plan(report, plan)
    assert pilot_release["preflight"]["run_binding_sha256"] in (report / "pilot_report.md").read_text()
    pack = tmp_path / "score"
    build_repro_pack(output_dir=pack, llm_archive=path, annotations_path=consensus,
                     pilot_plan_path=report / "pilot_plan.json", full_repro_pack=True)
    return pack, plan


@pytest.mark.parametrize("pilot_release", ["uniform", "equal-family"], indirect=True)
def test_selection_survives_resume_review_and_detached_replay(selected_pack, pilot_release):
    pack, plan = selected_pack
    preflight = pilot_release["preflight"]
    replay = replay_pack(pack, _sha(pack / "reproduce.md"),
                         expected_selection_sha256=pilot_release["selection_sha256"],
                         expected_run_binding_sha256=preflight["run_binding_sha256"])
    assert replay["passed"] and replay["scenario_count"] == replay["family_count"] == 8
    assert replay["pilot_plan_sha256"] == plan["unseal_gate"]["pilot_plan_sha256"]
    assert replay["external_selection_checked"] and replay["external_run_binding_checked"]
    for k, value in replay["dev_selection"].items():
        assert value == preflight[k]
    for k, value in replay["dev_run_usage"].items():
        assert value == (400 - plan["cumulative_usage"]["llm_calls"] if k == "request_slots_remaining" else plan[k])
    assert replay["dev_run_usage"]["latest_trajectory_count"] == 48
    assert "private-family-" not in json.dumps(replay)


def test_bound_archive_cannot_discard_selection_or_change_its_scope_and_limit(selected_batch, pilot_release, tmp_path):
    path, options = selected_batch
    cohort = pilot_release["cohort"]
    with pytest.raises(ValueError):
        build_pilot_plan(cohort, [path], scope_manifest=pilot_release["scope"])
    with pytest.raises(ValueError, match="运行前摘要"):
        build_pilot_plan(cohort, [path], **options, expected_run_binding_sha256="0" * 64)

    # Refresh the ordinary plan checksum so the detached binding must catch the change.
    def write_variant(archive, name="changed.json"):
        result_fields = {"plan_sha256", "batch_status", "scenario_count", "suite_metrics", "max_requests",
                         "attempt_history", "checkpoint", "matrices"}
        archive["plan_sha256"] = digest({k: v for k, v in archive.items() if k not in result_fields})
        target = tmp_path / name
        target.write_text(json.dumps(archive))
        return target

    original = path.read_bytes()
    legacy = json.loads(original)
    del legacy["dataset"]["dev_selection"]
    old_path = write_variant(legacy, "legacy.json")
    with pytest.raises(ValueError, match="运行前摘要"):
        build_pilot_plan(cohort, [old_path], **options,
                         expected_run_binding_sha256=pilot_release["preflight"]["run_binding_sha256"])
    for pair in ([old_path, path], [path, old_path]):
        with pytest.raises(ValueError):
            build_pilot_plan(cohort, pair, **options)

    for fault in ("selection_sha256", "design_sha256", "scope_sha256", "selected_scenario_manifest_sha256",
                  "request_limit", "max_requests", "scenario_filter", "scenarios", "repeat_index",
                  "transport_retries", "visible_event_count", "trigger_event_type", "blind_material_sha256"):
        changed = json.loads(original)
        dataset = changed["dataset"]
        if fault in ("visible_event_count", "trigger_event_type", "blind_material_sha256"):
            changed["scenarios"][0][fault] = "altered"
        elif fault.endswith("_sha256"):
            dataset["dev_selection"][fault] = "0" * 64
        elif fault == "request_limit":
            dataset["dev_selection"][fault] = 399
        elif fault == "max_requests":
            changed[fault] = 401
        elif fault == "scenario_filter":
            dataset[fault].reverse()
        elif fault == "scenarios":
            changed[fault].reverse()
        else:
            changed[fault] = 2
        with pytest.raises(ValueError):
            build_pilot_plan(cohort, [write_variant(changed)], **options)


def test_exhausted_selection_budget_never_refreshes_on_resume(pilot_release, tmp_path, monkeypatch, capsys):
    output = tmp_path / "capped"
    requests = 0
    upstream = _smart_llm_transport()

    def respond(request):
        nonlocal requests
        requests += 1
        return upstream.handle_request(request)

    monkeypatch.setenv("MDT_LLM_API_KEY", "offline-selection-fixture")
    monkeypatch.setattr(benchmark, "RunLLM", lambda config, **kw: RunLLM(
        config, resolver=_public_resolver, transport=httpx.MockTransport(respond), **kw))
    args = ["benchmark", *pilot_release["args"], "--max-requests", "1", "--output-dir", str(output),
            "--base-url", "https://fixture.example.com/v1", "--model", "fixture", "--sleep-seconds", "0"]
    for flags in ([], ["--resume"], ["--resume", "--retry-failed"]):
        monkeypatch.setattr(sys, "argv", args + flags)
        assert benchmark.main() == 3
        assert requests == 1 and _checkpoint(output)[1:] == (1, 1)
        assert not (output / RESULTS).exists()
        status = json.loads((output / "llm_batch_status.json").read_bytes())
        assert status["pause_reason"] == "request_budget"
        assert "调整总请求上限" not in capsys.readouterr().out

    # The cap is duplicated in the logical plan and the mutable checkpoint ledger.
    with closing(sqlite3.connect(output / CHECKPOINT)) as db, db:
        db.execute("UPDATE manifest SET budget = 2")
    monkeypatch.setattr(benchmark, "RunLLM", lambda *a, **k: pytest.fail("provider reached"))
    monkeypatch.setattr(sys, "argv", args + ["--resume"])
    with pytest.raises(SystemExit) as exc:
        benchmark.main()
    assert exc.value.code == 2 and _checkpoint(output)[1:] == (2, 1)
