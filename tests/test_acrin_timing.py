"""Check registration timing against the original, public 12-case sample."""

from collections import Counter
import json
from pathlib import Path
import sys

import httpx
import pytest

from mdt_demo.research.acrin_timing import registration_event, require_visible_registration
from mdt_demo.research.blind_review import material_from_frozen
from mdt_demo.research.datasets import prepare_import
from mdt_demo.research.engine import _review_input, evidence_registry, freeze_context
from mdt_demo.research.provider import RunLLM
from mdt_demo.research.schemas import ResearchCase
from mdt_demo.research.temporal_audit import audit_temporal_boundary
from mdt_demo.research.workbench_audit import audit_workbench_report
from scripts import run_llm_benchmark as benchmark
from test_research_plan_milestones import _public_resolver, _smart_llm_transport


SAMPLE = Path(__file__).resolve().parents[1] / "data/acrin_6668/local_sample.json"
SCAN, REGISTER, FIRST, READ = "IM_00004_1_scan", "A0_00003_register", "T1_00003_first", "IM_00004_2_read"


@pytest.fixture(scope="module")
def cases():
    sample = prepare_import("research_json", SAMPLE.read_bytes(), max_cases=12).cases
    return {row["case_id"]: ResearchCase.model_validate(row) for row in sample}


def test_registration_visibility_and_demographic_isolation_across_public_sample(cases):
    counts = Counter()
    for case in cases.values():
        registration = registration_event(case)
        for event in case.timeline:
            delta = (event.occurred_at - registration.occurred_at).days
            counts["before" if delta < 0 else "after" if delta > 0 else "same"] += 1
            frozen = freeze_context(case, event.event_id)
            if delta < 0:
                with pytest.raises(ValueError, match="尚不可见"):
                    require_visible_registration(case, event.event_id)
            else:
                require_visible_registration(case, event.event_id)
            # This sample has no same-day event ordered ahead of the A0 record.
            for projection in (_review_input(frozen), material_from_frozen(frozen)):
                assert (registration.event_id in {e["event_id"] for e in projection["events"]}) == (delta >= 0)
                assert not ({"patient", "age", "sex", "unplaced_records"} & projection.keys())
    assert len(cases) == 12
    assert counts == {"before": 14, "same": 14, "after": 93}


def _legacy_projection(case, trigger):
    # Reconstruct only the fields inspected by the auditor, in memory. No run is created.
    frozen = freeze_context(case, trigger)
    return {
        "run_id": "legacy", "case_id": case.case_id, "case_version": case.version,
        "trigger_event_id": trigger, "case_snapshot": frozen.model_dump(mode="json"),
        "initial_opinions": [], "final_opinions": [], "discussion_records": [],
        "evidence_registry": evidence_registry(frozen),
    }


def test_recheck_of_sample_projections_retains_structural_audit_and_flags_early_snapshots(cases):
    counts = Counter()
    for case in cases.values():
        registered = next(e.occurred_at for e in case.timeline if e.event_id.endswith("_register"))
        for event in case.timeline:
            report = _legacy_projection(case, event.event_id)
            base = audit_temporal_boundary(case, report)
            result = audit_workbench_report(case, report, run_id="legacy", trigger_event_id=event.event_id)
            assert base["passed"] and base["checks"] == result["checks"][:-1]
            assert result["audit_version"] == base["audit_version"] + "+acrin-registration-v1"
            check = result["checks"][-1]
            assert check["code"] == "acrin_registration_snapshot"
            assert result["passed"] == (event.occurred_at >= registered) == (check["status"] == "passed")
            counts[check["status"]] += 1
    assert counts == {"failed": 14, "passed": 107}


def test_recheck_keeps_existing_failures_and_does_not_echo_bad_patient_fields(cases):
    case = cases["ACRIN-6668-004"]
    report = _legacy_projection(case, READ)
    report["case_snapshot"]["patient"]["sex"] = "UNTRUSTED_STRING"
    report["evidence_registry"].pop()
    result = audit_workbench_report(case, report, run_id="legacy", trigger_event_id=READ)
    assert result["passed"] is False and result["leaked_count"] == len(result["leaked_items"]) == 2
    assert {i["check_code"] for i in result["leaked_items"]} == {
        "evidence_registry_boundary", "acrin_registration_snapshot",
    }
    assert "UNTRUSTED_STRING" not in json.dumps(result)


