"""Replay the six synthetic runs in plan §3.2 and reconcile reports with emitted events."""

import argparse
from copy import deepcopy
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path

from mdt_demo.research import canonical_rules, engine, seeds, temporal_audit
from mdt_demo.research.experiments import digest
from mdt_demo.research.schemas import ROLES

if __package__:
    from . import rehearse_defense as rehearsal
else:
    import rehearse_defense as rehearsal


@dataclass(frozen=True)
class Baseline:
    demo: rehearsal.Demo
    calls: int
    routing: str = "event"
    scenario: str = "standard"


_, MISSING, CONFLICT = rehearsal.DEMOS
BASELINES = (
    Baseline(MISSING, 4),
    Baseline(replace(MISSING, title="固定全员", agents=ROLES), 8, routing="fixed"),
    Baseline(rehearsal.AFTER_PATHOLOGY, 2),
    Baseline(rehearsal.Demo(
        "持续缺件", "LUNG-SYN-002", "E003", 3, "NEED_MORE_INFORMATION", "needs_information",
        ("oncology", "pathology"), (("E003:molecular_complete", False), ("E001:pathology_confirmed", False)),
        ("molecular_complete", "pathology_confirmed"), ("information_sufficiency",),
    ), 4),
    Baseline(CONFLICT, 8),
    Baseline(replace(MISSING, title="非法引用", decision="DEFER_DECISION", gate="blocked",
                     initial_conflicts=()), 2, scenario="invalid_evidence"),
)


def _check(condition, reason):
    if not condition:
        raise rehearsal.RehearsalError(reason)


def _verify_events(events: list, report: dict, spec: Baseline) -> None:
    """Require evidence of each attempted role, including the rejected initial opinion."""
    agents = list(spec.demo.agents)
    invalid = spec.scenario == "invalid_evidence"
    expected = [("routing.completed", "ROUTING", report["routing"])]
    for tool in ("case_timeline", "evidence_lookup", "missing_fields"):
        ids = [ref["evidence_id"] for ref in report["evidence_registry"]] if tool == "evidence_lookup" else []
        expected.append(("tool.completed", "ROUTING", {"tool": tool, "evidence_ids": ids}))

    def reviews(phase, stage, opinions):
        by_role = {op["agent_id"]: op for op in opinions}
        for role in agents:
            expected.append(("agent.started", stage, {"phase": phase}, role))
            if invalid and role == "radiology":
                expected.append(("agent.failed", stage, {"phase": phase, "error_code": "invalid_evidence"}, role))
            else:
                expected.append(("agent.completed", stage, {"phase": phase, "opinion": by_role[role]}, role))

    reviews("initial", "AGENTS_RUNNING", report["initial_opinions"])
    expected.append(("conflict.detected", "CONFLICT_CHECK", {"conflicts": report["conflicts"]}))
    if report["discussion_rounds"]:
        participants = {"round": 1, "participants": agents}
        expected.append(("discussion.started", "DISCUSSION", participants))
        reviews("discussion", "DISCUSSION", report["final_opinions"])
        expected.append(("discussion.completed", "DISCUSSION", participants))
    expected.append(("safety.completed", "SAFETY_CHECK", report["safety"]))
    _check(digest(events) == digest(expected), "执行事件与预期路径或最终报告不符")


def _run(case, spec: Baseline) -> dict:
    events = []

    def capture(*event):
        # Copy at emission, otherwise later in-place mutations could rewrite both sides of the comparison.
        if event[0] not in {"workflow.progress", "workflow.stage_changed"}:
            events.append(deepcopy(event))

    row, report = rehearsal.run_cutoff(case, spec.demo, routing_mode=spec.routing,
                                       mock_scenario=spec.scenario, emit=capture)
    _verify_events(events, report, spec)
    metrics = report["metrics"]
    _check(metrics["tool_calls"] == 3 and metrics["agent_calls"] == spec.calls
           and metrics["prompt_tokens"] is None and metrics["completion_tokens"] is None, "调用统计不符")
    failures = [event for event in events if event[0] == "agent.failed"]
    return {
        **row, "scenario_id": f"{report['case_id']}:v{report['case_version']}:{report['trigger_event_id']}",
        "routing_mode": report["routing_mode"], "mock_scenario": report["mock_scenario"],
        "skipped_agents": report["routing"]["skipped_agents"], "routing_rule_id": report["routing"]["reasons"][0]["rule_id"],
        "status": report["status"], "valid_opinions": len(report["final_opinions"]),
        "tool_calls": metrics["tool_calls"], "frozen_input_sha256": digest(report["case_snapshot"]),
        "failed_calls": [{"role": event[3], **event[2]} for event in failures],
        "blocked_checks": [check["code"] for check in report["safety"]["checks"] if check["status"] == "blocked"],
    }


