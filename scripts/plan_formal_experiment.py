"""Generate an offline G05 resource and precision report from verified development runs."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from mdt_demo.api_schemas import APIError
from mdt_demo.research.cohort_freeze import inside_frozen_cohort
from mdt_demo.research.experiments import digest
from mdt_demo.research.pilot_planning import build_pilot_plan


_REASONS = {
    "protocol_and_test_references_not_locked": "尚未提供绑定先导报告与独立参考指纹的冻结方案",
    "independent_dev_references_incomplete": "开发截点的独立参考尚未齐备",
    "review_originals_not_replayed": "须从独立初标 CSV 和必要的仲裁表复算本轮共识",
    "selection_review_report_not_verified": "选样批次须用 --expected-report-sha256 核对独立留存的一致性报告摘要和整批盲标产物",
    "reference_consensus_unverified": "部分参考缺少可核对的双人初标或独立仲裁来源，相关统计仅供探索",
    "mixed_reference_protocols": "开发参考使用了多个标注协议版本，需统一口径后复核",
    "overlapping_review_roles": "同批记录中有人兼任初标与仲裁，需核对评阅人分工和原件",
    "invalid_selected_family_count": "方案须声明正整数 family_count，且不得超过所选截点数或留出病例族总数",
    "selected_scale_exceeds_family_capacity": "即使选择截点最多的病例族，也无法覆盖方案声明的截点数",
    "simulated_or_unknown_source": "模拟或来源未确认的归档仅用于流程检查",
    "empty_holdout": "所选范围没有可用于正式实验的留出病例族",
    "temporal_audit_incomplete": "存在时序审计缺失或失败的轨迹",
    "insufficient_paired_families_for_primary_variance": "可评估错误放行变化的病例族少于两个，无法估计族间方差",
    "insufficient_paired_families_for_routing_variance": "完成路由配对的病例族少于两个，无法估计族间方差",
    "request_budget_missing_or_insufficient": "尚无可覆盖候选规模默认请求上限的预算",
    "pilot_implementation_drift": "历史批次的实现指纹有差异，资源外推仅供情景分析",
    "missing_implementation_fingerprint": "缺少先导实现指纹",
    "execution_plan_not_verified": "尚未核对独立留存的开发执行计划摘要",
    "selected_scale_not_budgeted": "所选规模与预算不匹配",
    "selected_scale_exceeds_holdout": "所选截点数超出清单中的留出截点数",
    "unconfirmed_http_attempts": "历史请求账本仍有未确认的请求",
    "missing_reviewer_approval": "方案中缺少明确的复核批准声明",
}


def _describe_pair(stats, *, percentage=False):
    if not stats["eligible_families"]:
        return "目前没有可用于估计配对差的病例族。"
    unit, factor = (" 个百分点", 100) if percentage else (" 次", 1)
    delta = stats["mean_family_difference"] * factor
    sd = stats["between_family_sd"]
    spread = "族间标准差无法估计" if sd is None else f"族间标准差为 {sd * factor:.2f}{unit}"
    return f"族均配对差为 {delta:.2f}{unit}，{spread}。"


def _reference_lines(plan):
    analysis = plan["reference_analysis"]
    overall = analysis["overall"]
    bootstrap = analysis["bootstrap"]

    def estimate(stats, factor=100):
        if stats["mean_family_difference"] is None:
            return "不可估"
        point = f"{stats['mean_family_difference'] * factor:.2f}"
        if stats["ci_low"] is None:
            return point + "（区间不可估）"
        note = "（各族差值相同）" if stats["constant_family_differences"] else ""
        return point + f" [{stats['ci_low'] * factor:.2f}, {stats['ci_high'] * factor:.2f}]" + note

    lines = ["", "## 开发参考配对分析", ""]
    if replay := plan.get("review_replay"):
        kappa = replay["cohens_kappa"]
        lines.append(
            f"用 {len(replay['rater_sha256'])} 份初标原件复算，逐字节重现 {replay['scenario_count']} 条共识。"
            f"原件覆盖范围内共有 {replay['disputed_count']} 个争议截点，"
            f"流程标签原始一致率为 {replay['raw_agreement'] * 100:.1f}%，"
            f"专科集合平均 Jaccard 为 {replay['specialist_mean_jaccard']:.4f}，"
            + (f"Cohen’s κ 为 {kappa:.4f}。" if kappa is not None else "整体 Cohen’s κ 不适用。")
            + "评阅人身份与独立性仍需人工确认。"
        )
        if report_hash := replay.get("agreement_report_sha256"):
            lines.append(f"四份归档产物与原件复算结果逐字节一致。一致性报告与独立留存的 SHA-256 匹配 `{report_hash}`。")
    else:
        lines.append("本次仅核对提供的参考记录，未从初标原件复算共识。")
    lines.extend([
        "",
        f"归档中 {plan['scenario_count'] - plan['annotated_scenarios']} 个截点缺少参考，未用于以下分析。"
        "错误放行限参考应补件或暂缓的截点，过度保守限参考可审阅的截点。两项均按 B2 减 B3 计，"
        "正值表示 B3 的该类错误较少。错误计数包含通过时序复核且有有效意见的部分完成输出。"
        "无有效意见时，系统兜底暂缓仍计为无可用输出。",
        "",
        "| 指标 | 计划截点 | B2 错误 / 有输出 | B3 错误 / 有输出 | 部分完成 / 失败 | 时序未通过 | 完整配对 / 族 | 族均差及 95% 区间（百分点） |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    bounds = []
    for key, name in (("false_pass", "错误放行"), ("over_deferral", "过度保守")):
        stats = overall[key]
        counts = stats["status_counts"]
        b2, b3 = stats["B2"], stats["B3"]
        lines.append(
            f"| {name} | {stats['planned_scenarios']} | {b2['observed_errors']} / {b2['observed_outputs']} | "
            f"{b3['observed_errors']} / {b3['observed_outputs']} | {counts.get('incomplete', 0)} / {counts.get('failed', 0)} | "
            f"{stats['audit_excluded']} | {stats['paired_scenarios']} / {stats['eligible_families']} | {estimate(stats)} |"
        )
        if stats["unpaired_scenarios"]:
            limits = stats["planned_difference_bounds"]
            bounds.append(f"{name}有 {stats['unpaired_scenarios']} 个未配对截点，"
                          f"全计划分母下的族均差范围为 {limits['low'] * 100:.2f} 至 {limits['high'] * 100:.2f} 个百分点。")
    if bounds:
        lines.extend(["", "将每个未配对截点的差分别设为 −1 和 +1，保留整族缺失的病例族。"
                      + "".join(bounds) + "这些极端假设用于检验缺失的影响，不代表置信区间。"])
    routing = overall["routing"]
    lines.extend([
        "",
        f"路由与必要专科覆盖使用同一组 {routing['paired_scenarios']} 个截点、{routing['eligible_families']} 个病例族。"
        f"必要专科共 {routing['required_roles']} 项，B3 选中 {routing['B3_hits']} 项，A3 选中 {routing['A3_hits']} 项。"
        f"召回差（B3 减 A3，百分点）为 {estimate(routing['B3_minus_A3_recall'])}，"
        f"调用差（A3 减 B3，次）为 {estimate(routing['A3_minus_B3_agent_calls'], 1)}。"
        "未预设覆盖率可接受差距时，不能据此声称覆盖率保持。",
        "",
        "配对分析仅纳入两侧均完成、有决定且时序复核通过的截点。族内先平均，病例族等权。"
        f"按整族有放回重抽 {bootstrap['resamples']} 次，随机种子 {bootstrap['seed']}，取 2.5% 和 97.5% 分位点。"
        "少于两个可评病例族不报告区间，小样本区间仅供描述。各族差值完全相同时，重抽样无法反映未见变异，"
        "零宽区间不能证明等效或支持缩减样本量。每臂计划与可评分母、双向错误数和按来源、"
        "触发事件、参考标签的分层结果见 pilot_plan.json 的 reference_analysis。",
    ])
    return lines


def _cell_lines(cells):
    names = {"observation": "观察", "imaging": "影像", "treatment": "治疗", "follow_up": "随访"}
    lines = [
        "", "## 按触发事件和可见病史核对执行情况", "",
        "病史长度包含触发事件。每族一个截点，每个截点有六条独立轨迹。"
        "前三个计数列按截点统计，轨迹状态取最后一次尝试。累计请求包含重试、重跑和未确认预留。",
        "", "| 触发事件及可见事件数 | 计划 | 六条均完成 | A3 和 B3 均完成 | 轨迹完成 / 部分 / 失败 | 累计请求 | 未确认 | 累计秒 | 失败角色调用及次数 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in cells:
        states, usage = row["trajectory_status_counts"], row["cumulative_usage"]
        errors = "、".join(f"`{k}` × {v}" for k, v in sorted(row["failed_role_calls"].items())) or "无"
        lines.append(
            f"| {names[row['trigger_event_type']]} · {row['history_band']} | {row['planned_scenarios']} | "
            f"{row['all_completed_scenarios']} | {row['a3_b3_completed_scenarios']} | "
            f"{states.get('completed', 0)} / {states.get('incomplete', 0)} / {states.get('failed', 0)} | "
            f"{usage['llm_calls']} | {row['unconfirmed_http_attempts']} | {usage['wall_clock_ms'] / 1000:.3f} | {errors} |"
        )
    lines.extend([
        "", "错误码只统计保留轨迹中最终失败的角色调用，已通过重试恢复的调用不计为失败。"
        "没有可核对错误码的失败计为 unclassified。A3 和 B3 均完成只说明执行状态，计算召回差还需要时序审计和必要专科参考。"
        "各格的 token 回执数及已知小计见 pilot_plan.json 的 execution_by_cell。",
    ])
    return lines


def render_report(plan):
    gate = plan["unseal_gate"]
    costs, latest = plan["cumulative_usage"], plan["latest_usage"]
    primary = plan["primary_B2_minus_B3_false_pass"]
    routing = plan["routing_A3_minus_B3_agent_calls"]
    states = plan["trajectory_status_counts"]
    precision = plan["precision"]
    elapsed = plan["attempt_time_per_scenario_ms"]
    sd = f"为 {elapsed['sd'] / 1000:.2f} 秒" if elapsed["sd"] is not None else "无法估计"
    role_limits = {cfg["max_output_tokens"] for cfg in plan["settings"]["role_models"].values()}
    limits = sorted(role_limits) if role_limits else [plan["settings"]["max_output_tokens_per_request"]]
    bound = precision["paired_half_width_upper_at_full_coverage"]
    feasibility = (f"即便全部留出病例族都能配对，按标准差上界计算的半宽仍为 {bound * 100:.1f} 个百分点。"
                   if bound is not None and bound > precision["target_half_width"] else "")
    result = "继续封存" if gate["blockers"] else "可提交独立复核"
    review = plan.get("review_provenance")
    coverage = (f"有参考记录 {plan['annotated_scenarios']} 个截点，其中 {review['consensus_records']} 个"
                f"具备双人共识来源记录，涉及 {review['protocol_count']} 个标注协议版本。"
                "来源字段须与初标和仲裁原件另行核对。" if review else "独立参考覆盖 0 个截点。")
    lines = [
        "# G05 开发集先导与正式实验规模测算", "",
        f"**测试集{result}。** 本次只核验开发集，共 {plan['family_count']} 个病例族、"
        f"{plan['scenario_count']} 个截点，{coverage}测试集评估 0 次。"
        "本报告仅供规划与独立复核，不授予运行权限。",
        "",
        *[f"- {_REASONS.get(reason, reason)}" for reason in gate["blockers"]],
        "", "## 可评估范围", "",
        f"末次结果共 {plan['latest_trajectory_count']} 条独立轨迹，完成 {states.get('completed', 0)} 条，"
        f"部分完成 {states.get('incomplete', 0)} 条，失败 {states.get('failed', 0)} 条。"
        f"时序复核通过 {plan['temporal_audit_passed']} 条，覆盖 {plan['verified_model_inputs']} 份模型输入。"
        "B2 与 B3 共用轨迹，按方法分别读数，成本只计一次。",
        "", "| 方法 | 完成 | 部分完成 | 失败 |", "| --- | ---: | ---: | ---: |",
    ]
    for mid, counts in plan["method_status_counts"].items():
        lines.append(f"| {mid} | {counts.get('completed', 0)} | {counts.get('incomplete', 0)} | {counts.get('failed', 0)} |")
    lines.extend([
        "", "建议以参考应补件或暂缓的截点为分母，比较 B2 与 B3 的错误放行。"
        f"已标注的该类截点有 {primary['planned_reference_non_ready']} 个，完整配对 {primary['paired_scenarios']} 个，"
        f"涉及 {primary['eligible_families']} 个病例族。"
        "配对差按 B2 减 B3 计算，先在族内取均值，再对病例族等权平均。失败和缺失输出保留在计划分母中。"
        + _describe_pair(primary, percentage=True),
        "",
        f"路由对照采用 A3 减 B3 的角色调用数，要求双方均完成且通过时序审计。"
        f"满足条件的有 {routing['paired_scenarios']} 个截点、{routing['eligible_families']} 个病例族。"
        + _describe_pair(routing) + "角色调用数无法单独证明专科覆盖率或错误放行率。",
        *(_reference_lines(plan) if "reference_analysis" in plan else []),
        "", "## 请求与用量", "",
        "| 口径 | HTTP 尝试 | 请求内重试 | 已知输入 token | 输入回执 | 已知输出 token | 输出回执 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for label, meter in (("含重复执行的累计账本", costs), ("最终保留轨迹", latest)):
        lines.append(f"| {label} | {meter['llm_calls']} | {meter['retry_count']} | {meter['known_prompt_tokens']:,} | "
                     f"{meter['prompt_usage_requests']} | {meter['known_completion_tokens']:,} | {meter['completion_usage_requests']} |")
    lines.extend([
        "", f"累计 {plan['attempt_count']} 次轨迹尝试，用时合计 {costs['wall_clock_ms'] / 1000:,.3f} 秒。"
        f"每截点累计用时均值 {elapsed['mean'] / 1000:.2f} 秒，样本标准差{sd}。"
        "缺回执的用量保留为未知。时间按尝试起止计算，批次间等待另计。",
        "", "## 规模情景", "",
        f"沿用历史模型和重试设置，每请求输出上限为 {' / '.join(map(str, limits))} token。"
        f"以本次 {plan['scenario_count']} 个先导截点的平均累计消耗线性外推。默认请求上限按每条轨迹的最大调用次数和重试配置计算。"
        "实际开销受资料长度、失败重跑和模型设置影响。",
        "", "| 截点 | 重复 | 估计 HTTP 尝试 | 默认请求上限 | 估计执行小时 |",
        "| ---: | ---: | ---: | ---: | ---: |",
    ])
    for row in plan["projections"]:
        lines.append(f"| {row['scenario_count']} | {row['repeat_count']} | {row['projected_http_attempts']:,} | "
                     f"{row['default_request_limit']:,} | {row['projected_attempt_seconds']/3600:.2f} |")
    lines.extend([
        "", "## 估计精度", "",
        f"以 95% 正态近似区间、目标半宽 {precision['target_half_width'] * 100:.1f} 个百分点为例，按 (1.96 × 标准差 / 半宽)² 向上取整。"
        f"单一比例采用标准差上界 0.5，需 {precision['worst_case_single_proportion_families']} 个独立病例族。"
        f"二元配对差在 −1 至 1 之间，采用标准差上界 1，需 {precision['worst_case_paired_difference_families']} 个可评估病例族。"
        f"所选清单范围含开发集 {plan['scope_dev_families']} 族、{plan['scope_dev_scenarios']} 个截点，"
        f"留出集 {precision['available_holdout_families']} 族、{precision['available_holdout_scenarios']:,} 个截点。"
        f"{feasibility}满足主终点分母条件的实际数量待确认。",
        "", "这些数值用于评估目标精度的可行性。同族截点和重复运行共享病例族，独立样本数按族计算。"
        "正式规模还需结合先导方差、标注覆盖及实际预算确定。",
        "", f"先导计划 SHA-256 `{gate['pilot_plan_sha256']}`。计算时剔除 unseal_gate，并对规范化 JSON 取摘要。"
        "来源指纹、配对差和请求预算见 [pilot_plan.json](pilot_plan.json)。",
    ])
    if selection := plan.get("dev_selection"):
        lines.extend([
            "", "## 开发选样核对", "",
            f"归档与选样清单逐截点对应，每个病例族仅取一个截点。选样清单 SHA-256 "
            f"`{selection['selection_sha256']}`。选样方案和所选截点清单的摘要见 pilot_plan.json 的 dev_selection。"
            "本项仅核对选样范围和清单指纹。请另用 scripts/prepare_acrin_pilot.py verify 重放抽样并逐字节核对两份评阅包。",
        ])
        if "request_limit" in selection:
            lines.extend(["", f"选样与限额摘要为 `{digest(selection)}`，请与预检时留存的 run_binding_sha256 比对。",
                          "", f"累计登记 {costs['llm_calls']:,} 次请求，上限为 {selection['request_limit']:,} 次，"
                          f"剩余 {selection['request_limit'] - costs['llm_calls']:,} 次。"
                          f"其中 {costs['llm_calls'] - latest['llm_calls']:,} 次来自已被替代的轨迹尝试。"
                          f"全批有 {plan['unconfirmed_http_attempts']:,} 次预留尚未确认，均计入累计额度。"])
    if plan.get("execution_plan_sha256"):
        status = "已核对" if plan["external_execution_plan_checked"] else "尚未核对"
        lines.extend(["", f"开发执行计划摘要为 `{plan['execution_plan_sha256']}`。{status}独立留存的预检摘要。"
                      "已核对保留轨迹的请求配置。被替代的尝试仅保留累计账目，费用仍需对照服务方账单。"])
    if plan.get("failed_before_http"):
        lines.extend(["", f"最终保留的轨迹中，{plan['failed_before_http']:,} 次角色调用在发送前失败。"
                      "这些调用计入角色失败数，未占用模型 HTTP 请求额度。"])
    if plan.get("execution_by_cell"):
        lines.extend(_cell_lines(plan["execution_by_cell"]))
    if selected := gate.get("selected_scale"):
        message = ("在这一假设下可达到目标半宽。" if selected["meets_worst_case_precision"]
                   else "最保守假设下无法保证目标半宽。须结合可评估族数与方差依据复核精度。")
        lines.extend([
            "", "## 已声明的正式规模", "",
            f"方案选择 {selected['scenario_count']} 个截点、{selected['family_count']} 个独立病例族。"
            f"假设全部可配对，按标准差上界测算的半宽为 "
            f"{selected['paired_half_width_upper_at_full_coverage'] * 100:.1f} 个百分点。{message}",
        ])
    return "\n".join(lines) + "\n"


def publish_plan(output_dir, plan):
    """Publish both files as a unit and allow a byte-identical replay."""
    if output_dir.is_symlink():
        raise ValueError("先导报告目录不能是符号链接。")
    if inside_frozen_cohort(output_dir):
        raise ValueError("先导报告必须保存在冻结目录之外。")
    files = {"pilot_plan.json": json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n",
             "pilot_report.md": render_report(plan)}
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output_dir.parent) as staging:
        directory = Path(staging) / "report"
        directory.mkdir(mode=0o700)
        for name, value in files.items():
            path = directory / name
            path.write_bytes(value.encode())
            path.chmod(0o600)
        try:
            directory.rename(output_dir)
        except OSError:
            if output_dir.is_symlink() or not output_dir.is_dir():
                raise
            if (set(files) != {p.name for p in output_dir.iterdir()}
                    or any(p.is_symlink() or not p.is_file() for p in output_dir.iterdir())
                    or any((output_dir / name).read_bytes() != value.encode() for name, value in files.items())):
                raise ValueError("目标已有其他结果，请指定新的先导报告目录。") from None


def main():
    parser = argparse.ArgumentParser(description="仅使用开发集配对归档，估算正式实验用量、配对精度并检查封存条件。")
    parser.add_argument("--cohort", type=Path, required=True, help="冻结清单目录")
    parser.add_argument("--scope-manifest", type=Path, help="从父清单按完整病例族筛选的场景子集")
    parser.add_argument("--selection", type=Path, help="要求开发配对归档完整覆盖所给 selection.json 中的选样截点")
    parser.add_argument("--expected-selection-sha256", help="独立留存的开发选样清单原始文件 SHA-256")
    parser.add_argument("--expected-run-binding-sha256", help="独立留存的选样与限额预检摘要")
    parser.add_argument("--expected-execution-plan-sha256", help="独立留存的开发执行计划摘要")
    parser.add_argument("--archives", nargs="+", type=Path, required=True, help="一份或多份 llm_paired_results.json")
    parser.add_argument("--annotations", type=Path, help="绑定材料指纹的开发集独立参考")
    parser.add_argument("--review-tasks", type=Path, help="从原件复算共识时使用的开发集盲标任务 JSONL")
    parser.add_argument("--rater-csv", type=Path, action="append", help="独立初标原件，按标注人重复传入")
    parser.add_argument("--adjudication-csv", type=Path, help="存在分歧时使用的本轮已填仲裁表")
    parser.add_argument("--expected-report-sha256", help="用独立留存的一致性报告摘要复核共识同目录中的四份盲标产物")
    parser.add_argument("--scenarios", type=int, nargs="+", default=[60, 100], help="测算的截点数量，默认 60 和 100")
    parser.add_argument("--repeats", type=int, default=1, help="每截点的计划重复次数")
    parser.add_argument("--target-half-width", type=float, default=.10, help="95%% 区间目标半宽，默认 0.10")
    parser.add_argument("--request-budget", type=int, help="可用于候选规模的总请求上限")
    parser.add_argument("--protocol", type=Path, help="已冻结统计方案的 JSON 声明，仅核对指纹与字段")
    parser.add_argument("--require-review-ready", action="store_true", help="封存条件仍有缺项时，生成报告并返回 3")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        plan = build_pilot_plan(args.cohort, args.archives, planned_scenarios=args.scenarios, repeats=args.repeats,
                                target_half_width=args.target_half_width, request_budget=args.request_budget,
                                annotations_path=args.annotations, protocol_path=args.protocol,
                                scope_manifest=args.scope_manifest, review_tasks_path=args.review_tasks,
                                selection_path=args.selection, expected_selection_sha256=args.expected_selection_sha256,
                                expected_run_binding_sha256=args.expected_run_binding_sha256,
                                expected_execution_plan_sha256=args.expected_execution_plan_sha256,
                                rater_csvs=args.rater_csv, adjudication_csv=args.adjudication_csv,
                                expected_report_sha256=args.expected_report_sha256)
        publish_plan(args.output_dir, plan)
    except APIError:
        parser.error("请核对开发参考的材料指纹、可见证据与冲突引用。")
    except (OSError, RuntimeError):
        parser.error("无法读取原件或发布报告，请检查输入文件、目录权限和符号链接。")
    except (KeyError, TypeError, AttributeError, OverflowError):
        parser.error("先导归档或清单格式无效，请核对输入。")
    except ValueError as exc:
        parser.error(str(exc))
    print(f"{plan['family_count']} 个病例族，{plan['scenario_count']} 个开发截点，"
          f"累计 {plan['cumulative_usage']['llm_calls']} 次 HTTP 尝试，测试集状态 {plan['unseal_gate']['status']}。")
    return 3 if args.require_review_ready and plan["unseal_gate"]["status"] == "locked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