def test_independent_cutoff_still_rejects_registration_if_freezer_returns_future_events(cases, monkeypatch):
    case = cases["ACRIN-6668-004"]
    report = _legacy_projection(case, SCAN)
    monkeypatch.setattr("mdt_demo.research.workbench_audit.freeze_context", lambda *_: case)
    result = audit_workbench_report(case, report, run_id="legacy", trigger_event_id=SCAN)
    assert not result["passed"] and "尚不可见" in result["checks"][-1]["message"]


@pytest.mark.parametrize("corruption", ["boolean_day", "shifted_day", "unknown_version", "source_case"])
def test_registration_rejects_contradictory_adapter_metadata(cases, corruption):
    raw = cases["ACRIN-6668-004"].model_dump(mode="json")
    registration = next(row for row in raw["timeline"] if row["event_id"] == REGISTER)
    if corruption == "boolean_day":
        assert registration["facts"]["offset_days"] == 0
        registration["facts"]["offset_days"] = False
    elif corruption == "shifted_day":
        # The two normalized dates still agree, but the adapter's source timestamp does not.
        scan = next(row for row in raw["timeline"] if row["event_id"] == SCAN)
        registration["occurred_at"] = scan["occurred_at"]
        registration["facts"]["offset_days"] = scan["facts"]["offset_days"]
    elif corruption == "unknown_version":
        raw["provenance"][0]["dataset_version"] = "ACRIN 6668 v2 / clinical file set 3"
    elif corruption == "source_case":
        raw["provenance"][0]["source_name"] = raw["provenance"][0]["source_name"].upper()
        for event in raw["timeline"]:
            event["source"] = event["source"].upper()
    with pytest.raises(ValueError, match="ACRIN"):
        require_visible_registration(ResearchCase.model_validate(raw), READ)


def test_same_day_cli_frozen_snapshot_and_mock_wire_match_sample(cases, tmp_path, monkeypatch):
    case = cases["ACRIN-6668-004"]
    sid = f"{case.case_id}:v1:{FIRST}"
    wire = []
    transport = _smart_llm_transport()

    def handle(request):
        wire.append(json.loads(json.loads(request.content)["messages"][1]["content"]))
        return transport.handle_request(request)

    monkeypatch.setenv("MDT_LLM_API_KEY", "offline-only")
    monkeypatch.setattr(sys, "argv", [
        "benchmark", "--mode", "paired", "--source", "research_json", "--input", str(SAMPLE),
        "--max-cases", "12", "--triggers", "all", "--base-url", "https://example.com/v1",
        "--model", "mock", "--sleep-seconds", "0", "--output-dir", str(tmp_path), "--scenario-id", sid,
    ])
    monkeypatch.setattr(benchmark, "RunLLM", lambda cfg, **kwargs: RunLLM(
        cfg, resolver=_public_resolver, transport=httpx.MockTransport(handle), **kwargs))
    assert benchmark.main() == 0
    results = json.loads((tmp_path / "llm_paired_results.json").read_bytes())
    assert list(results["matrices"]) == [sid]
    matrix = results["matrices"][sid]
    assert matrix["frozen_case"] == freeze_context(case, FIRST).model_dump(mode="json")
    audited = []
    for method in matrix["trajectory_execution_order"]:
        trace = matrix["trajectories"][method]
        assert trace["status"] == "completed" and trace["temporal_audit_passed"]
        for call in trace["model_calls"]:
            audited.append(call["input"])
            assert not ({"patient", "age", "sex", "unplaced_records"} & call["input"].keys())
            assert [e["event_id"] for e in call["input"]["events"]] == (
                [FIRST] if method == "A1" else [SCAN, REGISTER, FIRST]
            )
    assert wire and wire == audited
