"""Pure read-only offline diagnostics for archived paired LLM benchmark results."""

from __future__ import annotations

from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import statistics

from .llm_benchmark import aggregate_usage_meters
from .provider import sanitized_finish_reason

TRAJECTORY_ORDER: tuple[str, ...] = ("B0", "B1", "B3", "A1", "A3", "A4")
BUCKET_ORDER: tuple[str, ...] = ("1", "2-3", "4-7", "8-14", "15+")


def _bucket_for_events(count: int) -> str:
    if count <= 1:
        return "1"
    if count <= 3:
        return "2-3"
    if count <= 7:
        return "4-7"
    if count <= 14:
        return "8-14"
    return "15+"


def _latency_summary(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "min_ms": None, "median_ms": None, "p95_ms": None, "max_ms": None}
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return {
        "count": len(ordered),
        "min_ms": round(ordered[0], 2),
        "median_ms": round(statistics.median(ordered), 2),
        "p95_ms": round(ordered[idx], 2),
        "max_ms": round(ordered[-1], 2),
    }


def diagnose_llm_archive(archive_path: Path) -> dict:
    """Analyze `llm_paired_results.json` read-only without exposing case text or secrets."""
    raw_bytes = archive_path.read_bytes()
    archive_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    archive = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(archive, dict) or "matrices" not in archive:
        raise ValueError("请提供有效的配对批次归档文件 llm_paired_results.json。")

    matrices = archive.get("matrices") or {}
    max_tokens_cap = archive.get("max_output_tokens_per_request")

    # 1. Dual-ledger reconciliation
    cumulative_ledger = dict(archive.get("suite_metrics") or {})
    attempt_history = archive.get("attempt_history") or []
    latest_trajectories: list[dict] = []
    for sid in sorted(matrices):
        trajs = (matrices[sid] or {}).get("trajectories") or {}
        for tid in TRAJECTORY_ORDER:
            if tid in trajs:
                latest_trajectories.append((sid, tid, trajs[tid]))
        for tid in sorted(k for k in trajs if k not in TRAJECTORY_ORDER):
            latest_trajectories.append((sid, tid, trajs[tid]))

    latest_ledger = aggregate_usage_meters(traj for _, _, traj in latest_trajectories)
    latest_ledger["wall_clock_ms"] = round(
        sum(float((matrices[sid] or {}).get("suite_metrics", {}).get("wall_clock_ms") or 0.0) for sid in matrices),
        2,
    )

    # 2. Per-method, per-attempt, latency, token-bucket, temporal audit, and telemetry
    method_stats: dict[str, dict] = {}
    for tid in TRAJECTORY_ORDER:
        method_stats[tid] = {
            "total": 0,
            "completed": 0,
            "incomplete": 0,
            "failed": 0,
            "error_codes": Counter(),
        }

    failure_breakdown: Counter[tuple[str, str]] = Counter()
    finish_reason_counts: Counter[str] = Counter()
    completion_token_cap_hits = 0
    unconfirmed_cap_coincident_invalid_outputs = 0
    stop_validation_failures = 0
    invalid_finish_reasons: Counter[str] = Counter()
    confirmed_truncations = 0
    latencies_by_group: dict[str, list[float]] = {
        "succeeded": [],
        "transport_error": [],
        "invalid_output": [],
    }
    bucket_acc: dict[str, dict] = {
        key: {
            "trajectory_count": 0,
            "completed_trajectories": 0,
            "http_attempts": 0,
            "succeeded_attempts": 0,
            "cap_hits": 0,
            "prompt_tokens_list": [],
            "completion_tokens_ok": [],
        }
        for key in BUCKET_ORDER
    }

    temporal_passed = 0
    temporal_failed_ids: list[str] = []
    telemetry_totals = {
        "first_attempt_calls": 0,
        "first_attempt_valid": 0,
        "first_attempt_schema_failures": 0,
        "first_attempt_truncation_failures": 0,
        "first_attempt_evidence_failures": 0,
        "first_attempt_http_or_refusal_failures": 0,
        "first_attempt_candidate_citations": 0,
        "first_attempt_valid_citations": 0,
        "first_attempt_candidate_claims": 0,
        "first_attempt_valid_claims": 0,
        "retry_recovered": 0,
        "final_valid_calls": 0,
        "final_failed_calls": 0,
    }

    total_http_in_matrices = 0
    for sid, tid, traj in latest_trajectories:
        st = method_stats.setdefault(
            tid,
            {"total": 0, "completed": 0, "incomplete": 0, "failed": 0, "error_codes": Counter()},
        )
        st["total"] += 1
        status = traj.get("status", "unknown")
        if status in ("completed", "incomplete", "failed"):
            st[status] += 1
        if traj.get("error_code"):
            st["error_codes"][str(traj["error_code"])] += 1

        if traj.get("temporal_audit_passed") is True:
            temporal_passed += 1
        else:
            temporal_failed_ids.append(f"{sid}:{tid}")

        telem = traj.get("validation_telemetry") or {}
        for key in telemetry_totals:
            val = telem.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                telemetry_totals[key] += val

        visible_count = int(traj.get("visible_events") or 0)
        bkey = _bucket_for_events(visible_count)
        bucket = bucket_acc[bkey]
        bucket["trajectory_count"] += 1
        if status == "completed":
            bucket["completed_trajectories"] += 1

        for mc in traj.get("model_calls") or []:
            for att in mc.get("http_attempts") or []:
                total_http_in_matrices += 1
                bucket["http_attempts"] += 1
                err_code = att.get("error_code")
                err_kind = att.get("error_kind") or "none"
                reason = sanitized_finish_reason(att.get("finish_reason"))
                finish_reason_counts[reason or "unreported"] += 1
                wall_ms = att.get("wall_clock_ms")
                pt = att.get("prompt_tokens")
                ct = att.get("completion_tokens")
                if isinstance(pt, int) and not isinstance(pt, bool):
                    bucket["prompt_tokens_list"].append(pt)
                if err_code is None:
                    bucket["succeeded_attempts"] += 1
                    if isinstance(wall_ms, (int, float)):
                        latencies_by_group["succeeded"].append(float(wall_ms))
                    if isinstance(ct, int) and not isinstance(ct, bool):
                        bucket["completion_tokens_ok"].append(ct)
                else:
                    failure_breakdown[(str(err_code), str(err_kind))] += 1
                    if err_code == "LLM_INVALID_OUTPUT":
                        invalid_finish_reasons[reason or "unreported"] += 1
                        if reason == "stop":
                            stop_validation_failures += 1
                        if reason == "length" or (reason is None and err_kind == "output_truncated"):
                            confirmed_truncations += 1
                        if isinstance(wall_ms, (int, float)):
                            latencies_by_group["invalid_output"].append(float(wall_ms))
                        if (
                            type(max_tokens_cap) is int
                            and type(ct) is int
                            and ct == max_tokens_cap
                        ):
                            completion_token_cap_hits += 1
                            bucket["cap_hits"] += 1
                            if reason is None and err_kind != "output_truncated":
                                unconfirmed_cap_coincident_invalid_outputs += 1
                    else:
                        if isinstance(wall_ms, (int, float)):
                            latencies_by_group["transport_error"].append(float(wall_ms))

    # Format method stats & bucket stats
    formatted_methods = {
        tid: {
            "total": info["total"],
            "completed": info["completed"],
            "incomplete": info["incomplete"],
            "failed": info["failed"],
            "error_codes": dict(sorted(info["error_codes"].items())),
        }
        for tid, info in method_stats.items()
        if info["total"] > 0
    }

    formatted_buckets = {}
    for bkey in BUCKET_ORDER:
        b = bucket_acc[bkey]
        if b["trajectory_count"] == 0:
            continue
        pts = b["prompt_tokens_list"]
        cts = b["completion_tokens_ok"]
        formatted_buckets[bkey] = {
            "trajectory_count": b["trajectory_count"],
            "completed_trajectories": b["completed_trajectories"],
            "http_attempts": b["http_attempts"],
            "succeeded_attempts": b["succeeded_attempts"],
            "cap_hits": b["cap_hits"],
            "prompt_tokens_range": [min(pts), max(pts)] if pts else None,
            "ok_completion_tokens_range": [min(cts), max(cts)] if cts else None,
        }

    formatted_failures = [
        {"error_code": code, "error_kind": kind, "count": count}
        for (code, kind), count in sorted(failure_breakdown.items(), key=lambda item: (-item[1], item[0]))
    ]

    connect_errors = sum(
        row["count"]
        for row in formatted_failures
        if row["error_code"] == "LLM_NETWORK_ERROR"
    )
    recommendations: list[str] = []
    if confirmed_truncations or completion_token_cap_hits:
        recommendations.append(
            f"有 {completion_token_cap_hits} 次无效输出达到 max_tokens={max_tokens_cap}，"
            f"有明确长度截断记录的无效输出共 {confirmed_truncations} 次。"
            "可在相同开发截点对照不同输出上限，比较完整响应和有效引用的比例。"
        )
    if total_http_in_matrices > 0 and (connect_errors / total_http_in_matrices) > 0.10:
        pct = round(100 * connect_errors / total_http_in_matrices, 1)
        recommendations.append(
            f"检测到 {connect_errors}/{total_http_in_matrices}（{pct}%）次网络传输错误；"
            "建议正式批启用 --public-dns、--transport-retries 3 与长连接复用。"
        )
    if not recommendations:
        recommendations.append("本次汇总未观察到确证的长度截断、触及上限的无效输出或高频传输错误。")

    calls = telemetry_totals["first_attempt_calls"]
    cites = telemetry_totals["first_attempt_candidate_citations"]
    claims = telemetry_totals["first_attempt_candidate_claims"]

    return {
        "diagnostic_version": "llm-archive-diagnostics-v2",
        "archive": {
            "path": archive_path.name,
            "sha256": archive_sha256,
            "protocol_version": archive.get("protocol_version"),
            "batch_status": archive.get("batch_status"),
            "execution_source": archive.get("execution_source"),
            "code_commit": archive.get("code_commit"),
            "model": archive.get("model"),
            "base_url": archive.get("base_url"),
            "response_format_mode": archive.get("response_format_mode"),
            "thinking_mode": archive.get("thinking_mode"),
            "prompt_version": archive.get("prompt_version"),
            "max_output_tokens_per_request": max_tokens_cap,
            "timeout_seconds": archive.get("timeout_seconds"),
            "scenario_count": archive.get("scenario_count"),
            "attempt_history_entries": len(attempt_history),
        },
        "ledgers": {
            "cumulative_attempt_history": cumulative_ledger,
            "latest_matrix": latest_ledger,
        },
        "temporal_audit": {
            "total_trajectories": len(latest_trajectories),
            "passed_trajectories": temporal_passed,
            "failed_trajectories": len(temporal_failed_ids),
            "failed_ids": temporal_failed_ids,
        },
        "methods": formatted_methods,
        "failure_breakdown": formatted_failures,
        "completion_token_cap_hits": completion_token_cap_hits,
        "confirmed_truncations": confirmed_truncations,
        "unconfirmed_cap_coincident_invalid_outputs": unconfirmed_cap_coincident_invalid_outputs,
        "stop_validation_failures": stop_validation_failures,
        "finish_reason_counts": dict(sorted(finish_reason_counts.items())),
        "invalid_output_finish_reasons": dict(sorted(invalid_finish_reasons.items())),
        "latency_ms": {group: _latency_summary(vals) for group, vals in latencies_by_group.items()},
        "visible_event_buckets": formatted_buckets,
        "validation_telemetry": {
            **telemetry_totals,
            "first_attempt_valid_rate": round(telemetry_totals["first_attempt_valid"] / calls, 4) if calls else None,
            "first_attempt_citation_valid_rate": round(telemetry_totals["first_attempt_valid_citations"] / cites, 4) if cites else None,
            "first_attempt_claim_valid_rate": round(telemetry_totals["first_attempt_valid_claims"] / claims, 4) if claims else None,
        },
        "recommendations": recommendations,
    }


