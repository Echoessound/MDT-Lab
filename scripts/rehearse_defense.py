"""Rehearse the three G07 synthetic workflows without a server, database or model."""

import argparse
from copy import deepcopy
from dataclasses import dataclass
import json

from mdt_demo.research.engine import execute, freeze_context
from mdt_demo.research.schemas import ROLES, ResearchCase, RunRequest
from mdt_demo.research.seeds import seed_cases
from mdt_demo.research.temporal_audit import audit_frozen_snapshot, audit_temporal_boundary
from mdt_demo.research.workflow_designer import ROLE_LABELS_ZH


@dataclass(frozen=True)
class Demo:
    title: str
    case_id: str
    trigger: str
    visible: int
    decision: str
    gate: str
    agents: tuple[str, ...]
    evidence: tuple[tuple[str, bool], ...]
    missing: tuple[str, ...] = ()
    initial_conflicts: tuple[str, ...] = ()
    unresolved: tuple[str, ...] = ()


DEMOS = (
    Demo("资料齐备", "LUNG-SYN-001", "E005", 5, "READY_FOR_REVIEW", "passed",
         ("oncology", "pathology"), (("E005:molecular_complete", True), ("E003:pathology_confirmed", True))),
    Demo("资料缺件", "LUNG-SYN-001", "E002", 2, "NEED_MORE_INFORMATION", "needs_information",
         ("oncology", "radiology"), (("E001:pathology_confirmed", False),),
         ("pathology_confirmed",), ("information_sufficiency",)),
    Demo("同日冲突", "LUNG-SYN-003", "E004", 4, "DEFER_DECISION", "blocked",
         ("oncology", "radiology", "surgery", "pathology"),
         (("E002:progression_confirmed", False), ("E003:progression_confirmed", True)),
         ("progression_confirmed",), ("source_fact_conflict", "information_sufficiency"), ("source_fact_conflict",)),
)
AFTER_PATHOLOGY = Demo(
    "病理归档后复核", "LUNG-SYN-001", "E003", 3, "READY_FOR_REVIEW", "passed",
    ("oncology", "pathology"), (("E003:pathology_confirmed", True),),
)


class RehearsalError(Exception):
    """Only fixed diagnostic labels may be printed, even for an invalid report."""


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise RehearsalError(message)


def _audit_summary(audit: dict) -> dict:
    summary = {key: audit[key] for key in (
        "passed", "leaked_count", "audited_evidence_count", "audited_opinion_citations", "audited_claims",
    )}
    _check(summary["passed"] is True and all(type(v) is int and v >= 0 for k, v in summary.items() if k != "passed"),
           "独立时序审计失败")
    return summary


def validate_mock_details(report: dict) -> None:
    """Cross-check gate and discussion details for the G07 and Plan §3.2 mock cases.

    Callers separately check the expected scenario, routing, decision and counts.
    """
    try:
        _check(report["mode"] == "mock" and report["mock_scenario"] in ("standard", "invalid_evidence"),
               "演练模式不符")
        invalid = report["mock_scenario"] == "invalid_evidence"
        safety = report["safety"]
        checks = safety["checks"]
        expected = {
            "selected_agent_coverage": "blocked" if invalid else "passed",
            "evidence_integrity": "blocked" if invalid else "passed",
            "unresolved_conflicts": "blocked" if report["unresolved_conflicts"] else "passed",
            "required_information": "warning" if safety["missing_information"] else "passed",
            "temporal_boundary": "passed",
        }
        _check(len(checks) == len(expected) and {c["code"]: c["status"] for c in checks} == expected,
               "门控检查项不符")

        # The invalid-evidence fixture rejects the last scheduled role at initial review.
        agents = report["routing"]["selected_agents"]
        roles = agents[:-1] if invalid else agents
        initial, final = report["initial_opinions"], report["final_opinions"]
        _check(roles and all([op["agent_id"] for op in stage] == roles
                             and all(op["model_info"]["provider"] == "mock" for op in stage)
                             for stage in (initial, final)), "参与专科或意见来源不符")
        for stage, differences in ((initial, report["conflicts"]), (final, report["unresolved_conflicts"])):
            _check(all(op["model_info"]["prompt_tokens"] is None
                       and op["model_info"]["completion_tokens"] is None for op in stage), "仿真意见含模型用量")
            disagreed = len({op["decision"] for op in stage}) > 1
            _check(disagreed == any(c["dimension"] == "information_sufficiency" for c in differences),
                   "意见与分歧记录不符")
        # For the invalid citation, only the unaffected specialist returns an opinion.
        expected_opinion = "NEED_MORE_INFORMATION" if invalid else report["final_decision"]
        _check(all(op["decision"] == expected_opinion for op in final), "终审意见不符")
        records = report["discussion_records"]
        conflicts = report["conflicts"]
        _check(all(c["agent_ids"] == roles for c in [*conflicts, *report["unresolved_conflicts"]])
               and report["discussion_rounds"] == int(bool(conflicts))
               and [r["agent_id"] for r in records] == (roles if conflicts else []), "讨论参与者不符")
        if not records:
            _check(initial == final, "未讨论时初终审意见不一致")
            return
        for record, before, after in zip(records, initial, final, strict=True):
            changed = before["decision"] != after["decision"] or before["claims"] != after["claims"]
            _check(record["before"] == before and record["after"] == after and record["changed"] is changed,
                   "讨论记录与初终审意见不一致")
    except (KeyError, TypeError, ValueError, IndexError):
        raise RehearsalError("门控或讨论明细格式异常") from None


