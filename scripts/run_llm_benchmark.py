"""Run G01 real-LLM smoke validation or paired LLM ablation experiments (Plan G01 / G04).

Reads API key from environment variable (default: MDT_LLM_API_KEY) so secrets never
appear in shell history, manifest JSON, or reproduction artifacts.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError
from dotenv import dotenv_values

from mdt_demo.api_schemas import APIError
from mdt_demo.research.acrin_timing import require_visible_registration
from mdt_demo.research.cohort_freeze import inside_frozen_cohort, replay_frozen_split
from mdt_demo.research.cohort_split import scenario_manifest_lines
from mdt_demo.research.engine import WorkflowError
from mdt_demo.research.experiments import digest, encoded, load_cases
from mdt_demo.research.llm_benchmark import (
    evaluate_llm_ablation_matrix,
    g01_request_plan,
    run_g01_smoke_suite,
    rule_hint_settings,
    trajectory_order,
)
from mdt_demo.research.llm_checkpoint import (
    RESULTS, BatchPaused, TrajectoryCheckpoint, build_plan, check_selection_checkpoint, open_checkpoint, request_guard,
)
from mdt_demo.research.provider import RunLLM, default_response_format, is_deepseek_endpoint, prompt_version
from mdt_demo.research.role_models import (
    RoleLLMDispatcher, _role_overrides, check_role_retries, credentials_absent, load_role_configs,
    resolve_role_configs, role_model_metadata,
)
from mdt_demo.research.provider_config import LLMConfigInput, ProviderError, public_dns_routing
from mdt_demo.research.schemas import MAX_TRANSPORT_RETRIES


def _format_known_usage(suite: dict) -> str:
    return (
        f"已知Token(输入/输出)={suite['known_prompt_tokens']}({suite['prompt_usage_requests']}/{suite['llm_calls']})/"
        f"{suite['known_completion_tokens']}({suite['completion_usage_requests']}/{suite['llm_calls']})"
    )


def _paired_inputs(args, *, selection=None):
    if args.frozen_cohort is not None:
        cases, manifest, rows = replay_frozen_split(args.frozen_cohort, args.cohort_input, args.split_filter)
        manifest_bytes = (args.frozen_cohort / "dataset_manifest.json").read_bytes()
        if json.loads(manifest_bytes) != manifest:
            raise ValueError("复核期间队列清单发生变化，请使用同一份冻结目录。")
        selected_bytes = "".join(scenario_manifest_lines(rows)).encode("utf-8")
        dataset = {
            "source": "frozen_cohort",
            "split_filter": args.split_filter,
            "dataset_manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "scenario_manifest_sha256": manifest["scenario_manifest_sha256"],
            "selected_scenario_manifest_sha256": hashlib.sha256(selected_bytes).hexdigest(),
            "cohort_family_count": manifest["family_count"],
            "cohort_scenario_count": manifest["scenario_count"],
            "selected_family_count": len({row["case_family_id"] for row in rows}),
            "selected_scenario_count": len(rows),
        }
    else:
        source = args.source or "seed"
        if (source == "seed") != (args.input is None):
            raise ValueError("外部来源必须提供 --input，seed 来源无需文件")
        cases, dataset = load_cases(source, args.input, 3 if args.max_cases is None else args.max_cases)
        rows = [
            {"scenario_id": f"{case.case_id}:v{case.version}:{event.event_id}",
             "case_id": case.case_id, "case_version": case.version, "trigger_event_id": event.event_id}
            for case in cases
            for event in (case.timeline if args.triggers == "all" else case.timeline[-1:])
        ]
    scenario_filter = list(dict.fromkeys(getattr(args, "scenario_id", None) or []))
    if selection is not None:
        scenario_filter = [row["scenario_id"] for row in rows if row["scenario_id"] in selection.ids]
        if (not scenario_filter or dataset["dataset_manifest_sha256"] != selection.design["dataset_sha256"]
                or dataset["scenario_manifest_sha256"] != selection.design["parent_scenarios_sha256"]):
            raise ValueError("冻结父清单与开发选样不符。")
    if scenario_filter:
        available = {row["scenario_id"] for row in rows}
        unknown = [sid for sid in scenario_filter if sid not in available]
        if unknown:
            raise ValueError(f"指定的截点不在当前所选范围内：{', '.join(unknown)}")
        wanted = set(scenario_filter)
        rows = [row for row in rows if row["scenario_id"] in wanted]
        if args.frozen_cohort is not None:
            selected_bytes = "".join(scenario_manifest_lines(rows)).encode("utf-8")
            dataset = {
                **dataset,
                "selected_scenario_manifest_sha256": hashlib.sha256(selected_bytes).hexdigest(),
                "selected_family_count": len({row["case_family_id"] for row in rows}),
                "selected_scenario_count": len(rows),
                "scenario_filter": scenario_filter,
            }
        else:
            dataset = {**dataset, "scenario_filter": scenario_filter}
    dataset = {**dataset, "selected_scenario_count": len(rows)}
    if not rows:
        raise ValueError("所选队列没有可执行的截点。")
    if selection is not None:
        dataset["dev_selection"] = selection.run_binding(rows, args.max_requests)
    cases_by_version = {(case.case_id, case.version): case for case in cases}
    planned = [(row, cases_by_version[row["case_id"], row["case_version"]]) for row in rows]
    # Check the entire selected batch before acquiring DNS, provider, or checkpoint resources.
    for row, case in planned:
        require_visible_registration(case, row["trigger_event_id"])
    return dataset, planned


def _selected_inputs(args, *, bind_execution=False):
    """Read one pinned draw and verify the actual inputs before any provider setup."""
    from mdt_demo.research.pilot_planning import _dev_selection, _development_index

    if args.selection.is_symlink() or not args.selection.is_file():
        raise ValueError("选样清单应为独立文件。")
    if args.output_dir is not None and (
        inside_frozen_cohort(args.output_dir) or args.output_dir.resolve().is_relative_to(args.selection.resolve().parent)
    ):
        raise ValueError("批次输出目录应与选样材料分开。")
    if args.role_config is not None and not bind_execution:
        check_role_retries(args.role_config, args.transport_retries)
    scope = _development_index(args.frozen_cohort, args.scope_manifest)
    selection = _dev_selection(args.selection, args.expected_selection_sha256, scope)
    dataset, planned = _paired_inputs(args, selection=selection)
    run_sha = digest(dataset["dev_selection"])
    if args.expected_run_binding_sha256 is not None and args.expected_run_binding_sha256.lower() != run_sha:
        raise ValueError("运行选样和请求限额与预检摘要不一致。")
    bounds = selection.design["request_bounds"]
    quota = selection.design["coverage_with_reserve"]
    summary = {
        "protocol_version": "acrin-dev-run-check-v1", **dataset["dev_selection"],
        "run_binding_sha256": run_sha,
        "family_count": dataset["selected_family_count"], "scenario_count": len(planned),
        "algorithm": selection.design["algorithm"],
        "by_trigger": quota["by_trigger"], "by_history": quota["by_history"],
        "request_bounds": bounds, "covers_routed_bound": args.max_requests >= bounds["routed_request_bound"],
        "provider_requests_sent": 0, "test_scenarios_evaluated": 0,
    }
    return dataset, planned, summary


def _paired_plan(args, config, thinking_mode, role_configs, dataset, planned, *, bind_execution=False):
    mode = role_configs["general_reviewer"].response_format_mode if role_configs else args.json_mode
    model = {
        "model": config.model, "provider": config.provider, "base_url": config.base_url,
        "response_format_mode": mode, "thinking_mode": thinking_mode,
        "prompt_version": prompt_version(mode), "temperature": config.temperature,
        "max_output_tokens_per_request": config.max_output_tokens, "timeout_seconds": config.timeout_seconds,
        "interleave_methods": args.interleave, "interleave_seed": args.interleave_seed,
        **rule_hint_settings(args.rule_hints), **role_model_metadata(role_configs),
    }
    if bind_execution:
        from mdt_demo.research.llm_benchmark import SYSTEM_PROMPT, _GeneralReviewOutput
        from mdt_demo.research.schemas import AgentOutput

        model["execution_controls"] = {
            "sleep_seconds": float(args.sleep_seconds), "public_dns": args.public_dns,
            "system_prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
            "general_schema_sha256": digest(_GeneralReviewOutput.model_json_schema()),
            "specialist_schema_sha256": digest(AgentOutput.model_json_schema()),
        }
    planned = [
        ({**row, "trajectory_execution_order": trajectory_order(
            case, row["trigger_event_id"], interleave=args.interleave, seed=args.interleave_seed,
            repeat_index=args.repeat_index)}, case)
        for row, case in planned
    ]
    if args.transport_retries != 1:
        model["transport_retries"] = args.transport_retries
    return build_plan(dataset, planned, model, args.repeat_index, Path(__file__).resolve())


def _prepare_execution(args, dataset, planned, summary):
    """Read a role file once. Resolve keys from this same snapshot only after the public check."""
    from mdt_demo.research.pilot_execution import execution_plan

    overrides = _role_overrides(args.role_config) if args.role_config is not None else {}
    roles, issues = resolve_role_configs(overrides, defaults=vars(args), environ=None)
    if issues:
        raise ValueError("开发执行设置无效。")
    reviewer = roles["general_reviewer"]
    plan, snapshots = _paired_plan(args, reviewer.config, reviewer.thinking_mode, roles,
                                   dataset, planned, bind_execution=True)
    public = execution_plan(plan)
    fingerprint = digest(public)
    if (args.expected_execution_plan_sha256 is not None
            and args.expected_execution_plan_sha256.lower() != fingerprint):
        raise ValueError("开发执行设置与预期不符。")
    plan["execution_plan_sha256"] = fingerprint
    summary.update(execution_plan=public, execution_plan_sha256=fingerprint, credentials_checked=False)
    return overrides, (plan, snapshots)


def _run_paired(args, config, thinking_mode, role_configs, dataset, planned, *, prepared=None):
    plan, snapshots = prepared or _paired_plan(args, config, thinking_mode, role_configs, dataset, planned)
    options = {"request_guard": request_guard(plan)} if prepared else {}

    def create_llm():
        if role_configs:
            return RoleLLMDispatcher(role_configs, llm_class=RunLLM, **options)
        return RunLLM(
            config,
            response_format_mode=args.json_mode,
            transport_retries=args.transport_retries,
        )

    probe = create_llm()
    try:
        plan["execution_source"] = probe.execution_source
    finally:
        probe.close()
    with open_checkpoint(args.output_dir, plan, args.resume, args.max_requests) as (db, budget):
        checkpoint = TrajectoryCheckpoint(db, args.output_dir, plan, budget, args.max_trajectories, args.retry_failed)
        checkpoint.publish_status("running")
        try:
            for scenario, (_, case) in zip(plan["scenarios"], planned, strict=True):
                sid = scenario["scenario_id"]
                existing = db.execute("SELECT 1 FROM matrices WHERE scenario=?", (sid,)).fetchone()
                if existing and not args.retry_failed:
                    continue
                matrix = evaluate_llm_ablation_matrix(
                    case, scenario["trigger_event_id"], lambda: checkpoint.bind_llm(create_llm()),
                    trajectory_runner=lambda trajectory, run: checkpoint.run(sid, trajectory, run),
                    sleep_seconds=args.sleep_seconds, interleave=args.interleave, interleave_seed=args.interleave_seed,
                    repeat_index=args.repeat_index, rule_hints=args.rule_hints, role_configs=role_configs,
                )
                matrix.update(
                    frozen_case=snapshots[sid], frozen_input_sha256=scenario["frozen_input_sha256"],
                    case_family_id=scenario["case_family_id"],
                )
                checkpoint.save_matrix(sid, matrix)
        except BatchPaused as exc:
            reason = str(exc)
            checkpoint.publish_status("paused", reason)
            if reason == "execution_plan_mismatch":
                print("请求与开发执行计划不符，已暂停本批。请保留原件核对设置和实现，勿直接重试。")
            elif "dev_selection" in dataset:
                print(f"开发选样批次暂停（{reason}）。累计请求上限已固定。"
                      "如额度尚有剩余，可用原参数加 --resume 续跑，必要时加 --retry-failed。")
            else:
                print(f"{args.output_dir} · 批次暂停（{reason}），续跑使用 --resume；"
                      "失败或中断轨迹使用 --retry-failed，调整总请求上限使用 --max-requests。")
            return 3
        except KeyboardInterrupt:
            checkpoint.publish_status("paused", "keyboard_interrupt")
            print("运行已中断，可使用 --resume --retry-failed 继续。")
            return 130
        status, suite = checkpoint.publish_results()
        label = "完成" if status == "completed" else "完成（含失败轨迹）"
        print(f"{args.output_dir / RESULTS} · {len(planned)} 个截点{label} · {_format_known_usage(suite)}。")
        return 0 if status == "completed" else 1


def _bound_smoke(args, parser):
    """Bind public settings before consulting secrets, resolving DNS or claiming a run directory."""
    from mdt_demo.research.smoke_evidence import EvidenceError, JOURNAL, REPORT, record_smoke
    from mdt_demo.research.smoke_plan import smoke_plan
    from mdt_demo.research.smoke_replay import verify_smoke

    try:
        overrides = _role_overrides(args.role_config) if args.role_config else {}
        roles, issues = resolve_role_configs(overrides, defaults=vars(args), environ=None)
        if issues:
            parser.error("请核对 G01 的公开模型设置与角色参数。")
        plan = smoke_plan(roles, public_dns=args.public_dns, sleep_seconds=args.sleep_seconds)
        fingerprint = digest(plan)
        if args.expected_smoke_plan_sha256 is not None and args.expected_smoke_plan_sha256.lower() != fingerprint:
            parser.error("G01 公开参数、实现或请求计划与独立摘要不一致。")
        if args.check_smoke:
            print(json.dumps({"plan": plan, "plan_sha256": fingerprint, "http_attempts_made": 0,
                              "credentials_checked": False}, ensure_ascii=False, sort_keys=True, allow_nan=False))
            return 0
        if (args.output_dir.exists() or args.output_dir.is_symlink() or inside_frozen_cohort(args.output_dir)):
            parser.error("G01 留证须使用冻结队列外的全新目录。")
        environ = os.environ
        if args.env_file is not None:
            if not args.env_file.is_file():
                parser.error("指定的 --env-file 文件不存在。")
            environ = {**dotenv_values(args.env_file), **os.environ}
        roles, issues = resolve_role_configs(overrides, defaults=vars(args), environ=environ)
        if issues:
            parser.error("G01 凭据缺失或参数无效。")
        sha = record_smoke(args.output_dir, roles, expected_plan_sha256=fingerprint,
                           public_dns=args.public_dns, sleep_seconds=args.sleep_seconds)
        result = verify_smoke(args.output_dir / JOURNAL, expected_plan_sha256=fingerprint,
                              report=args.output_dir / REPORT)
        if result["evidence_sha256"] != sha:
            parser.error("本轮 G01 留证文件与首次写入的内容不符。")
    except (EvidenceError, OSError, ValueError, TypeError, LookupError, RuntimeError, ArithmeticError,
            AttributeError, ProviderError):
        parser.exit(2, "G01 计划、参数或留证核对失败。如已有记录，请先核对请求和回执，勿直接重跑。\n")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False))
    return 0 if result["connection_passed"] and result["all_scenarios_completed"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="执行计划书 G01 真实模型兼容性联调或配对 LLM 消融基准（不泄露密钥）。"
    )
    parser.add_argument("--base-url", help="OpenAI 兼容服务端点，如 https://api.openai.com/v1")
    parser.add_argument("--model", help="目标模型标识")
    parser.add_argument("--provider", default="openai-compatible", help="提供方标签（仅用于记录）")
    parser.add_argument("--api-key-env", default="MDT_LLM_API_KEY", help="存放密钥的环境变量名")
    parser.add_argument("--env-file", type=Path, help="可选的本机 .env 文件；进程环境变量优先")
    parser.add_argument("--temperature", type=float, default=0.0)
    parser.add_argument("--max-tokens", type=int, default=None,
                        help="单次输出 token 上限（preflight/smoke 默认 800；paired 默认 2000 以避免多事件截断）")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--transport-retries", type=int, default=1,
                        help="传输层异常（connect_error/timeout/429/5xx）重试次数，范围 1–4（默认 1；结构校验重试始终固定为 1）")
    parser.add_argument("--json-mode", choices=["json_schema", "json_object"],
                        help="输出约束。默认使用 json_schema；DeepSeek 官方端点默认使用 json_object。")
    parser.add_argument("--sleep-seconds", type=float, default=0.5, help="相邻场景/方法组间限流间隔秒数")
    parser.add_argument("--mode", choices=["preflight", "smoke", "paired"], default="smoke",
                        help="preflight 仅在本地检查 G01 参数和请求上限，smoke 执行三场景联调，paired 执行配对消融")
    parser.add_argument("--source", choices=["seed", "tcia_nsclc_csv", "synthea_csv", "tcga_cbioportal_tsv", "research_json"])
    parser.add_argument("--input", type=Path, help="外部来源文件（paired 模式非 seed 来源必填）")
    parser.add_argument("--max-cases", type=int)
    parser.add_argument("--triggers", choices=["all", "latest"])
    parser.add_argument("--frozen-cohort", type=Path, help="paired 模式使用冻结清单的目录")
    parser.add_argument("--cohort-input", type=Path, action="append", default=[],
                        help="按冻结清单的来源顺序传入各非 seed 来源的本地文件，可重复")
    parser.add_argument("--split-filter", choices=["dev", "test"], help="运行冻结队列时必须指定开发集或测试集")
    parser.add_argument("--scope-manifest", type=Path, help="开发选样所属的完整病例族范围 JSONL")
    parser.add_argument("--selection", type=Path, help="已独立重放核验的开发选样清单 selection.json")
    parser.add_argument("--expected-selection-sha256", help="独立留存的选样原件 SHA-256")
    parser.add_argument("--expected-run-binding-sha256", help="核对预检时独立留存的选样与累计限额摘要")
    parser.add_argument("--check-selection", action="store_true",
                        help="仅离线核对开发选样、冻结输入和请求限额，输出汇总 JSON 后退出")
    parser.add_argument("--check-execution", action="store_true",
                        help="在开发选样预检上追加五角色、执行参数、提示、实现与环境核对，不读取密钥")
    parser.add_argument("--expected-execution-plan-sha256",
                        help="与独立留存的开发执行计划摘要比对，执行和续跑时均须沿用本批摘要")
    parser.add_argument("--check-smoke", action="store_true",
                        help="配合 --mode preflight，无凭据只读测算 G01 三场景计划，输出计划及摘要")
    parser.add_argument("--expected-smoke-plan-sha256",
                        help="核对独立留存的 G01 计划摘要，配合 --mode smoke 执行时逐请求留证")
    parser.add_argument("--output-dir", type=Path, help="除 --check-selection、--check-execution、--check-smoke 外必须提供")
    parser.add_argument("--resume", action="store_true", help="显式继续同一配对批次，复用已完成轨迹")
    parser.add_argument("--retry-failed", action="store_true", help="在 --resume 时重新尝试失败或中断轨迹")
    parser.add_argument("--max-requests", type=int, help="配对批次累计 HTTP 尝试硬上限，含重试及恢复前的用量")
    parser.add_argument("--max-trajectories", type=int, help="本次最多新运行的唯一轨迹数，达到后可续跑")
    parser.add_argument("--repeat-index", type=int, default=1, help="独立重复实验序号，默认 1，每次重复使用新目录")
    parser.add_argument("--interleave", action="store_true", help="按场景和重复序号确定性打乱配对轨迹执行顺序")
    parser.add_argument("--interleave-seed", type=int, help="配对轨迹顺序的随机种子（默认 2026）")
    parser.add_argument("--rule-hints", choices=["on", "off"], default="on", help="配对实验是否向模型提供规则提示")
    parser.add_argument("--role-config", type=Path, help="各角色的模型和凭据环境变量配置（JSON）")
    parser.add_argument("--public-dns", action="store_true",
                        help="先通过 HTTPS DoH 解析并校验目标主机的公网 IPv4，并在请求间轮转连接 IP")
    parser.add_argument("--scenario-id", action="append", default=[],
                        help="可选（paired 模式）：仅运行指定的场景编号（可重复传入，须位于当前所选范围内）")
    args = parser.parse_args()
    bind_execution = args.check_execution or args.expected_execution_plan_sha256 is not None
    args.check_selection = args.check_selection or args.check_execution
    draw_options = (args.selection, args.scope_manifest, args.expected_selection_sha256)
    selected_run = (bind_execution or args.check_selection or args.expected_run_binding_sha256 is not None
                    or any(value is not None for value in draw_options))
    bound_smoke = args.check_smoke or args.expected_smoke_plan_sha256 is not None
    if bound_smoke and (selected_run or args.mode != ("preflight" if args.check_smoke else "smoke")
                        or any(x is not None for x in (args.source, args.input, args.triggers, args.max_cases))):
        parser.error("G01 只读计划使用 --mode preflight --check-smoke，留证运行使用 --mode smoke，仅限内置三场景。")
    if not (args.check_selection or args.check_smoke) and args.output_dir is None:
        parser.error("需要 --output-dir。")
    if selected_run:
        if (not all(draw_options) or args.mode != "paired" or args.frozen_cohort is None
                or args.split_filter != "dev" or args.scenario_id):
            parser.error("开发选样需要 --mode paired、--frozen-cohort、--split-filter dev、--scope-manifest、"
                         "--selection 和 --expected-selection-sha256，不能手动指定 --scenario-id。")
        if args.repeat_index != 1 or args.transport_retries != 1 or args.max_requests is None:
            parser.error("开发选样须显式指定 --max-requests，重复序号和传输重试次数均为 1。")
        if args.check_selection and (args.resume or args.retry_failed):
            parser.error("--check-selection 不会打开检查点，请勿同时要求恢复批次。")
    if args.mode != "paired" and (args.interleave or args.interleave_seed is not None or args.rule_hints == "off"):
        parser.error("轨迹交错和规则提示消融需要 --mode paired。")
    if args.interleave_seed is None:
        args.interleave_seed = 2026
    if args.max_tokens is None:
        args.max_tokens = 2000 if args.mode == "paired" else 800
    if not 1 <= args.transport_retries <= MAX_TRANSPORT_RETRIES:
        parser.error(f"--transport-retries 必须在 1 与 {MAX_TRANSPORT_RETRIES} 之间。")
    if args.mode == "paired" and args.max_tokens < 1600:
        print(
            f"提示：当前 paired 模式 --max-tokens={args.max_tokens} 低于 1600，多事件（≥4）截点可能因达到输出上限而被截断；建议 >= 1600。",
            file=sys.stderr,
        )
    if args.mode != "paired" and (args.resume or args.retry_failed or args.repeat_index != 1 or
                                  args.max_requests is not None or args.max_trajectories is not None
                                  or args.scenario_id):
        parser.error("检查点、重复序号、截点过滤和预算参数需要 --mode paired。")
    if args.retry_failed and not args.resume:
        parser.error("--retry-failed 需要与 --resume 一起使用。")
    if args.repeat_index < 1 or any(n is not None and n < 0 for n in (args.max_requests, args.max_trajectories)):
        parser.error("重复序号应为正数，请求和轨迹上限必须大于或等于 0。")
    if args.frozen_cohort is not None:
        if args.mode != "paired" or args.split_filter is None:
            parser.error("--frozen-cohort 需要 --mode paired 和显式的 --split-filter dev 或 test")
        if any(arg is not None for arg in (args.source, args.input, args.max_cases, args.triggers)):
            parser.error("--frozen-cohort 已固定来源和截点，与 --source/--input/--max-cases/--triggers 互斥")
    elif args.split_filter is not None or args.cohort_input:
        parser.error("--split-filter 和 --cohort-input 需要配合 --frozen-cohort 使用")

    if bound_smoke:
        return _bound_smoke(args, parser)

    if args.mode == "smoke":
        from mdt_demo.research.smoke_evidence import JOURNAL

        previous = args.output_dir / JOURNAL
        if previous.is_symlink() or previous.exists():
            parser.error("目录内已有 G01 留证记录，请保留该批原件并使用新目录。")

    prepared = None
    if selected_run:
        try:
            dataset, planned, summary = _selected_inputs(args, bind_execution=bind_execution)
            if bind_execution:
                overrides, prepared = _prepare_execution(args, dataset, planned, summary)
            if not args.check_selection:
                check_selection_checkpoint(args.output_dir, dataset["dev_selection"], args.resume,
                                           execution_plan_sha256=summary.get("execution_plan_sha256"))
        except (APIError, WorkflowError, ValueError, OSError, RuntimeError, TypeError,
                LookupError, AttributeError, OverflowError):
            # Invalid sources can include file names, scenario IDs or clinical values in diagnostics.
            parser.error("开发选样核对失败，请核对独立摘要、范围、来源、分格、执行计划、角色重试、请求限额及检查点。")
        if args.check_selection:
            print(json.dumps(summary, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2))
            return 0

    environ = os.environ
    if args.env_file is not None:
        if not args.env_file.is_file():
            parser.error("指定的 --env-file 文件不存在。")
        environ = {**dotenv_values(args.env_file), **os.environ}

    role_configs = {}
    if bind_execution:
        try:
            role_configs, issues = resolve_role_configs(overrides, defaults=vars(args), environ=environ)
            metadata = role_model_metadata(role_configs)
            credentials_absent(encoded(metadata), role_configs)
            if issues or digest(metadata["role_models"]) != digest(prepared[0]["role_models"]):
                parser.error("开发执行计划的角色设置或凭据无效。")
        except (ValueError, TypeError, LookupError):
            parser.error("开发执行计划的角色设置或凭据无效。")
        reviewer = role_configs["general_reviewer"]
        config, thinking_mode = reviewer.config, reviewer.thinking_mode
    elif args.role_config is not None:
        try:
            role_configs, issues = load_role_configs(args.role_config, defaults=vars(args), environ=environ)
        except ValueError as exc:
            parser.error(str(exc))
        if selected_run and any(role.transport_retries != 1 for role in role_configs.values()):
            parser.error("角色重试次数与选样方案不一致。")
        reviewer = role_configs.get("general_reviewer")
        config = reviewer.config if reviewer else None
        args.json_mode = reviewer.response_format_mode if reviewer else None
        thinking_mode = reviewer.thinking_mode if reviewer else None
    else:
        api_key = (environ.get(args.api_key_env) or "").strip()
        config = None
        issues = []
        if not api_key:
            issues.append({"field": "api_key", "reason": "missing", "environment_variable": args.api_key_env})
        try:
            config = LLMConfigInput(
                provider=args.provider,
                base_url=args.base_url,
                model=args.model,
                api_key=SecretStr(api_key) if api_key else None,
                timeout_seconds=args.timeout,
                temperature=args.temperature,
                max_output_tokens=args.max_tokens,
            )
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_url=False, include_context=False):
                field = error["loc"][0]
                absent = field in {"base_url", "model"} and not getattr(args, field)
                issues.append({"field": field, "reason": "missing" if absent else error["type"]})

        if args.json_mode is None:
            args.json_mode = default_response_format(config) if config else "json_schema"
        thinking_mode = "disabled" if config and is_deepseek_endpoint(config) else "provider_default"
    role_settings = role_model_metadata(role_configs)
    if inside_frozen_cohort(args.output_dir):
        parser.error("请将运行结果保存到冻结目录以外。")
    if args.mode == "preflight":
        report = {
            "protocol_version": "g01-preflight-v1",
            "configuration_ready": not issues,
            "configuration_issues": issues,
            "model": config.model if config else None,
            "base_url": config.base_url if config else None,
            "response_format_mode": args.json_mode,
            "thinking_mode": thinking_mode,
            "max_output_tokens_per_request": config.max_output_tokens if config else args.max_tokens,
            **role_settings,
            "http_attempts_made": 0,
            **g01_request_plan(args.transport_retries, role_settings["role_models"]),
        }
        args.output_dir.mkdir(parents=True, exist_ok=True)
        out_path = args.output_dir / "g01_preflight.json"
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"{out_path} · 配置{'待补充或修正' if issues else '已就绪'} · "
              f"本次 HTTP 请求 0 次，完整冒烟最多 {report['suite_max_http_attempts']} 次")
        return 1 if issues else 0

    if issues:
        parser.error("模型配置待补充或修正：" + ", ".join(item.get("environment_variable", item["field"]) for item in issues))

    try:
        if args.mode == "paired" and not selected_run:
            dataset, planned = _paired_inputs(args)
        args.output_dir.mkdir(parents=True, exist_ok=True)
        with ExitStack() as dns_contexts:
            if args.public_dns:
                endpoints = [item.config.base_url for item in role_configs.values()] or [config.base_url]
                for host in sorted({urlsplit(endpoint).hostname for endpoint in endpoints}):
                    dns_contexts.enter_context(public_dns_routing(host))
            if args.mode == "smoke":
                result = run_g01_smoke_suite(
                    config,
                    response_format_mode=args.json_mode,
                    sleep_seconds=args.sleep_seconds,
                    transport_retries=args.transport_retries,
                    role_configs=role_configs,
                )
                out_path = args.output_dir / "g01_smoke_report.json"
                out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                compat = result["compatibility"]
                suite = result["suite_metrics"]
                print(
                    f"{out_path} · 连接={'通过' if compat['connection_passed'] else '失败'} · "
                    f"三场景全部完成={'是' if compat['all_scenarios_completed'] else '否'} · "
                    f"首轮合法引用率={compat['first_attempt_citation_valid_rate']} · "
                    f"时序防泄漏={'全部通过' if compat['all_temporal_audits_passed'] else '异常'} · "
                    f"{_format_known_usage(suite)}"
                )
                return 0 if (compat["connection_passed"] and compat["all_scenarios_completed"] and compat["all_temporal_audits_passed"]) else 1

            return _run_paired(args, config, thinking_mode, role_configs, dataset, planned, prepared=prepared)
    except APIError as exc:
        parser.error(f"{exc.code}: {exc.message}")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    except ProviderError as exc:
        parser.exit(2, f"{exc.code}: {exc.message}\n")


if __name__ == "__main__":
    sys.exit(main())
