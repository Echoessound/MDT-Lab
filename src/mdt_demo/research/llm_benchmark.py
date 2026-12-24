"""G01 real-LLM smoke compatibility suite and paired LLM ablation engine (Plan G01, G04, §6.2–§6.3)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
import hashlib
import json
import random
import time
from typing import Literal

from pydantic import ValidationError

from .acrin_timing import require_visible_registration
from .engine import (
    WorkflowError,
    _review_input,
    _verified_references,
    conflict_evidence_pairs,
    conflict_fact_keys,
    execute,
    freeze_context,
    route_case,
    source_conflicts,
)
from .provider import (
    KNOWN_USAGE_KEYS,
    RunLLM,
    SYSTEM_PROMPT,
    default_response_format,
    is_deepseek_endpoint,
    prompt_version,
)
from .provider_config import LLMConfigInput, ProviderError, resolve_addresses
from .role_models import RoleLLMDispatcher, RoleModel, role_model_metadata
from .schemas import AgentOutput, ModelInfo, ResearchCase, RunRequest
from .seeds import seed_cases
from .temporal_audit import audit_temporal_boundary

RULE_HINT_KEYS = ("required_fields", "required_evidence_ids", "missing_information")
# B2 uses the B3 trajectory and reads out the pre-gate decision.
TRAJECTORY_SETTINGS = {
    "B0": {}, "B1": {"routing": "fixed", "discussion": False}, "B3": {},
    "A1": {}, "A3": {"routing": "fixed"}, "A4": {"discussion": False},
}


def trajectory_order(case: ResearchCase, trigger_id: str, *, interleave: bool, seed: int, repeat_index: int) -> list[str]:
    order = list(TRAJECTORY_SETTINGS)
    if interleave:
        key = f"{seed}:{repeat_index}:{case.case_id}:v{case.version}:{trigger_id}"
        random.Random(hashlib.sha256(key.encode("utf-8")).digest()).shuffle(order)
    return order


def rule_hint_settings(mode: str) -> dict:
    if mode not in ("on", "off"):
        raise ValueError("rule_hints must be on or off")
    return {"rule_hints_mode": mode, "withheld_rule_hint_keys": list(RULE_HINT_KEYS) if mode == "off" else []}


# Keep the request projection closed to case-level metadata even if a caller adds it.
_PROMPT_FIELDS = frozenset({
    "case_id", "case_version", "current_question", "trigger_event", "events", "evidence_registry",
    "current_facts", "agent_id", "phase", "run_id", "prior_opinion", "peer_opinions", "conflicts",
    *RULE_HINT_KEYS,
})


def _prompt_context(context: dict, rule_hints: str) -> dict:
    if context.keys() - _PROMPT_FIELDS:
        raise ValueError("模型上下文包含未获准的截点外字段。")
    if rule_hints == "off":
        return {key: value for key, value in context.items() if key not in RULE_HINT_KEYS}
    return context


G01_SMOKE_SCENARIOS: tuple[tuple[str, str, str], ...] = (
    ("LUNG-SYN-001", "E003", "资料齐备路径（肿瘤+病理）"),
    ("LUNG-SYN-001", "E002", "关键资料缺失路径（肿瘤+影像）"),
    ("LUNG-SYN-003", "E004", "同日来源矛盾暂缓路径（全四科）"),
)


def aggregate_usage_meters(meters) -> dict:
    """Aggregate call, retry, strict unknown totals, and known token subtotals across meters."""
    rows = list(meters)
    if not rows:
        return {
            "llm_calls": 0,
            "retry_count": 0,
            "prompt_tokens": None,
            "completion_tokens": None,
            **{key: 0 for key in KNOWN_USAGE_KEYS},
        }
    return {
        "llm_calls": sum(row["llm_calls"] for row in rows),
        "retry_count": sum(row["retry_count"] for row in rows),
        "prompt_tokens": (
            sum(row["prompt_tokens"] for row in rows)
            if all(row["prompt_tokens"] is not None for row in rows)
            else None
        ),
        "completion_tokens": (
            sum(row["completion_tokens"] for row in rows)
            if all(row["completion_tokens"] is not None for row in rows)
            else None
        ),
        **{key: sum(row[key] for row in rows) for key in KNOWN_USAGE_KEYS},
    }


def g01_request_plan(transport_retries=1, role_models=None) -> dict:
    """Count the bounded HTTP attempts for the three synthetic smoke scenarios."""
    cases = {case.case_id: case for case in seed_cases()}

    def attempts(role):
        return 1 + (role_models or {}).get(role, {}).get("transport_retries", transport_retries)

    scenarios = []
    for case_id, trigger_id, description in G01_SMOKE_SCENARIOS:
        case = cases[case_id]
        agents = route_case(case, trigger_id)["selected_agents"]
        scenarios.append({
            "scenario_id": f"{case_id}:v{case.version}:{trigger_id}",
            "description": description,
            "selected_agents": agents,
            # One initial and at most one discussion call per role, including its configured retries.
            "max_http_attempts": 2 * sum(attempts(role) for role in agents),
        })
    return {
        "scenarios": scenarios,
        "connection_max_http_attempts": attempts("general_reviewer"),
        "suite_max_http_attempts": attempts("general_reviewer") + sum(row["max_http_attempts"] for row in scenarios),
    }


class _GeneralReviewOutput(AgentOutput):
    agent_id: Literal["general_reviewer"]


def _plurality(opinions: list[dict]) -> str | None:
    counts = Counter(op["decision"] for op in opinions).most_common(2)
    if not counts:
        return None
    if len(counts) == 2 and counts[0][1] == counts[1][1]:
        return "DEFER_DECISION"
    return counts[0][0]


def _extract_conflict_keys(report: dict) -> list[str]:
    """Collect conflict dimensions and the fact keys linked by frozen evidence."""
    conflicts = report.get("unresolved_conflicts", report.get("conflicts", []))
    return conflict_fact_keys(conflicts, report.get("evidence_registry", []))


def _conflict_metrics(report):
    initial = report["conflicts"]
    unresolved = report["unresolved_conflicts"]
    return {
        "initial_conflicts": len(initial),
        "unresolved_conflicts": len(unresolved),
        "initial_conflict_fact_keys": conflict_fact_keys(initial, report["evidence_registry"]),
        "conflict_fact_keys": _extract_conflict_keys(report),
        "initial_conflict_evidence_pairs": conflict_evidence_pairs(initial),
        "conflict_evidence_pairs": conflict_evidence_pairs(unresolved),
    }


def _sanitized_config(config: LLMConfigInput, response_format_mode: str) -> dict:
    return {
        "provider": config.provider,
        "base_url": config.base_url,
        "model": config.model,
        "timeout_seconds": config.timeout_seconds,
        "temperature": config.temperature,
        "max_output_tokens": config.max_output_tokens,
        "prompt_version": prompt_version(response_format_mode),
        "thinking_mode": "disabled" if is_deepseek_endpoint(config) else "provider_default",
        "response_format_mode": response_format_mode,
    }


def _model_input_report(context: dict, opinion: dict | None = None) -> dict:
    """Audit the evidence actually passed to the provider, including peer citations."""
    peers = list(context["peer_opinions"])
    if context["prior_opinion"] is not None:
        peers.append(context["prior_opinion"])
    return {
        "trigger_event_id": context["trigger_event"]["event_id"],
        "case_snapshot": {
            "case_id": context["case_id"], "version": context["case_version"],
            "current_question": context["current_question"], "timeline": context["events"],
            "unplaced_records": context.get("unplaced_records", []),
        },
        "evidence_registry": context["evidence_registry"],
        "initial_opinions": peers, "final_opinions": [opinion] if opinion is not None else [],
        "discussion_records": [],
    }


def _model_context_matches_source(source: ResearchCase, trigger_id: str, context: dict,
                                  opinion: dict | None = None) -> bool:
    if context.keys() - _PROMPT_FIELDS:
        return False
    audit = audit_temporal_boundary(source, {**_model_input_report(context, opinion), "trigger_event_id": trigger_id})
    if not audit["passed"]:
        return False
    # Compare the standalone trigger and derived facts too: they are serialized
    # independently of the checked event list in the provider's request.
    if json.dumps(context["trigger_event"], sort_keys=True) != json.dumps(context["events"][-1], sort_keys=True):
        return False
    refs = context["evidence_registry"]
    allowed_values = {(ref["fact_key"], type(ref["value"]), ref["value"]) for ref in refs}
    allowed_ids = {ref["evidence_id"] for ref in refs}
    return (all((key, type(value), value) in allowed_values for key, value in context["current_facts"].items())
            and set(context.get("required_evidence_ids", [])) <= allowed_ids
            and all(set(conflict["evidence_ids"]) <= allowed_ids for conflict in context["conflicts"]))


def _single_llm_b0(source: ResearchCase, frozen: ResearchCase, trigger_id: str, llm: RunLLM | RoleLLMDispatcher,
                   *, rule_hints: Literal["on", "off"] = "on") -> dict:
    """Execute one non-specialist B0 LLM call over the exact shared frozen input."""
    started = time.monotonic()
    role = "general_reviewer"
    hint_settings = rule_hint_settings(rule_hints)
    review_input = _review_input(frozen)
    context = _prompt_context(review_input, rule_hints)
    conflicts = source_conflicts(frozen, [])
    context.update(
        agent_id=role, phase="initial", run_id="B0_llm",
        prior_opinion=None, peer_opinions=[], conflicts=conflicts,
    )
    registry = {item["evidence_id"]: item for item in context["evidence_registry"]}

    def validate(raw):
        output = _GeneralReviewOutput.model_validate(raw)
        try:
            refs = _verified_references(output, role, context["evidence_registry"])
        except WorkflowError as exc:
            raise ValueError("invalid role or evidence") from exc
        return {**output.model_dump(mode="json"), "evidence_refs": refs}

    opinion = None
    error_code = None
    llm.attempt_log = []
    llm.candidate_log = []
    cand_start = len(llm.candidate_log)
    try:
        result, metadata = llm._request(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False, allow_nan=False)},
            ],
            _GeneralReviewOutput.model_json_schema(),
            "mdt_general_review_opinion",
            validate,
            track_telemetry=True,
            registry=registry,
            expected_role=role,
        )
        opinion = {**result, "model_info": ModelInfo.model_validate(metadata).model_dump(mode="json")}
    except ProviderError as exc:
        error_code = exc.code
    except (ValidationError, ValueError):
        error_code = "LLM_INVALID_OUTPUT"
    finally:
        llm.close()

    wall_ms = round((time.monotonic() - started) * 1000, 2)
    first_attempt_candidate = llm.candidate_log[cand_start] if cand_start < len(llm.candidate_log) else None
    decision = opinion["decision"] if opinion else None
    report = _model_input_report(context, opinion)
    report.update(initial_opinions=[opinion] if opinion else [], final_decision=decision,
                  status="completed" if opinion else "failed", conflicts=conflicts, unresolved_conflicts=conflicts)
    return {
        "trajectory_id": "B0",
        **hint_settings,
        "execution_source": llm.execution_source,
        "input_case_version": frozen.version,
        "input_trigger_event_id": frozen.timeline[-1].event_id,
        "visible_events": len(frozen.timeline),
        "selected_agents": [role],
        "agent_calls": 1,
        "llm_calls": llm.metrics["llm_calls"],
        "retry_count": llm.metrics["retry_count"],
        "prompt_tokens": llm.metrics["prompt_tokens"],
        "completion_tokens": llm.metrics["completion_tokens"],
        **llm.usage_summary(),
        "discussion_rounds": 0,
        "valid_opinions": int(opinion is not None),
        "failed_calls": int(opinion is None),
        "error_code": error_code,
        "status": "completed" if opinion is not None else "failed",
        "pre_gate_decision": decision,
        "final_decision": decision,
        "missing_count": len(review_input["missing_information"]),
        "model_missing_fields": sorted(opinion["missing_information"]) if opinion else None,
        "cited_evidence_ids": sorted(set(opinion["evidence_ids"])) if opinion else [],
        **_conflict_metrics(report),
        "wall_clock_ms": wall_ms,
        "temporal_audit_passed": _model_context_matches_source(source, trigger_id, context, opinion),
        "temporal_audit": audit_temporal_boundary(source, report),
        "model_calls": [{"agent_id": role, "phase": "initial", "input": context, "wall_clock_ms": wall_ms,
                         "error_code": error_code, "http_attempts": llm.attempt_log,
                         "first_attempt_candidate": first_attempt_candidate}],
        "report": report,
        "validation_telemetry": llm.validation_summary(),
    }


def _llm_trajectory(
    original_case: ResearchCase,
    run_case: ResearchCase,
    trigger_id: str,
    method_id: str,
    llm: RunLLM | RoleLLMDispatcher,
    *,
    routing: str = "event",
    discussion: bool = True,
    rule_hints: Literal["on", "off"] = "on",
) -> dict:
    hint_settings = rule_hint_settings(rule_hints)
    started = time.monotonic()
    request = RunRequest(
        case_id=run_case.case_id,
        case_version=run_case.version,
        trigger_event_id=trigger_id,
        mode="llm",
        routing_mode=routing,
    )
    audit_source = original_case
    if method_id == "A1":
        # Reconstruct this arm's intended input directly from the full source.
        trigger = next(event for event in original_case.timeline if event.event_id == trigger_id)
        audit_source = original_case.model_copy(update={"timeline": [trigger]})
    input_checks = []
    calls = []
    llm.attempt_log = []
    llm.candidate_log = []

    def call_model(engine_context):
        context = _prompt_context(engine_context, rule_hints)
        input_checks.append(_model_context_matches_source(audit_source, trigger_id, context))
        started_call = time.monotonic()
        start_index = len(llm.attempt_log)
        cand_start = len(llm.candidate_log)
        record = {"agent_id": context["agent_id"], "phase": context["phase"], "input": context, "error_code": None}
        try:
            return llm(context)
        except ProviderError as exc:
            record["error_code"] = exc.code
            raise
        finally:
            first_attempt_candidate = llm.candidate_log[cand_start] if cand_start < len(llm.candidate_log) else None
            record.update(wall_clock_ms=round((time.monotonic() - started_call) * 1000, 2),
                          http_attempts=llm.attempt_log[start_index:],
                          first_attempt_candidate=first_attempt_candidate)
            calls.append(record)

    call_model.metrics = llm.metrics
    try:
        report = execute(run_case, request, f"llm_{method_id}", lambda *args: None, lambda: False,
                         llm=call_model, allow_discussion=discussion)
    finally:
        llm.close()
    wall_ms = round((time.monotonic() - started) * 1000, 2)
    audit = audit_temporal_boundary(audit_source, report)
    successful_calls = len(report["initial_opinions"]) + sum(
        rec["after"] is not None for rec in report["discussion_records"]
    )
    return {
        "trajectory_id": method_id,
        **hint_settings,
        "execution_source": llm.execution_source,
        "input_case_version": run_case.version,
        "input_trigger_event_id": trigger_id,
        "visible_events": len(report["case_snapshot"]["timeline"]),
        "selected_agents": report["routing"]["selected_agents"],
        "agent_calls": report["metrics"]["agent_calls"],
        "llm_calls": report["metrics"]["llm_calls"],
        "retry_count": report["metrics"]["retry_count"],
        "prompt_tokens": report["metrics"]["prompt_tokens"],
        "completion_tokens": report["metrics"]["completion_tokens"],
        **llm.usage_summary(),
        "discussion_rounds": report["discussion_rounds"],
        "valid_opinions": len(report["final_opinions"]),
        "failed_calls": report["metrics"]["agent_calls"] - successful_calls,
        "error_code": next((call["error_code"] for call in calls if call.get("error_code")), None),
        "status": report["status"],
        "pre_gate_decision": _plurality(report["final_opinions"]),
        "final_decision": report["final_decision"],
        "missing_count": len(report["safety"]["missing_information"]),
        "model_missing_fields": (sorted({field for op in report["final_opinions"] for field in op["missing_information"]})
                                 if report["final_opinions"] else None),
        "cited_evidence_ids": sorted({evidence_id for opinion in report["final_opinions"]
                                      for evidence_id in opinion["evidence_ids"]}),
        **_conflict_metrics(report),
        "wall_clock_ms": wall_ms,
        "temporal_audit_passed": audit["passed"] and bool(input_checks) and all(input_checks),
        "temporal_audit": audit,
        "model_calls": calls,
        "report": report,
        "validation_telemetry": llm.validation_summary(),
    }


def run_g01_smoke_suite(
    config: LLMConfigInput,
    *,
    transport=None,
    resolver=resolve_addresses,
    response_format_mode: str | None = None,
    sleep_seconds: float = 0.0,
    transport_retries: int = 1,
    role_configs: dict[str, RoleModel] | None = None,
    role_llm_factory: Callable[[], RunLLM | RoleLLMDispatcher] | None = None,
) -> dict:
    """Execute the Plan G01 / S1 end-to-end LLM compatibility & smoke validation suite."""
    suite_started = time.monotonic()
    if response_format_mode is None:
        response_format_mode = default_response_format(config)

    def make_llm():
        if role_llm_factory is not None:
            return role_llm_factory()
        if role_configs:
            return RoleLLMDispatcher(role_configs, transport=transport, resolver=resolver)
        return RunLLM(config, transport=transport, resolver=resolver, response_format_mode=response_format_mode,
                      transport_retries=transport_retries)

    conn_llm = make_llm()
    effective_roles = getattr(conn_llm, "role_configs", {})
    if role_configs and effective_roles != role_configs:
        conn_llm.close()
        raise ValueError("模型角色配置与冒烟实验计划不一致。")
    sanitized = (effective_roles["general_reviewer"].metadata() if effective_roles
                 else _sanitized_config(config, response_format_mode))
    t0 = time.monotonic()
    connection = {"ok": False, "error_code": None, "message": "", "wall_clock_ms": 0.0}
    try:
        res = conn_llm.test()
        connection.update(ok=True, message=res["message"], wall_clock_ms=round((time.monotonic() - t0) * 1000, 2))
    except ProviderError as exc:
        connection.update(ok=False, error_code=exc.code, message=exc.message,
                          wall_clock_ms=round((time.monotonic() - t0) * 1000, 2))
    finally:
        conn_llm.close()
    connection["metrics"] = {**conn_llm.metrics, **conn_llm.usage_summary()}

    cases_by_id = {case.case_id: case for case in seed_cases()}
    runs: list[dict] = []
    agg_telemetry = {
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
    for case_id, trigger_id, description in G01_SMOKE_SCENARIOS:
        if sleep_seconds > 0 and runs:
            time.sleep(sleep_seconds)
        case = cases_by_id[case_id]
        run_llm = make_llm()
        if (run_llm.execution_source != conn_llm.execution_source
                or getattr(run_llm, "role_configs", {}) != effective_roles):
            run_llm.close()
            raise ValueError("冒烟实验的角色配置或执行来源不一致。")
        request = RunRequest(case_id=case_id, case_version=1, trigger_event_id=trigger_id,
                             mode="llm", routing_mode="event")
        started = time.monotonic()
        try:
            report = execute(case, request, f"g01_{case_id}_{trigger_id}", lambda *args: None, lambda: False, llm=run_llm)
        finally:
            run_llm.close()
        wall_ms = round((time.monotonic() - started) * 1000, 2)
        audit = audit_temporal_boundary(case, report)
        telemetry = run_llm.validation_summary()
        for k in agg_telemetry:
            agg_telemetry[k] += telemetry[k]
        m = report["metrics"]

        runs.append({
            "scenario_id": f"{case_id}:v1:{trigger_id}",
            "description": description,
            "status": report["status"],
            "final_decision": report["final_decision"],
            "selected_agents": report["routing"]["selected_agents"],
            "valid_opinions": len(report["final_opinions"]),
            "discussion_rounds": report["discussion_rounds"],
            "conflicts_detected": len(report["conflicts"]),
            "unresolved_conflicts": len(report["unresolved_conflicts"]),
            "missing_information": report["safety"]["missing_information"],
            "metrics": {**m, **run_llm.usage_summary(), "wall_clock_ms": wall_ms},
            "validation_telemetry": telemetry,
            "temporal_audit": {
                "passed": audit["passed"],
                "leaked_count": audit["leaked_count"],
                "same_day_events_on_cutoff": audit["same_day_events_on_cutoff"],
            },
            "warnings": report["safety"]["warnings"],
        })

    all_completed = all(item["status"] == "completed" for item in runs)
    all_temporal_ok = all(item["temporal_audit"]["passed"] for item in runs)
    calls = agg_telemetry["first_attempt_calls"]
    cites = agg_telemetry["first_attempt_candidate_citations"]
    scenario_meters = [item["metrics"] for item in runs]
    prompt_complete = bool(scenario_meters) and all(m["prompt_tokens"] is not None for m in scenario_meters)
    completion_complete = bool(scenario_meters) and all(m["completion_tokens"] is not None for m in scenario_meters)
    usage_complete = prompt_complete and completion_complete
    total_prompt = sum(m["prompt_tokens"] for m in scenario_meters) if prompt_complete else None
    total_completion = sum(m["completion_tokens"] for m in scenario_meters) if completion_complete else None
    scenario_retries = sum(m["retry_count"] for m in scenario_meters)
    # Compatibility totals retain their original scenario-only denominator.
    # Accounting for a paid run must also include the initial connectivity probe.
    suite_usage = aggregate_usage_meters([connection["metrics"], *scenario_meters])

    return {
        "protocol_version": "g01-llm-smoke-v1",
        "execution_source": conn_llm.execution_source,
        **role_model_metadata(effective_roles),
        "suite_metrics": {**suite_usage, "wall_clock_ms": round((time.monotonic() - suite_started) * 1000, 2)},
        "model_config": sanitized,
        "connection_test": connection,
        "compatibility": {
            "connection_passed": connection["ok"],
            "all_scenarios_completed": all_completed,
            "all_temporal_audits_passed": all_temporal_ok,
            "usage_reported_complete": usage_complete,
            "total_prompt_tokens": total_prompt,
            "total_completion_tokens": total_completion,
            "scenario_retries": scenario_retries,
            "retry_recovery_rate": round(agg_telemetry["retry_recovered"] / scenario_retries, 4) if scenario_retries else None,
            "first_attempt_valid_rate": round(agg_telemetry["first_attempt_valid"] / calls, 4) if calls else None,
            "first_attempt_citation_valid_rate": round(agg_telemetry["first_attempt_valid_citations"] / cites, 4) if cites else None,
            "validation_totals": agg_telemetry,
        },
        "scenarios": runs,
    }


def evaluate_llm_ablation_matrix(
    case: ResearchCase,
    trigger_event_id: str,
    llm_factory: Callable[[], RunLLM | RoleLLMDispatcher],
    *,
    sleep_seconds: float = 0.0,
    interleave: bool = False,
    interleave_seed: int = 2026,
    repeat_index: int = 1,
    rule_hints: Literal["on", "off"] = "on",
    role_configs: dict[str, RoleModel] | None = None,
    trajectory_runner: Callable[[str, Callable[[], dict]], dict] | None = None,
) -> dict:
    """Run paired B0–B3 and A1/A3/A4 ablations over a frozen cutoff using real/injected LLM calls."""
    hint_settings = rule_hint_settings(rule_hints)
    require_visible_registration(case, trigger_event_id)
    matrix_started = time.monotonic()
    frozen = freeze_context(case, trigger_event_id)

    effective_roles = role_configs
    executed = 0

    def get_trace(mid, *, routing="event", discussion=True):
        def run():
            nonlocal executed, effective_roles
            if executed and sleep_seconds > 0:
                time.sleep(sleep_seconds)
            executed += 1
            llm = llm_factory()
            actual_roles = getattr(llm, "role_configs", {})
            if effective_roles is not None and effective_roles != actual_roles:
                llm.close()
                raise ValueError("模型角色配置与本次配对实验不一致。")
            effective_roles = actual_roles
            if mid == "B0":
                return _single_llm_b0(case, frozen, trigger_event_id, llm, rule_hints=rule_hints)
            run_case = frozen.model_copy(update={"timeline": [frozen.timeline[-1]]}) if mid == "A1" else frozen
            return _llm_trajectory(case, run_case, trigger_event_id, mid, llm,
                                   routing=routing, discussion=discussion, rule_hints=rule_hints)

        return trajectory_runner(mid, run) if trajectory_runner is not None else run()

    order = trajectory_order(case, trigger_event_id, interleave=interleave, seed=interleave_seed, repeat_index=repeat_index)
    traces = {mid: get_trace(mid, **TRAJECTORY_SETTINGS[mid]) for mid in order}
    b0, b1, shared, a1, a3, a4 = (traces[mid] for mid in TRAJECTORY_SETTINGS)

    def row(mid: str, name: str, category: str, strategy: str, trace: dict, note: str, *, gate: bool) -> dict:
        return {
            **{key: value for key, value in trace.items() if key not in {"report", "model_calls", "temporal_audit"}},
            "method_id": mid,
            "name": f"{mid} · {name}",
            "category": category,
            "routing_strategy": strategy,
            "key_finding": note,
            "gate_applied": gate,
            "final_decision": trace["final_decision"] if gate else trace["pre_gate_decision"],
        }

    methods = [
        row("B0", "单审阅者", "基线对照", "通用审阅", b0, "通用单模型独立审阅共同冻结输入。", gate=False),
        row("B1", "固定全员无协商", "基线对照", "固定四专科", b1, "固定四科独立初审，相对多数聚合（平票暂缓）。", gate=False),
        row("B2", "事件路由与定向协商", "基线对照", "事件路由", shared, "与 B3 共享真实模型轨迹，记录门控前聚合结论。", gate=False),
        row("B3", "完整工作流", "基线对照", "事件路由", shared, "事件路由 + 有界定向协商 + 证据与资料安全门控。", gate=True),
        row("A1", "仅当前事件", "单因素消融", "事件路由", a1, f"相对 B3 移除 {len(frozen.timeline) - 1} 条前序事件。", gate=True),
        row("A3", "固定全员", "单因素消融", "固定四专科", a3, "相对 B3 仅改为固定全员路由，保留协商与门控。", gate=True),
        row("A4", "关闭协商", "单因素消融", "事件路由", a4, "相对 B3 仅关闭讨论轮次，保留冲突检测与门控。", gate=True),
    ]
    fixed_calls = a3["agent_calls"]
    routed_calls = shared["agent_calls"]
    unique_trajectories = (b0, b1, shared, a1, a3, a4)
    sources = {trace["execution_source"] for trace in unique_trajectories}
    if len(sources) != 1:
        raise ValueError("配对轨迹的模型执行来源不一致。")
    return {
        "protocol_version": "llm-matrix-v2",
        "execution_mode": "llm",
        "execution_source": sources.pop(),
        "trajectory_execution_order": order,
        "interleave_methods": interleave, "interleave_seed": interleave_seed,
        **hint_settings,
        **role_model_metadata(effective_roles),
        "case_id": case.case_id,
        "case_version": case.version,
        "trigger_event_id": trigger_event_id,
        "visible_events": len(frozen.timeline),
        "suite_metrics": {
            **aggregate_usage_meters(unique_trajectories),
            "wall_clock_ms": round((time.monotonic() - matrix_started) * 1000, 2),
        },
        "methods": methods,
        "trajectories": {trace["trajectory_id"]: trace for trace in unique_trajectories},
        "fixed_total_calls": fixed_calls,
        "routed_total_calls": routed_calls,
        "call_saving_pct": round(100 * (fixed_calls - routed_calls) / fixed_calls) if fixed_calls else 0,
    }