def run_cutoff(source: ResearchCase, demo: Demo, *, routing_mode: str = "event",
               mock_scenario: str = "standard", emit=None) -> tuple[dict, dict]:
    """Run one checked synthetic cutoff, optionally recording the workflow events."""
    _check(source.case_kind == "synthetic" and source.case_id == demo.case_id and source.version == 1,
           "合成病例版本不符")
    frozen = freeze_context(source, demo.trigger)
    before = audit_frozen_snapshot(source, frozen, demo.trigger)
    _check(before["passed"] and len(frozen.timeline) == demo.visible, "冻结截点不符")
    request = RunRequest(case_id=demo.case_id, case_version=1, trigger_event_id=demo.trigger,
                         mode="mock", mock_scenario=mock_scenario, routing_mode=routing_mode)
    run_id = f"g07_{demo.case_id}_{demo.trigger}_{routing_mode}_{mock_scenario}"
    report = execute(frozen, request, run_id, emit if emit is not None else lambda *args: None, lambda: False)
    # Rebuild the whitelist from the original version, never from the workflow's own input.
    audit = audit_temporal_boundary(source, report)
    _check(audit["passed"] and audit["leaked_count"] == 0 and audit["allowed_event_count"] == demo.visible
           and report["case_snapshot"] == frozen.model_dump(mode="json"), "独立时序审计失败")
    expected_status = "incomplete" if mock_scenario == "invalid_evidence" else "completed"
    _check(report["status"] == expected_status and all(report[k] == v for k, v in request.model_dump().items())
           and report["routing"]["trigger_event_id"] == demo.trigger, "执行配置或截点不符")
    metrics = report["metrics"]
    _check(all(type(metrics[k]) is int for k in ("agent_calls", "llm_calls", "retry_count", "tool_calls"))
           and type(report["discussion_rounds"]) is int, "调用或轮次计数格式不符")
    _check(metrics["llm_calls"] == metrics["retry_count"] == 0 and not report["model_configuration"],
           "检测到模型请求或配置")
    routing = report["routing"]
    agents = routing["selected_agents"]
    rule = "fixed_all" if routing_mode == "fixed" else f"event_{frozen.timeline[-1].event_type}"
    _check(agents == list(demo.agents) and routing["skipped_agents"] == [r for r in ROLES if r not in agents]
           and sorted((r["agent_id"], r["rule_id"]) for r in routing["reasons"]) == sorted((r, rule) for r in ROLES),
           "参与专科或调度规则不符")
    validate_mock_details(report)
    rounds = int(bool(demo.initial_conflicts))
    _check(report["discussion_rounds"] == rounds and metrics["agent_calls"] == len(agents) * (1 + rounds)
           and [row["agent_id"] for row in report["discussion_records"]] == agents * rounds, "讨论参与者或调用次数不符")
    safety = report["safety"]
    _check(report["final_decision"] == safety["decision"] == demo.decision and safety["status"] == demo.gate,
           "流程标签或门控状态不符")
    _check(safety["missing_information"] == list(demo.missing), "待补字段不符")
    evidence = {ref["evidence_id"]: ref["value"] for ref in report["evidence_registry"]}
    _check(all(evidence.get(eid) is value for eid, value in demo.evidence), "关键证据不符")
    initial, unresolved = report["conflicts"], report["unresolved_conflicts"]
    _check(tuple(item["dimension"] for item in initial) == demo.initial_conflicts
           and tuple(item["dimension"] for item in unresolved) == demo.unresolved, "初始或未解决分歧不符")
    evidence_ids = [eid for eid, _ in demo.evidence]
    if demo.unresolved:
        dates = {event.event_id: event.occurred_at for event in frozen.timeline}
        _check(len({dates[eid.split(":")[0]] for eid in evidence_ids}) == 1
               and all(sorted(conflict["evidence_ids"]) == evidence_ids for conflict in (initial[0], unresolved[0])),
               "同日冲突证据不符")
    else:
        _check(all(set(evidence_ids) <= set(op["evidence_ids"]) for op in report["final_opinions"]), "关键引用缺失")

    return {
        "visible_events": audit["allowed_event_count"], "selected_agents": list(demo.agents),
        "agent_calls": metrics["agent_calls"], "http_attempts": metrics["llm_calls"],
        "discussion_rounds": report["discussion_rounds"], "initial_conflicts": len(initial),
        "unresolved_conflicts": len(unresolved), "missing_information": list(demo.missing),
        "key_evidence_ids": evidence_ids, "safety_status": safety["status"], "final_decision": report["final_decision"],
        "temporal_audit": _audit_summary(audit),
    }, report


