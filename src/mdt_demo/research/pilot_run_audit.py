"""Public fields of the G05 draw and usage ledger. Also runs in the stdlib-only reader."""

from collections import Counter, defaultdict
from datetime import datetime
import hashlib
import json
import random
import re


TRIGGERS = ("observation", "imaging", "treatment", "follow_up")
_BANDS = ("1-3", "4-8", "9+")
# The original frozen manifest also has counts of excluded records. Never need them to replay a pack.
_VISIBLE = (
    "scenario_id", "case_family_id", "case_id", "case_version", "case_kind", "split",
    "trigger_event_id", "trigger_event_type", "cutoff_date", "visible_event_count", "visible_fact_count",
    "source_names", "source_artifact_sha256", "frozen_input_sha256", "blind_material_sha256",
)
_HASHES = {"selection_sha256", "design_sha256", "scope_sha256", "selected_scenario_manifest_sha256",
           "visible_scenarios_sha256"}
_DEFAULT_ORDER = ("B0", "B1", "B3", "A1", "A3", "A4")
_TRAJECTORIES = frozenset(_DEFAULT_ORDER)
_ROLES = {"oncology", "radiology", "surgery", "pathology", "general_reviewer"}
_RUN_SETTINGS = ("interleave_methods", "interleave_seed", "rule_hints_mode", "role_models", "heterogeneous_roles")
METER_COUNTS = ("llm_calls", "retry_count", "prompt_usage_requests", "completion_usage_requests",
                "known_prompt_tokens", "known_completion_tokens")
_NUMBERS = {"id", "number", "unconfirmed", "elapsed_us", *METER_COUNTS}
BEFORE_HTTP = frozenset({"LLM_DNS_ERROR", "LLM_PRIVATE_DESTINATION", "LLM_NOT_CONFIGURED"})
_FAILURE_CODES = {
    "LLM_AUTHENTICATION_ERROR", "LLM_RATE_LIMIT", "LLM_PROVIDER_ERROR", "LLM_TIMEOUT",
    "LLM_NETWORK_ERROR", "LLM_INVALID_OUTPUT", "LLM_REQUEST_REJECTED", "LLM_REFUSED",
    *BEFORE_HTTP, "unclassified",
}


def failed_before_http(reasons):
    """Provider validation failures use a scheduled role but no model HTTP slot."""
    return sum(reasons.get(code, 0) for code in BEFORE_HTTP)


def _digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def visible_digest(rows):
    return _digest([{k: row[k] for k in _VISIBLE} for row in rows])


def history_band(length):
    if type(length) is not int or length < 1:
        raise ValueError("可见事件数须为正整数。")
    return _BANDS[(length > 3) + (length > 8)]


def cell_counts(rows):
    counts = {kind: dict.fromkeys(_BANDS, 0) for kind in TRIGGERS}
    seen = set()
    for row in rows:
        length, kind = row["visible_event_count"], row["trigger_event_type"]
        warnings = row["temporal_audit_warnings"]
        if (type(length) is not int or length < 1 or kind not in TRIGGERS or row["split"] != "dev"
                or row["temporal_audit_passed"] is not True or not isinstance(warnings, list)
                or "same_day_ordering_notice" in warnings or row["case_family_id"] in seen):
            raise ValueError("开发选样的病例族、时序或分格无效。")
        seen.add(row["case_family_id"])
        counts[kind][history_band(length)] += 1
    if not seen or any(sum(cells.values()) * len(TRIGGERS) != len(seen) for cells in counts.values()):
        raise ValueError("开发选样的触发类型未等额覆盖。")
    return counts, {band: sum(n[band] for n in counts.values()) for band in _BANDS}


def check_binding(entry, rows):
    """Check visible records in the parent's filter order, independently of the score sort order."""
    dataset = entry["dataset"]
    binding = dataset["dev_selection"]
    roles = entry.get("role_models")
    if (not isinstance(binding, dict) or binding.keys() != _HASHES | {"request_limit"}
            or any(not isinstance(binding[k], str) or not re.fullmatch(r"[0-9a-f]{64}", binding[k]) for k in _HASHES)
            or entry.get("protocol_version") != "llm-paired-batch-v2"
            or dataset.get("source") != "frozen_cohort" or dataset.get("split_filter") != "dev"
            or dataset.get("selected_scenario_manifest_sha256") != binding["selected_scenario_manifest_sha256"]
            or dataset.get("scenario_filter") != [r["scenario_id"] for r in rows]
            or any(type(dataset.get(k)) is not int or dataset[k] != len(rows)
                   for k in ("selected_family_count", "selected_scenario_count"))
            or type(binding["request_limit"]) is not int or not 0 <= binding["request_limit"] <= 33 * 2 * len(rows)
            or type(entry.get("interleave_methods")) is not bool or type(entry.get("interleave_seed")) is not int
            or entry.get("rule_hints_mode") not in ("on", "off")
            or not isinstance(roles, dict) or (roles and roles.keys() != _ROLES)
            or any(not isinstance(r, dict) for r in roles.values())
            or entry.get("heterogeneous_roles") is not (len({_digest(r) for r in roles.values()}) > 1)
            or any(type(n) is not int or n != 1 for n in (
                entry.get("repeat_index"), entry.get("transport_retries", 1),
                *(role.get("transport_retries") for role in roles.values())))):
        raise ValueError("开发选样的归档顺序、指纹、重复次数或请求限额无效。")
    counts, totals = cell_counts(rows)
    if visible_digest(rows) != binding["visible_scenarios_sha256"]:
        raise ValueError("开发截点的顺序或可见材料指纹不一致。")
    return {**binding, "run_binding_sha256": _digest(binding), "by_trigger": counts, "by_history": totals}


