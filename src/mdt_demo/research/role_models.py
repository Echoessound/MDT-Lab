"""Validated role overrides and per-trajectory dispatch for paired LLM experiments."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr, ValidationError

from .agent_settings import RunLLMGroup
from .provider import RunLLM, default_response_format, is_deepseek_endpoint, prompt_version, summarize_validation
from .provider_config import LLMConfigInput, ProviderError
from .schemas import MAX_TRANSPORT_RETRIES, ROLES


BENCHMARK_ROLES = (*ROLES, "general_reviewer")
_ALIASES = {"max_tokens": "max_output_tokens", "timeout": "timeout_seconds"}
_CONFIG_FIELDS = {"provider", "base_url", "model", "temperature", "max_output_tokens", "timeout_seconds"}
_OVERRIDE_FIELDS = _CONFIG_FIELDS | set(_ALIASES) | {"api_key_env", "json_mode", "thinking_mode", "transport_retries"}


class _RequestOptions(BaseModel):
    json_mode: Literal["json_schema", "json_object"] | None = None
    thinking_mode: Literal["auto", "enabled", "disabled", "provider_default"] = "auto"
    transport_retries: int = Field(default=1, ge=1, le=MAX_TRANSPORT_RETRIES, strict=True)


@dataclass(frozen=True)
class RoleModel:
    config: LLMConfigInput
    response_format_mode: str
    thinking_mode: str
    transport_retries: int

    def metadata(self) -> dict:
        return {
            # Serialize float defaults just like explicit values before computing plan digests.
            **self.config.model_dump(mode="json", include=_CONFIG_FIELDS),
            "response_format_mode": self.response_format_mode,
            "thinking_mode": self.thinking_mode,
            "prompt_version": prompt_version(self.response_format_mode),
            "transport_retries": self.transport_retries,
        }


def _unique_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("角色配置含有重复字段。")
        data[key] = value
    return data


def _canonical_fields(values: dict) -> dict:
    if any(alias in values and canonical in values for alias, canonical in _ALIASES.items()):
        raise ValueError("角色配置重复指定同一参数的两个名称。")
    return {_ALIASES.get(key, key): value for key, value in values.items()}


def _role_overrides(path: Path):
    try:
        overrides = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError("无法读取角色配置 JSON。") from None
    if not isinstance(overrides, dict) or set(overrides) - set(BENCHMARK_ROLES):
        raise ValueError("角色配置包含未知角色或顶层格式无效。")
    for role, data in overrides.items():
        if not isinstance(data, dict) or set(data) - _OVERRIDE_FIELDS:
            raise ValueError(f"{role} 只能提供允许的角色配置字段，密钥请通过 api_key_env 指定。")
    return overrides


def check_role_retries(path: Path, expected: int):
    """Inspect only the retry policy, without resolving credentials or constructing providers."""
    for values in _role_overrides(path).values():
        retries = values.get("transport_retries", expected)
        if type(retries) is not int or retries != expected:
            raise ValueError("角色重试次数与选样方案不一致。")


def load_role_configs(path: Path, *, defaults: dict, environ: Mapping[str, str | None]
                      ) -> tuple[dict[str, RoleModel], list[dict]]:
    """Validate all five resolved roles locally. Diagnostics contain only recognized fields."""
    return resolve_role_configs(_role_overrides(path), defaults=defaults, environ=environ)


def resolve_role_configs(overrides: dict, *, defaults: dict, environ: Mapping[str, str | None] | None
                         ) -> tuple[dict[str, RoleModel], list[dict]]:
    """Resolve one validated snapshot. None skips credentials, an empty mapping still requires keys."""
    base = _canonical_fields({key: value for key, value in defaults.items() if key in _OVERRIDE_FIELDS})
    configs = {}
    issues = []
    for role in BENCHMARK_ROLES:
        data = overrides.get(role, {})
        values = {**base, **_canonical_fields(data)}
        role_issues = []
        env_name = values.get("api_key_env")
        key = (environ.get(env_name) or "").strip() if environ is not None and isinstance(env_name, str) else ""
        if (environ is not None and not key) or not isinstance(env_name, str) or not env_name.strip():
            role_issues.append({"field": "api_key_env", "reason": "missing"})
        try:
            config = LLMConfigInput.model_validate({
                **{k: v for k, v in values.items() if k in _CONFIG_FIELDS},
                "api_key": SecretStr(key) if key else None,
            })
            if "base_url" in data and "api_key_env" not in data:
                # Changing the recipient of a credential needs an explicit env binding.
                try:
                    base_host = urlsplit(base.get("base_url") or "").netloc.lower()
                except ValueError:
                    base_host = ""
                if urlsplit(config.base_url).netloc != base_host:
                    role_issues.append({"field": "api_key_env", "reason": "new_endpoint_requires_key_binding"})
        except ValidationError as exc:
            role_issues.extend({"field": e["loc"][0], "reason": e["type"]}
                               for e in exc.errors(include_input=False, include_context=False, include_url=False))
        try:
            options = _RequestOptions.model_validate({k: v for k, v in values.items()
                                                      if k in _RequestOptions.model_fields})
        except ValidationError as exc:
            role_issues.extend({"field": e["loc"][0], "reason": e["type"]}
                               for e in exc.errors(include_input=False, include_context=False, include_url=False))
        if role_issues:
            issues.extend({"role": role, **issue} for issue in role_issues)
            continue
        thinking = options.thinking_mode
        if thinking == "auto":
            thinking = "disabled" if is_deepseek_endpoint(config) else "provider_default"
        configs[role] = RoleModel(config, options.json_mode or default_response_format(config),
                                  thinking, options.transport_retries)
    return configs, issues


def role_model_metadata(configs: Mapping[str, RoleModel] | None) -> dict:
    models = {role: settings.metadata() for role, settings in (configs or {}).items()}
    first = next(iter(models.values()), None)
    return {"role_models": models, "heterogeneous_roles": any(model != first for model in models.values())}


def credentials_absent(text: str, roles: Mapping[str, RoleModel]) -> None:
    """Reject a configured credential copied into a public field of canonical JSON."""
    for role in roles.values():
        key = role.config.api_key
        if key and key.get_secret_value() and json.dumps(key.get_secret_value(), ensure_ascii=False)[1:-1] in text:
            raise ValueError("记录中存在不可发布的配置内容。")


class RoleLLMDispatcher:
    """Keep per-role credentials local while publishing one meter and log per trajectory."""

    def __init__(self, role_configs: Mapping[str, RoleModel], *, llm_class=RunLLM, **provider_kwargs):
        if set(role_configs) != set(BENCHMARK_ROLES):
            raise ValueError("运行需要全部五个角色的有效配置。")
        self.role_configs = dict(role_configs)
        self._generators = {
            role: llm_class(settings.config, response_format_mode=settings.response_format_mode,
                            thinking_mode=settings.thinking_mode, transport_retries=settings.transport_retries,
                            **provider_kwargs)
            for role, settings in role_configs.items()
        }
        sources = {generator.execution_source for generator in self._generators.values()}
        if len(sources) != 1:
            self.close()
            raise ValueError("角色模型的执行来源必须一致。")
        self.execution_source = sources.pop()
        self._group = RunLLMGroup(self._generators, [])
        # The engine may retain this dict before the first call. Refresh it in place after every attempt.
        self.metrics = self._group.metrics
        self.before_http_attempt = self.after_http_attempt = None
        self.attempt_log = self.candidate_log = None

    def _after_attempt(self, _role_meter):
        self.metrics.update(self._group.metrics)
        if self.after_http_attempt is not None:
            self.after_http_attempt({**self.metrics, **self.usage_summary()})

    def _generator(self, role: str) -> RunLLM:
        if role not in self._generators:
            raise ProviderError("LLM_NOT_CONFIGURED", "未配置本次调用的角色模型。", 409)
        generator = self._generators[role]
        generator.before_http_attempt = self.before_http_attempt
        generator.after_http_attempt = self._after_attempt
        generator.attempt_log = self.attempt_log
        generator.candidate_log = self.candidate_log
        return generator

    def __call__(self, context: dict) -> dict:
        return self._generator(context["agent_id"])(context)

    def _request(self, *args, **kwargs):
        return self._generator("general_reviewer")._request(*args, **kwargs)

    def test(self) -> dict:
        return self._generator("general_reviewer").test()

    def usage_summary(self) -> dict:
        return self._group.usage_summary()

    def validation_summary(self) -> dict:
        totals = {}
        modes = set()
        for role, generator in self._generators.items():
            for key, value in generator.validation_telemetry.items():
                totals[key] = totals.get(key, 0) + value
            if generator.validation_telemetry["first_attempt_calls"]:
                modes.add(self.role_configs[role].response_format_mode)
        if not modes:
            modes = {settings.response_format_mode for settings in self.role_configs.values()}
        return summarize_validation(totals, modes.pop() if len(modes) == 1 else "mixed")

    def close(self):
        for generator in self._generators.values():
            generator.close()
