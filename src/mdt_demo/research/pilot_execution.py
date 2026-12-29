"""Public execution plan for a selected G05 batch. The detached reader uses only stdlib."""

import math
import re
from urllib.parse import urlsplit

from .pilot_run_audit import _DEFAULT_ORDER, _ROLES, _digest, _planned_order


IMPLEMENTATION = (
    "scripts/run_llm_benchmark.py", "src/mdt_demo/schemas.py",
    *(f"src/mdt_demo/research/{module}.py" for module in (
        "acrin_timing", "agent_settings", "blind_review", "canonical_rules", "cohort_freeze", "cohort_split",
        "consensus_metrics", "datasets", "engine", "experiments", "llm_benchmark", "llm_checkpoint",
        "pilot_budget", "pilot_execution", "pilot_planning", "pilot_run_audit", "provider", "provider_config",
        "role_models", "schemas", "temporal_audit", "workflow_designer",
    )),
)
_SHA = re.compile(r"[a-f0-9]{64}")
_SECRET = re.compile(r"(?i)(?:sk-|ghp_|github_pat_|bearer\s+|api[_-]?key[=:])[\w.-]{8,}")
_SCHEMA_KEYS = {"system_prompt_sha256", "general_schema_sha256", "specialist_schema_sha256"}
_ROLE_KEYS = {"provider", "base_url", "model", "temperature", "timeout_seconds", "max_output_tokens",
              "response_format_mode", "thinking_mode", "transport_retries", "prompt_version"}
_HINTS = ["required_fields", "required_evidence_ids", "missing_information"]


def _check_role(role):
    if not isinstance(role, dict) or role.keys() != _ROLE_KEYS:
        raise ValueError("执行计划须使用完整的公开角色设置。")
    for key in ("model", "base_url", "prompt_version"):
        text = role[key]
        if not isinstance(text, str) or not text.strip() or not text.isprintable() or _SECRET.search(text):
            raise ValueError("执行计划的公开字段无效。")
    url = urlsplit(role["base_url"])
    if (role["provider"] != "openai-compatible" or len(role["model"]) > 160
            or url.scheme != "https" or not url.hostname or "@" in url.netloc or url.query or url.fragment
            or role["response_format_mode"] not in ("json_object", "json_schema")
            or role["thinking_mode"] not in ("enabled", "disabled", "provider_default")
            or type(role["temperature"]) is not float or not 0 <= role["temperature"] <= 2
            or type(role["timeout_seconds"]) is not float or not 1 <= role["timeout_seconds"] <= 60
            or type(role["max_output_tokens"]) is not int or not 128 <= role["max_output_tokens"] <= 8192
            or type(role["transport_retries"]) is not int or role["transport_retries"] != 1):
        raise ValueError("执行计划的角色地址或生成参数无效。")


