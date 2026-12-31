"""Read-only workbench re-audit of SQLite reports created before the A0 guard."""

from contextlib import closing
import sqlite3

from fastapi.testclient import TestClient
import pytest

from mdt_demo.api import create_app
from mdt_demo.research.engine import evidence_registry, freeze_context, route_case
from mdt_demo.research.schemas import Report, ResearchCase, RunRequest
from mdt_demo.research.temporal_audit import audit_temporal_boundary
from test_acrin_benchmark_timing import REGISTER, adapter_case
from test_research_api import finish, start


CODE = "acrin_registration_snapshot"
LEGACY = "run_historical"


def _save_legacy(service, case, trigger, defect):
    # Assemble the former report shape directly in this test's disposable database.
    # Never start a run at a cutoff rejected by the workbench.
    req = RunRequest(case_id=case.case_id, case_version=case.version, trigger_event_id=trigger)
    frozen = freeze_context(case, trigger)
    report = Report(
        run_id=LEGACY, **req.model_dump(), case_snapshot=frozen, routing=route_case(frozen, trigger),
        evidence_registry=evidence_registry(frozen), initial_opinions=[], final_opinions=[],
        conflicts=[], unresolved_conflicts=[], discussion_records=[], discussion_rounds=0,
        safety={"decision": "DEFER_DECISION", "status": "blocked", "checks": [],
                "missing_information": [], "warnings": []},
        final_decision="DEFER_DECISION", status="incomplete", metrics={},
    ).model_dump(mode="json")
    if defect == "missing_patient":
        del report["case_snapshot"]["patient"]
    elif defect == "age_type":
        patient = report["case_snapshot"]["patient"]
        patient["age"] = float(patient["age"])
    assert audit_temporal_boundary(case, report)["passed"]
    if defect == "relabelled":
        report["trigger_event_id"] = REGISTER
    source = case.model_dump(mode="json")
    payload = req.model_dump(mode="json")
    service.store.seed([source])
    service.store.create_run({
        **payload, "run_id": LEGACY, "created_at": "2026-01-01T00:00:00Z", "status": "running",
        "cancel_requested": False, "last_seq": 0, "report_ready": False,
    }, payload, source)
    service.store.complete(LEGACY, report, service._update)
    return report


def _stored_rows(path):
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        return (db.execute("SELECT * FROM runs ORDER BY run_id").fetchall(),
                db.execute("SELECT * FROM audit_events ORDER BY run_id, seq").fetchall())


def _get_audit(client, run_id):
    response = client.get(f"/api/v2/runs/{run_id}/temporal-audit")
    assert response.status_code == 200
    result = response.json()["data"]
    assert result == client.app.state.research.temporal_audit_run(run_id)
    return result


@pytest.mark.parametrize("defect", ["before", "before_same_day", "unverifiable", "missing_patient", "age_type"])
def test_historical_registration_failure_is_repeatable_and_never_repairs_history(tmp_path, adapter_case, defect):
    case = adapter_case
    if defect == "unverifiable":
        case = case.model_copy(update={"timeline": [e for e in case.timeline if e.event_id != REGISTER]})
    trigger = {"before": "E001", "before_same_day": "000_same_day"}.get(defect, "E003")
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        service = client.app.state.research
        path = service.store.path
        assert service.store.backend == "sqlite" and path.is_relative_to(tmp_path)
        report = _save_legacy(service, case, trigger, defect)
        # A later revision must never become the source for an archived v1 report.
        service.append_event(case.case_id, case.version, {
            "event_id": "REVISION_ONLY", "occurred_at": "2026-01-01", "event_type": "observation",
            "title": "合成测试记录", "facts": {"revision_marker": True},
        })
        before = _stored_rows(path)
        result = _get_audit(client, LEGACY)
        assert result["case_version"] == case.version and result["original_event_count"] == len(case.timeline)
        assert result["passed"] is False and result["leaked_count"] == 1
        issue, = result["leaked_items"]
        assert (issue["check_code"], issue["location"]) == (CODE, "case_snapshot.patient")
        check, = [item for item in result["checks"] if item["code"] == CODE]
        assert check["status"] == "failed"
        if defect == "before_same_day":
            assert any(i["code"] == "same_day_ordering_notice" and i["status"] == "warning"
                       for i in result["checks"])
            assert REGISTER in result["same_day_events_on_cutoff"]
            assert "尚不可见" in check["message"]
        assert "不能据此判断模型是否收到" in check["message"]
        assert _stored_rows(path) == before

    with TestClient(create_app(tmp_path, event_delay=0)) as reopened:
        assert _get_audit(reopened, LEGACY) == result
        assert reopened.get(f"/api/v2/runs/{LEGACY}/report").json()["data"] == report
        if defect in ("before", "before_same_day", "unverifiable"):
            result = reopened.get(f"/api/v2/runs/{LEGACY}/input")
            assert result.status_code == 409 and "patient" not in result.text
            assert result.json()["error"]["code"] == "RUN_INPUT_UNVERIFIED"
            response = reopened.post(f"/api/v2/runs/{LEGACY}/rerun")
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "REGISTRATION_NOT_VISIBLE"
    assert _stored_rows(path) == before


def test_report_relabelled_as_registration_cannot_expand_requested_cutoff(tmp_path, adapter_case):
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        service = client.app.state.research
        report = _save_legacy(service, adapter_case, "E001", "relabelled")
        path = service.store.path
        before = _stored_rows(path)
        assert report["trigger_event_id"] == REGISTER
        assert service.store.run_input(LEGACY)[0]["trigger_event_id"] == "E001"

    with TestClient(create_app(tmp_path, event_delay=0)) as reopened:
        audit = _get_audit(reopened, LEGACY)
        assert not audit["passed"] and audit["leaked_count"] == 2
        assert {c["code"] for c in audit["checks"] if c["status"] == "failed"} == {"run_request_binding", CODE}
        assert {(i["check_code"], i["location"]) for i in audit["leaked_items"]} == {
            ("run_request_binding", "report"), (CODE, "case_snapshot.patient"),
        }
        assert audit["trigger_event_id"] == "E001" and audit["same_day_events_on_cutoff"] == ["E001"]
        assert audit["cutoff_date"] == adapter_case.timeline[0].occurred_at.isoformat()
        assert audit["allowed_event_count"] == 1
        assert audit["excluded_future_event_count"] == len(adapter_case.timeline) - 1
        assert reopened.get(f"/api/v2/runs/{LEGACY}/report").json()["data"] == report
    assert _stored_rows(path) == before


def test_new_visible_runs_preserve_same_day_advisory_and_unrelated_audits(tmp_path, adapter_case):
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        service = client.app.state.research
        service.store.seed([adapter_case.model_dump(mode="json")])
        for trigger in (REGISTER, "E002", "E003"):
            run_id = start(client, case_id=adapter_case.case_id, trigger_event_id=trigger)
            assert finish(client, run_id)["report_ready"]
            audit = _get_audit(client, run_id)
            assert audit["passed"] and audit["leaked_count"] == 0
            statuses = {c["code"]: c["status"] for c in audit["checks"]}
            assert statuses[CODE] == "passed"
            assert statuses["same_day_ordering_notice"] == ("passed" if trigger == "E003" else "warning")
            base = audit_temporal_boundary(adapter_case, service.report(run_id))
            assert [c for c in audit["checks"] if c["code"] != CODE] == base["checks"]

        other = start(client)
        assert finish(client, other)["report_ready"]
        source = ResearchCase.model_validate(service.case("LUNG-SYN-001", 1))
        assert _get_audit(client, other) == audit_temporal_boundary(source, service.report(other))