def verify() -> dict:
    cases = {case.case_id: case for case in seeds.seed_cases()}
    rows = []
    for number, spec in enumerate(BASELINES, start=1):
        try:
            rows.append(_run(cases[spec.demo.case_id], spec))
        except rehearsal.RehearsalError as exc:
            raise rehearsal.RehearsalError(f"第 {number} 组未通过，{exc}") from None
    event, fixed, *_, rejected = rows
    _check(event["frozen_input_sha256"] == fixed["frozen_input_sha256"] == rejected["frozen_input_sha256"],
           "同一截点的三次输入指纹不一致")
    files = [Path(__file__), *(Path(m.__file__) for m in (rehearsal, canonical_rules, engine, seeds, temporal_audit))]
    return {
        "protocol": "synthetic-behavior-v1", "mode": "mock", "dataset_version": seeds.VERSION,
        "implementation_sha256": {file.name: hashlib.sha256(file.read_bytes()).hexdigest() for file in files},
        "rows": rows,
    }


def behavior_table(rows: list[dict]) -> str:
    labels = {"READY_FOR_REVIEW": "进入人工复核", "NEED_MORE_INFORMATION": "补件", "DEFER_DECISION": "暂缓"}
    lines = [
        "| 组 | 病例 / 截点 | 调度与条件 | 可见事件 | 有效意见 / 选中 | 讨论轮数 | 角色调用 | 执行状态 | 流程结果 |",
        "|---:|---|---|---:|---:|---:|---:|---|---|",
    ]
    for number, row in enumerate(rows, start=1):
        mode = "固定全员" if row["routing_mode"] == "fixed" else "按事件"
        if row["mock_scenario"] == "invalid_evidence":
            mode += "，非法引用"
        lines.append(f"| {number} | {row['scenario_id'].replace(':v1:', ' / ')} | {mode} | {row['visible_events']} "
                     f"| {row['valid_opinions']}/{len(row['selected_agents'])} | {row['discussion_rounds']} "
                     f"| {row['agent_calls']} | `{row['status']}` | {labels[row['final_decision']]} |")
    return "\n".join(lines)


def markdown(result: dict) -> str:
    rows = result["rows"]
    event, fixed, _, persistent, conflict, rejected = rows
    lines = [
        "# 六组行为基准复核", "",
        "《毕业设计现状、目标与实施计划》§3.2 · 合成病例 v1 · 本地 Mock", "",
        "六组均符合计划书预期，包括第 6 组预设的执行不完整。三个合成病例共覆盖四个不同截点。"
        "第 1、2、6 组共用同一份冻结输入。", "",
        behavior_table(rows),
        "", "## 答辩时可核对的三个问题", "",
        "**固定全员会改变这个截点的结论吗？**", "",
        f"第 1、2 组的角色调用分别为 {event['agent_calls']} 次和 {fixed['agent_calls']} 次，均需补件。"
        "调用数包含初审和讨论。这里仅有一个按规则构造的配对，无法推断真实模型的成本或必要专科覆盖率。", "",
        "**为什么同为 E003，结果却不同？**", "",
        f"事件编号只在病例版本内有意义。第 3 组已经归档病理证据，第 4 组仍缺 "
        f"{'、'.join('`' + field + '`' for field in persistent['missing_information'])}。", "",
        "**两次暂缓的原因相同吗？**", "",
        f"第 5 组有 {conflict['valid_opinions']} 份有效意见，讨论后仍有 {conflict['unresolved_conflicts']} 项来源冲突。"
        f"第 6 组影像科初审触发 `{rejected['failed_calls'][0]['error_code']}`，仅 {rejected['valid_opinions']} 份意见有效。"
        "系统拦下该引用，专科覆盖与证据完整性检查均阻断。后者属于执行不完整时的保护措施，不能计作有效模型判断。", "",
        "## 复核依据", "",
        f"- 第 1、2、6 组的冻结输入 SHA-256 为 `{event['frozen_input_sha256']}`。",
        f"- 从原病例独立复核时序边界。六组均通过，每组执行 {event['tool_calls']} 个只读工具步骤。"
        f"共发起 {sum(row['http_attempts'] for row in rows)} 次模型 HTTP 请求，Token 字段均为空。",
        "- 在 `mdt-demo` 根目录运行 `.venv/bin/python scripts/verify_behavior_baselines.py`。"
        "加 `--json` 可查看输入与源码指纹、关键证据编号、门控阻断项和逐组审计计数。",
        "- 缺件时的初审分歧由 Mock 脚本预设，无法据此估算真实模型的分歧频率。引用与流程核验不能证明临床有效性。", "",
    ]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="复核计划书 §3.2 的六组 Mock 基准及执行事件。")
    parser.add_argument("--json", action="store_true", help="输出可复算的逐组摘要和指纹")
    args = parser.parse_args(argv)
    try:
        result = verify()
        output = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) if args.json else markdown(result)
    except Exception as exc:
        # Do not echo validation errors or partially verified rows.
        reason = str(exc) if isinstance(exc, rehearsal.RehearsalError) else "输入、执行或核验异常"
        print(json.dumps({"error": reason}, ensure_ascii=False) if args.json else f"复核失败，{reason}")
        return 1
    print(output.rstrip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