def execution_plan(entry):
    """Rebuild from the effective batch fields, never from a duplicate copy of the approved JSON."""
    controls = entry["execution_controls"]
    roles = entry["role_models"]
    runtime = entry["runtime"]
    files = entry["implementation_sha256"]
    commit = entry["code_commit"]
    hints = entry["rule_hints_mode"]
    binding = entry["dataset"]["dev_selection"]
    if (entry["protocol_version"] != "llm-paired-batch-v2"
            or controls.keys() != _SCHEMA_KEYS | {"sleep_seconds", "public_dns"}
            or type(controls["public_dns"]) is not bool or type(controls["sleep_seconds"]) is not float
            or not math.isfinite(controls["sleep_seconds"]) or controls["sleep_seconds"] < 0
            or any(not _SHA.fullmatch(controls[k]) for k in _SCHEMA_KEYS)
            or files.keys() != set(IMPLEMENTATION) or any(not _SHA.fullmatch(v) for v in files.values())
            or runtime.keys() != {"python", "httpx", "pydantic"}
            or any(not re.fullmatch(r"[0-9][0-9a-zA-Z.+_-]{0,63}", v) for v in runtime.values())
            or (commit is not None and not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", commit))
            or hints not in ("on", "off") or entry["withheld_rule_hint_keys"] != (_HINTS if hints == "off" else [])
            or type(entry["interleave_methods"]) is not bool or type(entry["interleave_seed"]) is not int
            or type(entry["repeat_index"]) is not int or entry["repeat_index"] != 1 or roles.keys() != _ROLES
            or entry["heterogeneous_roles"] is not (len({_digest(r) for r in roles.values()}) > 1)):
        raise ValueError("开发批次的执行参数或实现指纹不完整。")
    for role in roles.values():
        _check_role(role)
    reviewer = {key: entry[key] for key in _ROLE_KEYS - {"max_output_tokens", "transport_retries"}}
    reviewer.update(max_output_tokens=entry["max_output_tokens_per_request"],
                    transport_retries=entry.get("transport_retries", 1))
    if _digest(reviewer) != _digest(roles["general_reviewer"]):
        raise ValueError("批次默认配置与通用审阅者不一致。")
    ids = entry["dataset"]["scenario_filter"]
    orders = [_planned_order(entry, sid) for sid in ids]
    if "scenarios" in entry and (
        [r["scenario_id"] for r in entry["scenarios"]] != ids
        or [r["trajectory_execution_order"] for r in entry["scenarios"]] != orders
        or entry["trajectory_ids"] != list(_DEFAULT_ORDER)
    ):
        raise ValueError("计划截点或轨迹顺序与交错设置不符。")
    return {
        "protocol_version": "acrin-dev-execution-v1", "run_binding_sha256": _digest(binding),
        "request_limit": binding["request_limit"],
        # Remains valid for partial runs, resumed attempts and heterogeneous roles.
        "max_output_tokens_at_request_limit": binding["request_limit"] * max(
            r["max_output_tokens"] for r in roles.values()
        ),
        "trajectory_ids": list(_DEFAULT_ORDER), "trajectory_order_sha256": _digest(orders),
        **{k: entry[k] for k in (
            "interleave_methods", "interleave_seed", "repeat_index", "rule_hints_mode", "withheld_rule_hint_keys",
            "role_models", "heterogeneous_roles", "runtime", "implementation_sha256", "code_commit",
        )},
        **controls,
    }


def check_execution(entry, expected=None):
    """Accept old archives without claiming an execution commitment for them."""
    if not ({"execution_plan_sha256", "execution_controls"} & entry.keys()) and expected is None:
        return None
    try:
        fingerprint = _digest(execution_plan(entry))
        if (entry["execution_plan_sha256"] != fingerprint
                or (expected is not None and fingerprint != expected.lower())):
            raise ValueError
        return fingerprint
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise ValueError("开发执行计划与批次配置、实现或独立留存摘要不符。") from None


def request_digest(entry, role, fallback):
    settings = entry["role_models"][role]
    if fallback:
        if settings["thinking_mode"] == "provider_default":
            raise ValueError("未指定思考参数时不能发生思考参数回退。")
        settings = {**settings, "thinking_mode": "provider_default"}
    schema = "general_schema_sha256" if role == "general_reviewer" else "specialist_schema_sha256"
    return _digest([role, settings, entry["execution_controls"][schema],
                    entry["execution_controls"]["system_prompt_sha256"]])


def check_trace_execution(entry, trace):
    """Bind retained attempts and accepted opinions to their scheduled role. No raw text is required."""
    if trace["withheld_rule_hint_keys"] != entry["withheld_rule_hint_keys"]:
        raise ValueError("轨迹的规则提示与执行计划不一致。")
    report = trace["report"]
    accepted = {(op["agent_id"], "initial"): op for op in report["initial_opinions"]}
    current = {r: op for (r, _), op in accepted.items()}
    if len(current) != len(report["initial_opinions"]):
        raise ValueError("同一角色有重复初审意见。")
    for discussion in report["discussion_records"]:
        role = discussion["agent_id"]
        if role not in current or _digest(discussion["before"]) != _digest(current[role]):
            raise ValueError("讨论前的意见与该角色的初审记录不符。")
        if discussion["after"] is None:
            del current[role]
        else:
            if discussion["after"]["agent_id"] != role:
                raise ValueError("讨论意见与调度角色不符。")
            current[role] = accepted[role, "discussion"] = discussion["after"]
    if _digest(report["final_opinions"]) != _digest(list(current.values())):
        raise ValueError("最终意见与初审或讨论记录不符。")
    for call in trace["model_calls"]:
        role = call["agent_id"]
        attempts = call["http_attempts"]
        fallback = False
        for i, attempt in enumerate(attempts):
            if attempt.get("request_settings_sha256") != request_digest(entry, role, fallback):
                raise ValueError("HTTP 尝试与角色执行设置不符。")
            if attempt["error_kind"] == "http_thinking_rejected":
                if (i or len(attempts) != 2 or attempt["error_code"] != "LLM_REQUEST_REJECTED"
                        or entry["role_models"][role]["thinking_mode"] == "provider_default"):
                    raise ValueError("思考参数的回退记录无效。")
                fallback = True
        if opinion := accepted.get((role, call["phase"])):
            info = {k: entry["role_models"][role][k] for k in ("provider", "model", "prompt_version")}
            info["attempts"] = len(attempts)
            for key in ("prompt_tokens", "completion_tokens"):
                values = [a[key] for a in attempts]
                info[key] = None if None in values else sum(values)
            if not attempts or attempts[-1]["error_code"] is not None or _digest(opinion["model_info"]) != _digest(info):
                raise ValueError("有效意见的模型、尝试次数或用量与执行记录不符。")
