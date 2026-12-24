"""Reconcile the five local G01 originals and replay only their initial opinions offline."""

import hashlib
import json
from pathlib import Path
import re

from mdt_demo.research.consensus_metrics import compute_run_consensus_metrics
from mdt_demo.research.engine import execute, freeze_context
from mdt_demo.research.schemas import RunRequest
from mdt_demo.research.seeds import seed_cases
from mdt_demo.research.temporal_audit import audit_temporal_boundary

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / 'outputs/experiments/g01_deepseek_flash/public_dns'
FIXTURE = ROOT / 'tests/fixtures/g01_deepseek_complete_case_initial.json'
SMOKE = 'g01_smoke_report.json'
RECHECK = 'complete_case_recheck/'
FILES = (SMOKE, *(RECHECK + name for name in ('recheck.json', 'run_report.json', 'audit.jsonl', 'temporal_audit.json')))


def check(condition, reason):
    if not condition:
        raise ValueError(reason)


def originals(directory, record):
    data, hashes = {}, {}
    for name in FILES:
        matches = re.findall(r'(?m)^\| `' + re.escape(name) + r'` \| `([0-9a-f]{64})` \|$', record)
        raw = (directory / name).read_bytes()
        hashes[name] = hashlib.sha256(raw).hexdigest()
        check(matches == [hashes[name]], f'{name} 的验收指纹不唯一或不匹配')
        data[name] = [json.loads(line) for line in raw.splitlines()] if name.endswith('.jsonl') else json.loads(raw)
    return data, hashes


def replay(report, fixture, digest):
    initial = [{k: v for k, v in op.items() if k not in ('opinion_id', 'evidence_refs')}
               for op in report['initial_opinions']]
    check(fixture['source_report_sha256'] == digest and fixture['initial_opinions'] == initial
          and fixture['archived_decision'] == report['final_decision']
          and all(report[k] == fixture[k] for k in ('case_id', 'case_version', 'trigger_event_id')),
          '回放样本与归档初审意见或截点不一致')
    case = next(c for c in seed_cases() if c.case_id == report['case_id'])
    request = RunRequest(case_id=case.case_id, case_version=report['case_version'],
                         trigger_event_id=report['trigger_event_id'], mode='llm')
    frozen = freeze_context(case, request.trigger_event_id)
    check(frozen == type(case).model_validate(report['case_snapshot'])
          and audit_temporal_boundary(case, report)['passed'], '归档快照与当前截点不一致')
    pending = {op['agent_id']: op for op in initial}

    def recorded(context):
        check(context['phase'] == 'initial' and context['agent_id'] in pending, '归档未覆盖该调用')
        return pending.pop(context['agent_id'])

    result = execute(case, request, 'g01_verified_replay', lambda *args: None, lambda: False, llm=recorded)
    audit = audit_temporal_boundary(case, result)
    check(not pending and result['metrics']['llm_calls'] == 0 and result['status'] == 'completed'
          and not result['conflicts'] and result['discussion_rounds'] == 0
          and result['final_decision'] == 'READY_FOR_REVIEW' and result['safety']['status'] == 'passed'
          and audit['passed'] and audit['leaked_count'] == 0, '离线回放或时序检查失败')
    return result, compute_run_consensus_metrics(result)


