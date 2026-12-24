"""Plan §3.2 is an engineering regression set with one deliberately incomplete run."""

import json
import socket
import sqlite3

import pytest

from scripts import verify_behavior_baselines as baselines


def test_plan_table_and_frozen_pair_are_reproducible_offline(tmp_path, monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network or database access")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    assert baselines.main(["--json"]) == 0
    text = capsys.readouterr().out
    assert baselines.main(["--json"]) == 0
    assert capsys.readouterr().out == text
    result = json.loads(text)
    assert result["mode"] == "mock" and result["dataset_version"] == "lung-scenarios-v1"
    rows = result["rows"]
    assert [row["scenario_id"] for row in rows] == [
        "LUNG-SYN-001:v1:E002", "LUNG-SYN-001:v1:E002", "LUNG-SYN-001:v1:E003",
        "LUNG-SYN-002:v1:E003", "LUNG-SYN-003:v1:E004", "LUNG-SYN-001:v1:E002",
    ]
    assert [r["routing_mode"] for r in rows] == ["event", "fixed"] + ["event"] * 4
    assert [r["mock_scenario"] for r in rows] == ["standard"] * 5 + ["invalid_evidence"]
    assert [r["status"] for r in rows] == ["completed"] * 5 + ["incomplete"]
    assert [r["final_decision"] for r in rows] == [
        "NEED_MORE_INFORMATION", "NEED_MORE_INFORMATION", "READY_FOR_REVIEW",
        "NEED_MORE_INFORMATION", "DEFER_DECISION", "DEFER_DECISION",
    ]
    assert [(r["visible_events"], r["valid_opinions"], len(r["selected_agents"]), r["discussion_rounds"],
             r["agent_calls"]) for r in rows] == [
        (2, 2, 2, 1, 4), (2, 4, 4, 1, 8), (3, 2, 2, 0, 2),
        (3, 2, 2, 1, 4), (4, 4, 4, 1, 8), (2, 1, 2, 0, 2),
    ]
    assert rows[0]["frozen_input_sha256"] == rows[1]["frozen_input_sha256"] == rows[5]["frozen_input_sha256"]
    assert len({r["frozen_input_sha256"] for r in rows}) == 4
    assert all(r["temporal_audit"]["passed"] and r["temporal_audit"]["leaked_count"] == 0
               and r["http_attempts"] == 0 and r["tool_calls"] == 3 for r in rows)
    assert all(not r["failed_calls"] for r in rows[:-1])
    assert rows[4]["blocked_checks"] == ["unresolved_conflicts"]
    assert rows[5]["blocked_checks"] == ["selected_agent_coverage", "evidence_integrity"]
    assert rows[5]["failed_calls"] == [{"role": "radiology", "phase": "initial", "error_code": "invalid_evidence"}]
    assert baselines.main([]) == 0
    markdown = capsys.readouterr().out
    assert markdown == baselines.markdown(result)
    assert "4 次和 8 次" in markdown and "invalid_evidence" in markdown and "临床有效性" in markdown
    assert all(key not in text + markdown for key in ("case_snapshot", "elapsed_ms", "run_id", "unplaced_records",
                                                     "opinion_id", "record_note", "UNKNOWN:", "病灶"))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("defect", [
    "no_rejection", "wrong_failure", "extra_tool", "lost_opinion", "stale_safety", "conflict_roles",
    "missing_started", "false_success", "bad_tokens", "no_tool_count", "private_error",
])
def test_inconsistent_events_or_report_prevent_publication(monkeypatch, capsys, defect):
    execute = baselines.rehearsal.execute

    def faulty(frozen, request, run_id, emit, cancelled):
        def relay(kind, stage, data, *role):
            if defect == "no_rejection" and kind == "agent.failed":
                return
            if defect == "wrong_failure" and kind == "agent.failed":
                data = {**data, "error_code": "private_marker"}
            if defect == "extra_tool" and kind == "tool.completed":
                emit(kind, stage, data, *role)
            if defect == "lost_opinion" and kind == "agent.completed" and data["phase"] == "discussion":
                return
            if defect == "stale_safety" and kind == "safety.completed":
                data = {**data, "status": "private_marker"}
            if defect == "conflict_roles" and kind == "discussion.started":
                data = {**data, "participants": ["oncology"]}
            if defect == "missing_started" and kind == "agent.started" and request.routing_mode == "fixed":
                return
            emit(kind, stage, data, *role)

        report = execute(frozen, request, run_id, relay, cancelled)
        if request.mock_scenario == "invalid_evidence":
            if defect == "false_success":
                report["status"] = "completed"
            if defect == "bad_tokens":
                report["metrics"]["prompt_tokens"] = 0
            if defect == "no_tool_count":
                report["metrics"]["tool_calls"] = 0
            if defect == "private_error":
                raise ValueError("private_marker")
        return report

    monkeypatch.setattr(baselines.rehearsal, "execute", faulty)
    assert baselines.main(["--json"]) == 1
    output = capsys.readouterr()
    assert "private_marker" not in output.out + output.err
    assert set(json.loads(output.out)) == {"error"}
    assert baselines.main([]) == 1
    output = capsys.readouterr()
    assert "复核失败" in output.out and "private_marker" not in output.out + output.err
    assert "六组均通过" not in output.out and "LUNG-SYN" not in output.out


def test_same_cutoff_must_match_across_routing_modes_and_failure_control(monkeypatch, capsys):
    original = baselines._run

    def different_input(case, spec):
        row = original(case, spec)
        if spec.routing == "fixed":
            row["frozen_input_sha256"] = "0" * 64
        return row

    monkeypatch.setattr(baselines, "_run", different_input)
    assert baselines.main([]) == 1
    assert "输入指纹不一致" in capsys.readouterr().out


@pytest.mark.parametrize("defect", ["skipped", "wrong_rule", "missing_rule", "role_usage", "false_conflict"])
def test_reports_and_events_cannot_corroborate_the_same_error(monkeypatch, capsys, defect):
    """Inject upstream defects so that both the event and report carry the same bad data."""
    engine = baselines.engine
    route, mock = engine.route_case, engine._mock

    def broken_routing(*args):
        result = route(*args)
        if defect == "skipped":
            result["skipped_agents"] = result["selected_agents"]
        elif defect == "wrong_rule":
            for reason in result["reasons"]:
                reason["rule_id"] = "fixed_all"
        elif defect == "missing_rule":
            result["reasons"].pop()
        return result

    def bad_opinion(*args):
        result = mock(*args)
        if defect == "role_usage":
            result["model_info"]["prompt_tokens"] = 100
        return result

    def constant_conflict(opinions, source, **kwargs):
        return [{"conflict_id": "forced", "dimension": "information_sufficiency",
                 "agent_ids": [op["agent_id"] for op in opinions], "description": "inconsistent",
                 "evidence_ids": []}] if opinions[0]["opinion_id"].endswith("initial") else []

    monkeypatch.setattr(engine, "route_case", broken_routing)
    monkeypatch.setattr(engine, "_mock", bad_opinion)
    if defect == "false_conflict":
        # Even a fabricated conflict in the first cutoff with matching participants must be rejected.
        monkeypatch.setattr(engine, "detect_conflicts", constant_conflict)
        monkeypatch.setattr(engine, "_mock", lambda ctx, scenario, designated, selected:
                            mock(ctx, scenario, "no_designated_role", selected))
    assert baselines.main(["--json"]) == 1
    reason = json.loads(capsys.readouterr().out)["error"]
    assert "第 1 组" in reason
    assert ("意见与分歧记录不符" if defect == "false_conflict" else
            "仿真意见含模型用量" if defect == "role_usage" else "调度规则不符") in reason
