"""Synthetic ACRIN adapter fixtures. All provider calls use an in-process transport."""

from datetime import date
import json
import sys
from unittest.mock import Mock

import pytest

from mdt_demo.api_schemas import APIError
from mdt_demo.research import llm_benchmark as llm
from mdt_demo.research.acrin_timing import SOURCE, registration_event, require_visible_registration
from mdt_demo.research.engine import _review_input, freeze_context
from mdt_demo.research.provider import RunLLM
from mdt_demo.research.schemas import ResearchCase, RunRequest
from mdt_demo.research.seeds import seed_cases
from mdt_demo.research.service import ResearchService
from scripts import run_llm_benchmark as benchmark
from test_research_plan_milestones import _public_resolver, _smart_llm_transport


REGISTER = "A0_00002_register"


@pytest.fixture
def adapter_case():
    # Reproduce the adapter's origin, file set and line mapping without reading any cohort.
    data = seed_cases()[0].model_dump(mode="json")
    data.update(case_id="TEST-MIXED", case_kind="mixed")
    data["provenance"].append({
        "source_name": SOURCE, "synthetic": False, "license": "test fixture",
        "dataset_version": "ACRIN 6668 v2 / clinical file set 2",
    })
    day = data["timeline"][1]["occurred_at"]
    data["timeline"].append({**data["timeline"][1], "event_id": "000_same_day"})
    data["timeline"].append({
        "event_id": REGISTER, "occurred_at": day, "title": "Fixture registration",
        "event_type": "observation", "source": SOURCE, "source_record_id": "A0_00002",
        "source_record_locator": "file-set-2!A0.csv:line=2", "confidence": "source_record",
        "source_fields": {"offset_days": "A0e17d"}, "synthetic_extension": False,
        "facts": {"offset_days": (date.fromisoformat(day) - date(1960, 1, 1)).days},
    })
    return ResearchCase.model_validate(data)


def test_visibility_follows_frozen_event_order_and_provenance_not_case_name(adapter_case):
    assert registration_event(adapter_case).event_id == REGISTER
    for trigger in ("E001", "000_same_day"):
        with pytest.raises(ValueError, match="尚不可见入组登记"):
            require_visible_registration(adapter_case, trigger)
    for trigger in (REGISTER, "E002", "E003"):
        require_visible_registration(adapter_case, trigger)
    other = seed_cases()[0].model_copy(update={"case_id": "ACRIN-6668-TEST"})
    assert registration_event(other) is None
    require_visible_registration(other, "E001")


@pytest.mark.parametrize("patch", [
    {"source_record_id": "A0_00003"}, {"source_record_locator": "file-set-2!A0.csv:line=3"},
    {"source_record_locator": "file-set-1!A0.csv:line=2"}, {"source_fields": {"offset_days": "wrong"}},
    {"event_id": "not_registration"}, {"confidence": "derived"}, {"event_type": "imaging"},
    {"synthetic_extension": True}, {"facts": {"offset_days": 0}}, {"facts": {"offset_days": True}},
    {"introduced_in_version": 2},
])
def test_unverifiable_registration_blocks_even_a_late_trigger(adapter_case, patch):
    data = adapter_case.model_dump(mode="json")
    data["version"] = 2
    next(event for event in data["timeline"] if event["event_id"] == REGISTER).update(patch)
    with pytest.raises(ValueError, match="入组登记"):
        require_visible_registration(ResearchCase.model_validate(data), "E006")


def test_missing_or_ambiguous_registration_is_not_accepted(adapter_case):
    reg = registration_event(adapter_case)
    missing = [e for e in adapter_case.timeline if e != reg]
    duplicate = reg.model_copy(update={"event_id": "A0_00003_register", "source_record_id": "A0_00003",
                                       "source_record_locator": "file-set-2!A0.csv:line=3"})
    for timeline in (missing, [*adapter_case.timeline, duplicate]):
        with pytest.raises(ValueError, match="唯一"):
            require_visible_registration(adapter_case.model_copy(update={"timeline": timeline}), "E006")


@pytest.mark.parametrize("mode", ["mock", "llm"])
def test_service_blocks_new_and_repeated_runs_before_side_effects(adapter_case, tmp_path, monkeypatch, mode):
    service = ResearchService(tmp_path, event_delay=0)
    try:
        payload = adapter_case.model_dump(mode="json")
        service.store.seed([payload])
        request = RunRequest(case_id=adapter_case.case_id, case_version=1, trigger_event_id="E001", mode=mode)
        old = {"run_id": "old", "created_at": "2026-01-01", "status": "completed"}
        service.store.create_run(old, request.model_dump(mode="json"), payload)
        generator = Mock(side_effect=AssertionError("unexpected model"))
        submit = Mock(side_effect=AssertionError("unexpected worker"))
        monkeypatch.setattr(service.settings, "make_generator", generator)
        monkeypatch.setattr(service._pool, "submit", submit)
        for run in (lambda: service.start(request), lambda: service.rerun("old")):
            with pytest.raises(APIError) as caught:
                run()
            assert (caught.value.status_code, caught.value.code) == (422, "REGISTRATION_NOT_VISIBLE")
        with pytest.raises(APIError) as caught:
            service.start(request.model_copy(update={"trigger_event_id": "unknown"}))
        assert caught.value.code == "EVENT_NOT_FOUND"
        assert service.runs() == [old]
        generator.assert_not_called()
        submit.assert_not_called()
    finally:
        service.close()


