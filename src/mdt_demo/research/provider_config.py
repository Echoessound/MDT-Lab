"""Shared provider contracts and URL validation, independent of storage and HTTP execution."""

from contextlib import contextmanager
import ipaddress
import itertools
import socket
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

class ProviderError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 502, *, attempts: int = 0):
        super().__init__(code)
        self.code, self.message, self.status_code, self.attempts = code, message, status_code, attempts


def canonical_url(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise ValueError("模型服务地址格式无效") from None
    if (parsed.scheme != "https" or not host or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ValueError("模型服务必须使用不含账号、查询参数或片段的 HTTPS 地址")
    host = host.lower().rstrip(".")
    if host == "localhost" or "." not in host or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("模型服务不允许使用本机或内网地址")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError("模型服务不允许使用本机或内网地址")
    return urlunsplit(("https", parsed.netloc.lower(), parsed.path.rstrip("/"), "", ""))


class LLMConfigInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)
    provider: str = "openai-compatible"
    base_url: str = "https://api.openai.com/v1"
    model: str = Field(min_length=1, max_length=160)
    api_key: SecretStr | None = None
    timeout_seconds: float = Field(default=20, ge=1, le=60)
    temperature: float = Field(default=0, ge=0, le=2)
    max_output_tokens: int = Field(default=1200, ge=128, le=8192)

    @field_validator("provider")
    @classmethod
    def supported_provider(cls, value):
        if value != "openai-compatible":
            raise ValueError("当前支持 openai-compatible 接口")
        return value

    @field_validator("base_url")
    @classmethod
    def secure_url(cls, value):
        return canonical_url(value)

    @field_validator("api_key")
    @classmethod
    def bounded_key(cls, value):
        if value is not None:
            secret = value.get_secret_value()
            if len(secret) > 1024 or any(char in secret for char in "\r\n\x00"):
                raise ValueError("密钥格式无效")
        return value


def resolve_addresses(host: str) -> list[str]:
    return list({item[4][0] for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)})


def _validate_public_ips(addresses: list[str]) -> list[str]:
    cleaned = list(dict.fromkeys(str(addr).strip() for addr in addresses if str(addr).strip()))
    if not cleaned:
        raise ProviderError("LLM_DNS_ERROR", "模型服务域名未返回可用公网地址，请检查网络与 DNS 服务。")
    try:
        parsed = [ipaddress.ip_address(value) for value in cleaned]
    except ValueError:
        raise ProviderError("LLM_DNS_ERROR", "模型服务域名解析结果格式无效。") from None
    if not all(addr.is_global and not addr.is_multicast for addr in parsed):
        raise ProviderError("LLM_PRIVATE_DESTINATION", "模型服务解析到了非公开地址，已拒绝连接。", 422)
    return cleaned


def resolve_public_doh_addresses(
    host: str,
    *,
    doh_url: str = "https://dns.google/resolve",
    transport=None,
    timeout: float = 10.0,
) -> list[str]:
    """Resolve global IPv4 addresses via HTTPS DoH and validate every candidate."""
    target = (host or "").strip().lower().rstrip(".")
    if not target:
        raise ProviderError("LLM_DNS_ERROR", "模型服务域名为空，无法执行公网 DNS 解析。")
    try:
        with httpx.Client(trust_env=False, transport=transport, timeout=timeout) as client:
            resp = client.get(doh_url, params={"name": target, "type": "A"})
            resp.raise_for_status()
            dns = resp.json()
    except (httpx.HTTPError, ValueError):
        raise ProviderError("LLM_DNS_ERROR", "公网 DoH 域名解析失败，请检查网络与 DNS 服务。") from None
    if not isinstance(dns, dict) or dns.get("Status") != 0:
        raise ProviderError("LLM_DNS_ERROR", "公网 DoH 返回了失败的解析状态。")
    questions = dns.get("Question")
    if not isinstance(questions, list) or not questions or str(questions[0].get("name", "")).lower().rstrip(".") != target:
        raise ProviderError("LLM_DNS_ERROR", "公网 DoH 响应与目标域名不匹配。")
    answers = dns.get("Answer")
    if not isinstance(answers, list):
        raise ProviderError("LLM_DNS_ERROR", "公网 DoH 响应缺少有效解析记录。")

    cname_name = target
    for _ in range(len(answers)):
        advanced = False
        for record in answers:
            if not isinstance(record, dict):
                continue
            rname = str(record.get("name", "")).lower().rstrip(".")
            if rname == cname_name and record.get("type") == 5:
                nxt = str(record.get("data", "")).lower().rstrip(".")
                if nxt and nxt != cname_name:
                    cname_name = nxt
                    advanced = True
                    break
        if not advanced:
            break

    ipv4s = [
        str(record.get("data", "")).strip()
        for record in answers
        if isinstance(record, dict)
        and str(record.get("name", "")).lower().rstrip(".") == cname_name
        and record.get("type") == 1
    ]
    return _validate_public_ips(ipv4s)


@contextmanager
def public_dns_routing(
    host: str,
    *,
    addresses: list[str] | None = None,
    doh_url: str = "https://dns.google/resolve",
    transport=None,
    timeout: float = 10.0,
):
    """Pin socket resolution for `host` to verified public IPs and rotate across them per connection."""
    target = (host or "").strip().lower().rstrip(".")
    resolved = _validate_public_ips(
        addresses
        if addresses is not None
        else resolve_public_doh_addresses(target, doh_url=doh_url, transport=transport, timeout=timeout)
    )
    orig_lookup = socket.getaddrinfo
    counter = itertools.count()

    def lookup_public(req_host, port, *args, **kwargs):
        text_host = (
            req_host.decode("ascii", errors="ignore")
            if isinstance(req_host, bytes)
            else str(req_host or "")
        ).strip().lower().rstrip(".")
        if text_host == target:
            if port is None:
                results = []
                for addr in resolved:
                    results.extend(orig_lookup(addr, None, *args, **kwargs))
                return results
            start = next(counter) % len(resolved)
            ordered = resolved[start:] + resolved[:start]
            results = []
            for addr in ordered:
                results.extend(orig_lookup(addr, port, *args, **kwargs))
            return results
        return orig_lookup(req_host, port, *args, **kwargs)

    socket.getaddrinfo = lookup_public
    try:
        yield list(resolved)
    finally:
        socket.getaddrinfo = orig_lookup
