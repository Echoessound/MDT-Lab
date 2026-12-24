"""G07 must check real mock workflows offline and disclose only a stable summary."""

import json
import socket
import sqlite3

import pytest

from mdt_demo.research.schemas import ResearchCase
from scripts import rehearse_defense as rehearsal


def test_three_rehearsals_are_deterministic_offline_and_read_only(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network or database access")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    assert rehearsal.main(["--json"]) == 0
    text = capsys.readouterr().out
    assert rehearsal.main(["--json"]) == 0
    assert capsys.readouterr().out == text
    assert not list(tmp_path.iterdir())
    result = json.loads(text)
    assert result["passed"]
    rows = result["scenarios"]
    assert [(row["scenario_id"], row["visible_events"], row["final_decision"]) for row in rows] == [
        ("LUNG-SYN-001:v1:E005", 5, "READY_FOR_REVIEW"),
        ("LUNG-SYN-001:v1:E002", 2, "NEED_MORE_INFORMATION"),
        ("LUNG-SYN-003:v1:E004", 4, "DEFER_DECISION"),
    ]
    assert [row["selected_agents"] for row in rows] == [
        ["oncology", "pathology"], ["oncology", "radiology"], ["oncology", "radiology", "surgery", "pathology"],
    ]
    assert [row["agent_calls"] for row in rows] == [2, 4, 8]
    assert [row["discussion_rounds"] for row in rows] == [0, 1, 1]
    assert [row["initial_conflicts"] for row in rows] == [0, 1, 2]
    assert [row["unresolved_conflicts"] for row in rows] == [0, 0, 1]
    assert [row["missing_information"] for row in rows] == [[], ["pathology_confirmed"], ["progression_confirmed"]]
    assert rows[2]["key_evidence_ids"] == ["E002:progression_confirmed", "E003:progression_confirmed"]
    assert [row["title"] for row in rows if "after_pathology" in row] == ["资料缺件"]
    after = rows[1]["after_pathology"]
    assert after["scenario_id"] == "LUNG-SYN-001:v1:E003"
    assert after["visible_events"] == 3 and after["pathology_confirmed"] is True
    assert after["key_evidence_ids"] == ["E003:pathology_confirmed"]
    assert after["selected_agents"] == ["oncology", "pathology"] and after["agent_calls"] == 2
    assert after["discussion_rounds"] == after["http_attempts"] == 0
    assert after["initial_conflicts"] == after["unresolved_conflicts"] == 0
    assert after["missing_information"] == [] and after["safety_status"] == "passed"
    assert after["final_decision"] == "READY_FOR_REVIEW"
    assert after["temporal_audit"] == {
        "passed": True, "leaked_count": 0, "audited_evidence_count": 7,
        "audited_opinion_citations": 4, "audited_claims": 4,
    }
    assert after["prior_report_recheck"] == {
        "scenario_id": "LUNG-SYN-001:v1:E002", "visible_events": 2, "snapshot_unchanged": True,
        "final_decision": "NEED_MORE_INFORMATION", "decision_unchanged": True,
        "temporal_audit": rows[1]["temporal_audit"],
    }
    for row, evidence, citations in zip(rows, [11, 5, 10], [8, 16, 48], strict=True):
        assert row["http_attempts"] == 0
        assert row["temporal_audit"] == {
            "passed": True, "leaked_count": 0, "audited_evidence_count": evidence,
            "audited_opinion_citations": citations, "audited_claims": citations,
        }
    assert rehearsal.main([]) == 0
    human = capsys.readouterr().out
    assert "模型 HTTP 请求共 0 次" in human and all(row["final_decision"] in human for row in rows)
    assert "病理归档后复核" in human and "E003:pathology_confirmed" in human and "E002 旧报告" in human
    for field in ("run_id", "case_snapshot", "elapsed_ms", "unplaced_records", "record_note", "E006", "病灶"):
        assert field not in text + human


def test_execution_receives_frozen_cases_but_independent_audit_receives_originals(monkeypatch, capsys):
    cases = rehearsal.seed_cases()
    raw = cases[0].model_dump(mode="json")
    raw["timeline"][-1]["facts"]["future_marker"] = "future_text"
    raw["unplaced_records"].append({
        "record_id": "unplaced", "title": "undated_text", "facts": {"unknown": "undated_text"},
        "source": raw["timeline"][0]["source"], "source_record_id": "unplaced",
        "source_record_locator": "row", "source_fields": {},
    })
    cases[0] = ResearchCase.model_validate(raw)
    monkeypatch.setattr(rehearsal, "seed_cases", lambda: cases)
    execute, audit = rehearsal.execute, rehearsal.audit_temporal_boundary
    calls, audited = [], []

    def observed_execute(frozen, request, *args, **kwargs):
        calls.append(("execute", len(frozen.timeline), len(frozen.unplaced_records)))
        assert (request.mode, request.mock_scenario, request.routing_mode) == ("mock", "standard", "event")
        assert frozen.timeline[-1].event_id == request.trigger_event_id
        return execute(frozen, request, *args, **kwargs)

    def observed_audit(source, report):
        calls.append(("audit", len(source.timeline), len(source.unplaced_records)))
        audited.append((source, report))
        return audit(source, report)

    monkeypatch.setattr(rehearsal, "execute", observed_execute)
    monkeypatch.setattr(rehearsal, "audit_temporal_boundary", observed_audit)
    assert rehearsal.main(["--json"]) == 0
    assert calls == [("execute", 5, 0), ("audit", 6, 1), ("execute", 2, 0), ("audit", 6, 1),
                     ("execute", 3, 0), ("audit", 6, 1), ("audit", 6, 1),
                     ("execute", 4, 0), ("audit", 4, 0)]
    assert [report["trigger_event_id"] for _, report in audited] == ["E005", "E002", "E003", "E002", "E004"]
    assert all(source is cases[0] for source, _ in audited[:4])
    assert audited[1][1] is audited[3][1]
    text = capsys.readouterr().out
    assert "future_text" not in text and "undated_text" not in text


@pytest.mark.parametrize("defect", [
    "old_decision", "old_snapshot", "old_roles", "old_status", "old_metrics", "old_gate",
    "recheck", "new_evidence", "new_roles",
])
def test_pathology_followup_rejects_corrupted_new_or_prior_report(monkeypatch, capsys, defect):
    execute, audit = rehearsal.execute, rehearsal.audit_temporal_boundary
    old_report = None
    after_pathology = False

    def faulty_execute(frozen, request, *args, **kwargs):
        nonlocal old_report, after_pathology
        report = execute(frozen, request, *args, **kwargs)
        if request.trigger_event_id == "E002":
            old_report = report
        elif request.trigger_event_id == "E003":
            after_pathology = True
            if defect == "old_decision":
                old_report["final_decision"] = "READY_FOR_REVIEW"
            elif defect == "old_snapshot":
                # Static snapshot metadata is outside the report auditor's historical whitelist.
                old_report["case_snapshot"]["title"] = "private_marker"
            elif defect == "old_roles":
                old_report["routing"]["selected_agents"][0] = "private_marker"
            elif defect == "old_status":
                old_report["status"] = "failed"
            elif defect == "old_metrics":
                old_report["metrics"]["llm_calls"] = 1
            elif defect == "old_gate":
                old_report["safety"]["checks"][0]["status"] = "blocked"
            elif defect == "new_evidence":
                report["evidence_registry"][-2]["value"] = False
            elif defect == "new_roles":
                report["routing"]["selected_agents"][-1] = "radiology"
        return report

    def faulty_audit(source, report):
        result = audit(source, report)
        if defect == "recheck" and after_pathology and report is old_report:
            result["passed"] = False
        return result

    monkeypatch.setattr(rehearsal, "execute", faulty_execute)
    monkeypatch.setattr(rehearsal, "audit_temporal_boundary", faulty_audit)
    assert rehearsal.main(["--json"]) == 1
    output = capsys.readouterr()
    assert "private_marker" not in output.out + output.err
    result = json.loads(output.out)
    assert not result["passed"]
    assert [row["title"] for row in result["scenarios"] if "error" in row] == ["资料缺件"]
    assert rehearsal.main([]) == 1
    output = capsys.readouterr()
    assert "private_marker" not in output.out + output.err


def test_summary_does_not_alias_mutable_report_fields():
    summary, report = rehearsal.run_cutoff(rehearsal.seed_cases()[0], rehearsal.DEMOS[1])
    report["routing"]["selected_agents"][0] = "private_marker"
    report["safety"]["missing_information"].append("private_marker")
    assert summary["selected_agents"] == ["oncology", "radiology"]
    assert summary["missing_information"] == ["pathology_confirmed"]


def test_invalid_evidence_scenario_requires_both_gate_blocks_without_discussion():
    request = rehearsal.RunRequest(case_id="LUNG-SYN-001", case_version=1, trigger_event_id="E002",
                                   mode="mock", mock_scenario="invalid_evidence", routing_mode="event")
    source = rehearsal.freeze_context(rehearsal.seed_cases()[0], "E002")
    report = rehearsal.execute(source, request, "rehearsal_invalid", lambda *args: None, lambda: False)
    rehearsal.validate_mock_details(report)
    assert report["status"] == "incomplete" and not report["discussion_records"]
    checks = {check["code"]: check for check in report["safety"]["checks"]}
    for code in ("selected_agent_coverage", "evidence_integrity"):
        checks[code]["status"] = "passed"
        with pytest.raises(rehearsal.RehearsalError, match="门控检查项不符"):
            rehearsal.validate_mock_details(report)
        checks[code]["status"] = "blocked"


def test_bad_freeze_prevents_execution_even_if_event_count_matches(monkeypatch):
    freeze = rehearsal.freeze_context

    def damaged_freeze(source, trigger):
        frozen = freeze(source, trigger)
        first = frozen.timeline[0].model_copy(update={"title": "altered"})
        return frozen.model_copy(update={"timeline": [first, *frozen.timeline[1:]]})

    monkeypatch.setattr(rehearsal, "freeze_context", damaged_freeze)
    monkeypatch.setattr(rehearsal, "execute", lambda *args: pytest.fail("unsafe input reached execute"))
    result = rehearsal.rehearse_defense()
    assert not result["passed"] and all(row["error"] == "冻结截点不符" for row in result["scenarios"])


def test_independent_audit_failure_overrides_successful_execution(monkeypatch, capsys):
    audit = rehearsal.audit_temporal_boundary
    monkeypatch.setattr(rehearsal, "audit_temporal_boundary",
                        lambda source, report: {**audit(source, report), "passed": False})
    assert rehearsal.main([]) == 1
    text = capsys.readouterr().out
    assert text.count("独立时序审计失败") == 3 and "均通过" not in text


def test_seed_validation_errors_do_not_disclose_source_fields(monkeypatch, capsys):
    def invalid_seeds():
        raise ValueError("private_marker")

    monkeypatch.setattr(rehearsal, "seed_cases", invalid_seeds)
    assert rehearsal.main(["--json"]) == 1
    output = capsys.readouterr()
    assert "private_marker" not in output.out + output.err and not json.loads(output.out)["passed"]


@pytest.mark.parametrize("defect", [
    "decision", "gate", "roles", "participants", "calls", "http", "missing", "conflict", "snapshot", "error",
    "empty_checks", "duplicate_check", "unblocked_conflict", "no_missing_warning", "wrong_before",
    "wrong_after", "no_after", "wrong_changed", "wrong_provider", "wrong_final", "conflict_roles",
])
def test_unexpected_results_fail_closed_without_dumping_the_defective_report(monkeypatch, capsys, defect):
    execute = rehearsal.execute

    def faulty_execute(*args, **kwargs):
        report = execute(*args, **kwargs)
        if report["case_id"] != "LUNG-SYN-003":
            return report
        if defect == "decision":
            report["final_decision"] = "READY_FOR_REVIEW"
        elif defect == "gate":
            report["safety"]["status"] = "passed"
        elif defect == "empty_checks":
            report["safety"]["checks"].clear()
        elif defect == "duplicate_check":
            report["safety"]["checks"].append(report["safety"]["checks"][0])
        elif defect in {"unblocked_conflict", "no_missing_warning"}:
            code = "unresolved_conflicts" if defect == "unblocked_conflict" else "required_information"
            next(c for c in report["safety"]["checks"] if c["code"] == code)["status"] = "passed"
        elif defect == "wrong_before":
            report["discussion_records"][0]["before"] = report["initial_opinions"][1]
        elif defect == "wrong_after":
            report["discussion_records"][0]["after"] = report["final_opinions"][1]
        elif defect == "no_after":
            report["discussion_records"][0]["after"] = None
        elif defect == "wrong_changed":
            record = report["discussion_records"][0]
            record["changed"] = not record["changed"]
        elif defect == "wrong_provider":
            report["discussion_records"][0]["after"]["model_info"]["provider"] = "private_marker"
        elif defect == "wrong_final":
            report["final_opinions"][0]["decision"] = "READY_FOR_REVIEW"
            report["discussion_records"][0]["after"] = report["final_opinions"][0]
            report["discussion_records"][0]["changed"] = True
        elif defect == "conflict_roles":
            report["unresolved_conflicts"][0]["agent_ids"] = []
        elif defect == "roles":
            report["routing"]["selected_agents"].pop()
        elif defect == "participants":
            report["discussion_records"].pop()
        elif defect == "calls":
            report["metrics"]["agent_calls"] -= 1
        elif defect == "http":
            report["metrics"]["llm_calls"] = 1
        elif defect == "missing":
            report["safety"]["missing_information"] = ["private_marker"]
        elif defect == "conflict":
            report["unresolved_conflicts"][0]["evidence_ids"][0] = "E002:imaging_complete"
        elif defect == "snapshot":
            report["case_snapshot"]["timeline"][0]["title"] = "private_marker"
        else:
            raise ValueError("private_marker")
        return report

    monkeypatch.setattr(rehearsal, "execute", faulty_execute)
    assert rehearsal.main(["--json"]) == 1
    captured = capsys.readouterr()
    assert "private_marker" not in captured.out + captured.err
    result = json.loads(captured.out)
    assert not result["passed"]
    assert [row["title"] for row in result["scenarios"] if "error" in row] == ["同日冲突"]