def _rehearse(source: ResearchCase, demo: Demo) -> dict:
    summary, prior = run_cutoff(source, demo)
    if (demo.case_id, demo.trigger) != (AFTER_PATHOLOGY.case_id, "E002"):
        return summary

    # Keep the old report object. Rebuilding it from the new input could hide an overwrite.
    prior_before = deepcopy(prior)
    after, new_report = run_cutoff(source, AFTER_PATHOLOGY)
    recheck = audit_temporal_boundary(source, prior)
    _check(prior == prior_before
           and recheck["allowed_event_count"] == demo.visible
           and _audit_summary(recheck) == summary["temporal_audit"], "E002 旧报告复核失败")
    after["scenario_id"] = f"{source.case_id}:v1:{AFTER_PATHOLOGY.trigger}"
    after["pathology_confirmed"] = next(
        item["value"] for item in new_report["evidence_registry"] if item["evidence_id"] == "E003:pathology_confirmed"
    )
    after["prior_report_recheck"] = {
        "scenario_id": f"{source.case_id}:v1:{demo.trigger}", "visible_events": recheck["allowed_event_count"],
        "snapshot_unchanged": True, "final_decision": prior["final_decision"], "decision_unchanged": True,
        "temporal_audit": _audit_summary(recheck),
    }
    summary["after_pathology"] = after
    return summary


def rehearse_defense() -> dict:
    try:
        cases = {case.case_id: case for case in seed_cases()}
    except Exception:
        return {"passed": False, "scenarios": [], "error": "合成病例载入失败"}
    scenarios = []
    for demo in DEMOS:
        row = {"title": demo.title, "scenario_id": f"{demo.case_id}:v1:{demo.trigger}"}
        try:
            row.update(_rehearse(cases[demo.case_id], demo))
        except RehearsalError as exc:
            row["error"] = str(exc)
        except Exception:
            # Validation exceptions can include entire source records.
            row["error"] = "执行或审计异常"
        scenarios.append(row)
    return {"passed": all("error" not in row for row in scenarios), "scenarios": scenarios}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="离线检查三条合成病例答辩演示路线。")
    parser.add_argument("--json", action="store_true", help="仅输出稳定的核验摘要")
    args = parser.parse_args(argv)
    result = rehearse_defense()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
    else:
        print("G07 合成病例演示 · 标准 Mock · 事件路由")
        if "error" in result:
            print(result["error"])
        for row in result["scenarios"]:
            label = f"{row['title']} · {row['scenario_id']}"
            if "error" in row:
                print(f"{label} · 失败 · {row['error']}")
                continue
            roles = "、".join(ROLE_LABELS_ZH[role] for role in row["selected_agents"])
            missing = "、".join(row["missing_information"])
            detail = f"待补 {missing}" if missing else "无待补字段"
            print(f"{label} · {row['final_decision']} · 可见 {row['visible_events']} 条事件")
            print(f"  {roles} · 调用 {row['agent_calls']} 次 · 讨论 {row['discussion_rounds']} 轮"
                  f" · {detail} · 未解分歧 {row['unresolved_conflicts']} 项")
            if row["unresolved_conflicts"]:
                print(f"  冲突证据 {' 与 '.join(row['key_evidence_ids'])}")
            if after := row.get("after_pathology"):
                print(f"  病理归档后复核 · {after['scenario_id']} · {after['final_decision']} · "
                      f"可见 {after['visible_events']} 条事件 · {after['key_evidence_ids'][0]} 已确认")
                print(f"  E002 旧报告 · {after['prior_report_recheck']['final_decision']} · 快照和结论均未变化")
        if result["passed"]:
            print("三条路线均通过独立时序审计，模型 HTTP 请求共 0 次。")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