def _planned_order(entry, sid):
    """Mirror llm_benchmark.trajectory_order without importing the model runtime."""
    order = list(_DEFAULT_ORDER)
    if entry["interleave_methods"]:
        key = f"{entry['interleave_seed']}:{entry['repeat_index']}:{sid}"
        random.Random(hashlib.sha256(key.encode("utf-8")).digest()).shuffle(order)
    return order


def _usage(items):
    totals = {k: sum(item[k] for item in items) for k in METER_COUNTS}
    for side in ("prompt", "completion"):
        complete = all(item["llm_calls"] > 0 and item[f"{side}_usage_requests"] == item["llm_calls"]
                       for item in items)
        totals[f"{side}_tokens"] = totals[f"known_{side}_tokens"] if complete else None
    return totals


def _check_attempt(item, previous):
    if (not isinstance(item, dict) or item.keys() != _NUMBERS | {"trajectory", "state"}
            or any(type(item[k]) is not int or item[k] < 0 for k in _NUMBERS)
            or item["trajectory"] not in _TRAJECTORIES
            or item["state"] not in {"completed", "failed", "paused", "interrupted"}
            or item["number"] != (previous["number"] + 1 if previous else 1)
            or (previous and previous["state"] == "completed")):
        raise ValueError("开发尝试的字段、顺序或状态无效。")
    calls = item["llm_calls"]
    if item["unconfirmed"] > min(1, calls) or item["retry_count"] * 2 > calls:
        raise ValueError("未确认或重试次数不符。")
    for side in ("prompt", "completion"):
        covered = item[f"{side}_usage_requests"]
        if covered > calls - item["unconfirmed"] or (not covered and item[f"known_{side}_tokens"]):
            raise ValueError("开发尝试的回执数或用量无效。")


def _failure_counts(trace):
    """Count failed role calls, never recovered retries or arbitrary provider strings."""
    failures = Counter()
    for call in trace["model_calls"]:
        code = call["error_code"]
        if code is not None:
            failures[code if code in _FAILURE_CODES else "unclassified"] += 1
    # A structurally valid response can still fail later workflow validation.
    missing = trace["failed_calls"] - failures.total()
    if missing < 0:
        raise ValueError("失败调用数小于已记录的错误数。")
    if missing:
        failures["unclassified"] += missing
    return dict(failures)


def project_run(archive):
    """Project a reconciled single archive to the exact fields available in a detached pack."""
    runs, calls, records = {}, {}, {}
    settings = _digest({k: archive[k] for k in _RUN_SETTINGS})
    if archive.get("trajectory_ids") != list(_DEFAULT_ORDER):
        raise ValueError("开发批次的独立轨迹清单无效。")
    for row in archive["scenarios"]:
        sid = row["scenario_id"]
        matrix = archive["matrices"][sid]
        order = matrix.get("trajectory_execution_order")
        if (order != row.get("trajectory_execution_order")
                or settings != _digest({k: matrix.get(k) for k in _RUN_SETTINGS})):
            raise ValueError("开发矩阵与计划的执行顺序或实验设置不符。")
        traces = matrix["trajectories"]
        calls[sid] = {tid: (t["agent_calls"], t["failed_calls"]) for tid, t in traces.items()}
        records[sid] = {"attempts": [], "trajectory_failures": {
            tid: _failure_counts(trace) for tid, trace in traces.items()
        }}
        runs[sid] = {
            **records[sid], "trigger_event_type": row["trigger_event_type"], "visible_events": row["visible_event_count"],
            "trajectory_execution_order": order,
            "trajectory_statuses": {tid: t["status"] for tid, t in traces.items()},
            "b3_llm_calls": traces["B3"]["llm_calls"], "b3_retry_count": traces["B3"]["retry_count"],
        }
    for item in archive["attempt_history"]:
        duration = datetime.fromisoformat(item["ended"]) - datetime.fromisoformat(item["started"])
        records[item["scenario"]]["attempts"].append({
            **{k: item[k] for k in ("id", "trajectory", "number", "state", "unconfirmed")},
            **{k: item["usage"][k] for k in METER_COUNTS},
            "elapsed_us": (duration.days * 86400 + duration.seconds) * 1_000_000 + duration.microseconds,
        })
    return records, check_usage(archive, runs, calls)