def render_diagnostics_markdown(report: dict) -> str:
    """Render a concise, human-readable Markdown summary for a diagnostics report."""
    arch = report["archive"]
    cum = report["ledgers"]["cumulative_attempt_history"]
    lat = report["ledgers"]["latest_matrix"]
    ta = report["temporal_audit"]
    vt = report["validation_telemetry"]
    reasons = report.get("invalid_output_finish_reasons")
    missing_reasons = reasons.get("unreported", 0) if reasons is not None else "旧报告未统计"
    lines = [
        f"# 离线 LLM 归档诊断报告：{arch['path']}",
        "",
        f"- **模型与协议**：`{arch['model']}` · `{arch['base_url']}` · `response_format={arch['response_format_mode']}` · `thinking={arch['thinking_mode']}` · `max_tokens={arch['max_output_tokens_per_request']}`",
        f"- **批次状态与指纹**：`{arch['batch_status']}` · 截点数 `{arch['scenario_count']}` · `SHA-256={arch['sha256']}`",
        f"- **时序防泄漏审计**：`{ta['passed_trajectories']}/{ta['total_trajectories']}` 通过（越界 `{ta['failed_trajectories']}`）",
        "",
        "## 双账本汇总口径核对",
        "",
        "| 口径 | HTTP 请求 | 重试 | 回执覆盖（输入/输出） | 已知输入 Token | 已知输出 Token |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
        f"| 历史全轨迹累计 (`attempt_history={arch['attempt_history_entries']}`) | {cum.get('llm_calls')} | {cum.get('retry_count')} | {cum.get('prompt_usage_requests')}/{cum.get('completion_usage_requests')} | {cum.get('known_prompt_tokens')} | {cum.get('known_completion_tokens')} |",
        f"| 最新唯一轨迹矩阵 (`matrices`) | {lat.get('llm_calls')} | {lat.get('retry_count')} | {lat.get('prompt_usage_requests')}/{lat.get('completion_usage_requests')} | {lat.get('known_prompt_tokens')} | {lat.get('known_completion_tokens')} |",
        "",
        "## 失败与截断分布",
        "",
        f"- 达到输出上限（`completion_tokens == {arch['max_output_tokens_per_request']}`）的无效输出共 `{report['completion_token_cap_hits']}` 次。",
        f"- 明确记录长度截断（`finish_reason=length` 或旧版 `error_kind=output_truncated`）的无效输出次数为 `{report.get('confirmed_truncations', '旧报告未统计')}`。",
        f"- 缺少上游结束原因的无效输出次数为 `{missing_reasons}`。",
        f"- **首轮引用/断言合法率**：引用 `{vt['first_attempt_valid_citations']}/{vt['first_attempt_candidate_citations']}` ({vt['first_attempt_citation_valid_rate']}) · 断言 `{vt['first_attempt_valid_claims']}/{vt['first_attempt_candidate_claims']}` ({vt['first_attempt_claim_valid_rate']})",
        "",
        "| 错误码 (`error_code`) | 细分枚举 (`error_kind`) | 次数 |",
        "| --- | --- | ---: |",
    ]
    if report["failure_breakdown"]:
        for row in report["failure_breakdown"]:
            lines.append(f"| `{row['error_code']}` | `{row['error_kind']}` | {row['count']} |")
    else:
        lines.append("| 无 | `none` | 0 |")

    lines.extend([
        "",
        "## 按可见事件数分层",
        "",
        "| 事件分桶 | 唯一轨迹 | 完成轨迹 | HTTP 尝试 | 成功尝试 | 达到上限的无效输出 |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for bkey, b in report["visible_event_buckets"].items():
        lines.append(
            f"| `{bkey}` | {b['trajectory_count']} | {b['completed_trajectories']} | "
            f"{b['http_attempts']} | {b['succeeded_attempts']} | {b['cap_hits']} |"
        )

    lines.extend(["", "## 工程建议", ""])
    for rec in report["recommendations"]:
        lines.append(f"- {rec}")
    lines.append("")
    return "\n".join(lines)
