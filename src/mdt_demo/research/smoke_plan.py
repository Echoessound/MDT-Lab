"""Public G01 plan, bound to the effective role parameters and the three synthetic cutoffs."""

import hashlib
import math
from pathlib import Path
import re

from .engine import freeze_context
from .experiments import digest, encoded
from .llm_benchmark import G01_SMOKE_SCENARIOS, g01_request_plan
from .provider import SYSTEM_PROMPT
from .provider_config import LLMConfigInput
from .role_models import BENCHMARK_ROLES, RoleModel, role_model_metadata
from .schemas import MAX_TRANSPORT_RETRIES, AgentOutput
from .seeds import seed_cases


_ROOT = Path(__file__).resolve().parents[3]
_IMPLEMENTATION = (
    "scripts/run_llm_benchmark.py", "src/mdt_demo/schemas.py",
    *(f"src/mdt_demo/research/{module}.py" for module in (
        "smoke_plan", "smoke_evidence", "llm_benchmark", "engine", "schemas", "seeds", "provider",
        "provider_config", "agent_settings", "role_models", "consensus_metrics", "temporal_audit", "experiments",
    )),
)
_SECRET = re.compile(r"(?i)(?:sk-|ghp_|github_pat_|bearer\s+|api[_-]?key[=:])[\w.-]{8,}")


def _validate_role(role: RoleModel) -> None:
    if (type(role.transport_retries) is not int or not 1 <= role.transport_retries <= MAX_TRANSPORT_RETRIES
            or role.thinking_mode not in ("enabled", "disabled", "provider_default")
            or role.response_format_mode not in ("json_schema", "json_object")
            or not role.config.model.isprintable() or not role.config.base_url.isprintable()
            or _SECRET.search(role.config.model) or _SECRET.search(role.config.base_url)):
        raise ValueError("G01 角色参数无效。")


def credentials_absent(text: str, roles: dict[str, RoleModel]) -> None:
    """Never include a configured credential even if it was copied into a public parameter."""
    for role in roles.values():
        key = role.config.api_key
        if key and key.get_secret_value() and encoded(key.get_secret_value())[1:-1] in text:
            raise ValueError("记录中存在不可发布的配置内容。")


def smoke_plan(roles: dict[str, RoleModel], *, public_dns: bool, sleep_seconds: float) -> dict:
    if (set(roles) != set(BENCHMARK_ROLES) or type(public_dns) is not bool
            or type(sleep_seconds) not in (int, float) or not math.isfinite(sleep_seconds) or sleep_seconds < 0):
        raise ValueError("G01 计划参数无效。")
    for settings in roles.values():
        _validate_role(settings)
    metadata = role_model_metadata(roles)
    credentials_absent(encoded(metadata), roles)
    request_plan = g01_request_plan(role_models=metadata["role_models"])
    inputs = {case.case_id: case for case in seed_cases()}

    def token_bound(role_id):
        settings = roles[role_id]
        return (1 + settings.transport_retries) * settings.config.max_output_tokens

    for row, (case_id, event_id, _) in zip(request_plan["scenarios"], G01_SMOKE_SCENARIOS, strict=True):
        frozen = freeze_context(inputs[case_id], event_id)
        row.update(
            frozen_input_sha256=digest(frozen.model_dump(mode="json")),
            visible_events=len(frozen.timeline),
            max_output_tokens=2 * sum(token_bound(role) for role in row["selected_agents"]),
        )
    probe = token_bound("general_reviewer")
    return {
        "protocol_version": "g01-smoke-plan-v1",
        **metadata, **request_plan,
        "connection_max_output_tokens": probe,
        "suite_max_output_tokens": probe + sum(row["max_output_tokens"] for row in request_plan["scenarios"]),
        "public_dns": public_dns, "sleep_seconds": float(sleep_seconds),
        "system_prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
        "opinion_schema_sha256": digest(AgentOutput.model_json_schema()),
        "implementation_sha256": {
            name: hashlib.sha256((_ROOT / name).read_bytes()).hexdigest() for name in _IMPLEMENTATION
        },
    }


def replay_roles(plan: dict) -> dict[str, RoleModel]:
    """Reconstruct no-key roles from a saved plan. Only allow explicitly public model fields."""
    keys = ("base_url", "model", "provider", "timeout_seconds", "temperature", "max_output_tokens")
    roles = {}
    for name in BENCHMARK_ROLES:
        row = plan["role_models"][name]
        config = LLMConfigInput.model_validate({k: row[k] for k in keys})
        roles[name] = RoleModel(config, row["response_format_mode"], row["thinking_mode"], row["transport_retries"])
    expected = smoke_plan(roles, public_dns=plan["public_dns"], sleep_seconds=plan["sleep_seconds"])
    if digest(plan) != digest(expected):
        raise ValueError("G01 角色设置、截点、实现或上限不符。")
    return roles