def _summarize_cells(runs):
    """Describe execution of planned cutoffs, independently of labels or scoring exclusions."""
    cells = defaultdict(list)
    for run in runs.values():
        cells[run["trigger_event_type"], history_band(run["visible_events"])].append(run)
    result = []
    for kind in TRIGGERS:
        for band in _BANDS:
            group = cells.get((kind, band))
            if not group:
                continue
            attempts = [a for run in group for a in run["attempts"]]
            statuses = [run["trajectory_statuses"] for run in group]
            failures = Counter()
            for run in group:
                for counts in run["trajectory_failures"].values():
                    failures.update(counts)
            result.append({
                "trigger_event_type": kind, "history_band": band, "planned_scenarios": len(group),
                "all_completed_scenarios": sum(set(s.values()) == {"completed"} for s in statuses),
                "a3_b3_completed_scenarios": sum(s["A3"] == s["B3"] == "completed" for s in statuses),
                "trajectory_status_counts": dict(Counter(status for s in statuses for status in s.values())),
                "failed_role_calls": dict(failures), "attempt_count": len(attempts),
                "unconfirmed_http_attempts": sum(a["unconfirmed"] for a in attempts),
                "cumulative_usage": {**_usage(attempts),
                                     "wall_clock_ms": round(sum(a["elapsed_us"] for a in attempts) / 1000, 2)},
            })
    return result


def check_usage(entry, runs, calls):
    """Rebuild both meters without counting B2 again or dropping interrupted attempts."""
    history, retained = [], []
    first_ids = {}
    not_sent = 0
    for sid, run in runs.items():
        latest = {}
        order = _planned_order(entry, sid)
        if run.get("trajectory_execution_order") != order:
            raise ValueError("开发轨迹执行顺序与交错设置不符。")
        if not isinstance(run["attempts"], list):
            raise ValueError("开发尝试账本无效。")
        last_id = 0
        for item in run["attempts"]:
            previous = latest.get(item["trajectory"])
            _check_attempt(item, previous)
            if last_id >= item["id"]:
                raise ValueError("开发尝试编号乱序。")
            last_id = item["id"]
            if not previous:
                first_ids[sid, item["trajectory"]] = last_id
            history.append(item)
            latest[item["trajectory"]] = item
        if latest.keys() != _TRAJECTORIES or run["trajectory_failures"].keys() != _TRAJECTORIES:
            raise ValueError("开发尝试未覆盖六条独立轨迹。")
        for tid, item in latest.items():
            count, failed = calls[sid][tid]
            reasons = run["trajectory_failures"][tid]
            if (not isinstance(reasons, dict) or not reasons.keys() <= _FAILURE_CODES
                    or any(type(n) is not int or n < 1 for n in reasons.values())
                    or sum(reasons.values()) != failed):
                raise ValueError("失败角色调用的计数或分类无效。")
            state = "completed" if run["trajectory_statuses"][tid] == "completed" else "failed"
            unsent = failed_before_http(reasons)
            not_sent += unsent
            if (item["state"] != state or item["unconfirmed"]
                    or item["llm_calls"] != count - unsent + item["retry_count"]):
                raise ValueError("保留尝试与方法记录不符。")
        b3 = latest["B3"]
        if b3["llm_calls"] != run["b3_llm_calls"] or b3["retry_count"] != run["b3_retry_count"]:
            raise ValueError("B3 的请求用量不符。")
        retained.extend(latest.values())
    # Resuming can intersperse retries of earlier trajectories. Only first visits
    # must follow the frozen scenario list and the seeded order within each cutoff.
    first_visits = [first_ids[sid, tid] for sid in entry["dataset"]["scenario_filter"]
                    for tid in runs[sid]["trajectory_execution_order"]]
    if first_visits != sorted(first_visits):
        raise ValueError("开发轨迹的首次尝试与计划顺序不符。")
    if sorted(item["id"] for item in history) != list(range(1, len(history) + 1)):
        raise ValueError("开发尝试的全批编号不连续。")
    cumulative = _usage(history)
    cumulative["wall_clock_ms"] = round(sum(item["elapsed_us"] for item in history) / 1000, 2)
    limit = entry["dataset"]["dev_selection"]["request_limit"]
    if cumulative["llm_calls"] > limit or _digest(cumulative) != _digest(entry["suite_metrics"]):
        raise ValueError("累计用量与归档或请求限额不符。")
    return {
        "attempt_count": len(history), "latest_trajectory_count": len(retained),
        **({"failed_before_http": not_sent} if not_sent else {}),
        "unconfirmed_http_attempts": sum(item["unconfirmed"] for item in history),
        "cumulative_usage": cumulative, "latest_usage": _usage(retained),
        "request_slots_remaining": limit - cumulative["llm_calls"],
        "execution_by_cell": _summarize_cells(runs),
    }