def build_index(directory=ARCHIVE, fixture_path=FIXTURE):
    data, hashes = originals(directory, (ROOT / 'docs/验收记录.md').read_text(encoding='utf-8'))
    smoke = data[SMOKE]
    retry, report, log, audit = (data[name] for name in FILES[1:])
    scenarios = smoke['scenarios']
    suite = smoke['suite_metrics']
    probe = smoke['connection_test']['metrics']['llm_calls']
    totals = smoke['compatibility']['validation_totals']
    for key, value in totals.items():
        check(sum(s['validation_telemetry'][key] for s in scenarios) == value, f'逐截点合计不符 {key}')
    check(probe + sum(s['metrics']['llm_calls'] for s in scenarios) == suite['llm_calls']
          == probe + totals['first_attempt_calls'] + suite['retry_count'] == retry['first_suite_http_attempts']
          and retry['first_report_sha256'] == hashes[SMOKE]
          and retry['recheck_metrics'] == report['metrics']
          and retry['combined_http_attempts'] == suite['llm_calls'] + report['metrics']['llm_calls'], '请求账目不符')
    scenario = f"{report['case_id']}:v{report['case_version']}:{report['trigger_event_id']}"
    check([s['scenario_id'] for s in scenarios if s['status'] == 'incomplete'] == [scenario]
          and retry['scenario_id'] == scenario and retry['run_id'] == report['run_id']
          and log and all(e['run_id'] == report['run_id'] and e['seq'] == n for n, e in enumerate(log, 1))
          and all(audit[k] == report[k] for k in ('case_id', 'case_version', 'trigger_event_id'))
          and audit['passed'] and audit['leaked_count'] == 0
          and all(s['temporal_audit']['passed'] and not s['temporal_audit']['leaked_count'] for s in scenarios),
          '复查对象、日志序号或时序审计不符')
    result, metrics = replay(report, json.loads(fixture_path.read_bytes()), hashes[FILES[2]])
    rows = [f"| {s['scenario_id']} | {s['metrics']['llm_calls']} | {s['status']} | {s['final_decision']} |"
            for s in scenarios]
    sources = [f'| `{name}` | `{digest}` |' for name, digest in hashes.items()]
    return '\n'.join([
        '# G01 答辩证据索引', '', '## 2026 年 11 月 25 日的真实服务调用', '',
        '以下使用合成病例。两个截点来自同一病例，复查也沿用原截点。', '',
        '| 首次运行截点 | HTTP 次数 | 执行状态 | 流程决定 |', '| --- | ---: | --- | --- |', *rows, '',
        f"首轮共 {suite['llm_calls']} 次 HTTP 请求，含连接探测 {probe} 次、角色首次请求 {totals['first_attempt_calls']} 次、重试 {suite['retry_count']} 次。"
        f"角色首次有效 {totals['first_attempt_valid']}/{totals['first_attempt_calls']}，重试恢复 {totals['retry_recovered']}/{suite['retry_count']}。"
        f"首轮候选引用校验通过 {totals['first_attempt_valid_citations']}/{totals['first_attempt_candidate_citations']}。该比例只衡量引用校验。首轮用量回执不全，总费用未知。", '',
        f"单独复查 `{scenario}` 又请求 {report['metrics']['llm_calls']} 次，两批合计 {retry['combined_http_attempts']} 次。"
        f"复查留下 {len(log)} 条连续审计事件，仍有 {len(report['unresolved_conflicts'])} 项未解决分歧，最终为 `{report['final_decision']}`。", '',
        '## 用当前代码离线重放同一组初审意见', '',
        f"逐字段核对归档初审意见后，回放得到 `{result['final_decision']}`，仅允许进入人工资料复核。讨论 {result['discussion_rounds']} 轮，HTTP 请求 {result['metrics']['llm_calls']} 次，时序审计通过。", '',
        f"当前有效断言一致 {metrics['matched_claim_pairs']}/{metrics['comparable_claim_pairs']}，含历史变化的断言一致 {metrics['historical_trajectory_matched_claim_pairs']}/{metrics['historical_trajectory_comparable_claim_pairs']}。两者对同一组意见使用不同分母，不能解释为模型准确率提升。", '',
        '回放只检验当前程序如何处理已保存的意见。修复后的同场景线上表现仍待复验，无法据此推断临床效果。', '',
        '## 复核路径', '', '在 `mdt-demo` 中运行 `.venv/bin/python scripts/verify_g01_replay.py`。需要本机原件。', '',
        '首轮统计由 `scenarios[].validation_telemetry` 求和并对照 `compatibility.validation_totals`。复查以 `run_id` 串联日志和报告。回放输入见 `tests/fixtures/g01_deepseek_complete_case_initial.json`，仅略去运行时意见 ID 和展开的引用。', '',
        '以下路径相对于 `outputs/experiments/g01_deepseek_flash/public_dns/`，指纹对照 `docs/验收记录.md`。', '',
        '| 文件 | SHA-256 |', '| --- | --- |', *sources, '',
    ])


if __name__ == '__main__':
    print(build_index(), end='')