def test_service_accepts_registration_itself_and_freezes_report(adapter_case, tmp_path, monkeypatch):
    service = ResearchService(tmp_path, event_delay=0)
    try:
        service.store.seed([adapter_case.model_dump(mode="json")])
        monkeypatch.setattr(service._pool, "submit", lambda fn, *args: fn(*args))
        run = service.start(RunRequest(case_id=adapter_case.case_id, case_version=1, trigger_event_id=REGISTER))
        snapshot = service.report(run["run_id"])["case_snapshot"]
        assert snapshot["patient"] == adapter_case.patient.model_dump(mode="json")
        assert [e["event_id"] for e in snapshot["timeline"]] == ["E001", "000_same_day", REGISTER]
    finally:
        service.close()


def test_direct_matrix_blocks_before_provider_or_trajectory_runner(adapter_case):
    with pytest.raises(ValueError, match="尚不可见入组登记"):
        llm.evaluate_llm_ablation_matrix(adapter_case, "E001", lambda: pytest.fail("provider"),
                                         trajectory_runner=lambda *_: pytest.fail("trajectory"))


def test_cli_checks_entire_selection_before_dns_then_allows_filtered_batch(adapter_case, tmp_path, monkeypatch, capsys):
    source = tmp_path / "example.json"
    # A valid case sorts first, so checking only the first item would start work.
    source.write_text(json.dumps({"cases": [seed_cases()[0].model_dump(mode="json"),
                                            adapter_case.model_dump(mode="json")]}), encoding="utf-8")
    out = tmp_path / "results"
    args = ["benchmark", "--mode", "paired", "--source", "research_json", "--input", str(source),
            "--triggers", "all", "--base-url", "https://example.com/v1", "--model", "fixture",
            "--output-dir", str(out), "--sleep-seconds", "0"]
    monkeypatch.setenv("MDT_LLM_API_KEY", "offline-example")
    monkeypatch.setattr(benchmark, "public_dns_routing", lambda *_: pytest.fail("DNS"))
    monkeypatch.setattr(benchmark, "RunLLM", lambda *_, **kw: pytest.fail("provider"))
    monkeypatch.setattr(sys, "argv", [*args, "--public-dns"])
    with pytest.raises(SystemExit) as caught:
        benchmark.main()
    assert caught.value.code == 2 and "尚不可见入组登记" in capsys.readouterr().err
    assert not out.exists()

    monkeypatch.setattr(benchmark, "RunLLM", lambda cfg, **kw: RunLLM(
        cfg, resolver=_public_resolver, transport=_smart_llm_transport(), **kw))
    sid = f"{adapter_case.case_id}:v1:E003"
    monkeypatch.setattr(sys, "argv", [*args, "--scenario-id", sid])
    assert benchmark.main() == 0
    result = json.loads((out / "llm_paired_results.json").read_bytes())
    assert result["dataset"]["selected_scenario_count"] == 1
    assert list(result["matrices"]) == [sid]
    traces = result["matrices"][sid]["trajectories"]
    assert all(trace["temporal_audit_passed"] for trace in traces.values())
    assert all("patient" not in call["input"] for trace in traces.values() for call in trace["model_calls"])
    # A1 intentionally omits even visible history, so registration is checked on the source.
    assert [event["event_id"] for event in traces["A1"]["model_calls"][0]["input"]["events"]] == ["E003"]


@pytest.mark.parametrize("hints", ["on", "off"])
def test_extra_top_level_fields_are_rejected_before_projection_and_in_audit(adapter_case, hints):
    context = _review_input(freeze_context(adapter_case, "E003"))
    context.update(prior_opinion=None, peer_opinions=[], conflicts=[])
    assert llm._model_context_matches_source(adapter_case, "E003", llm._prompt_context(context, hints))
    for key in ("patient", "age", "sex", "unplaced_records", "title", "extra"):
        contaminated = {**context, key: "forbidden"}
        with pytest.raises(ValueError, match="截点外字段"):
            llm._prompt_context(contaminated, hints)
        assert not llm._model_context_matches_source(adapter_case, "E003", contaminated)
