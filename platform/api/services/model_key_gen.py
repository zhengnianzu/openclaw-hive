"""Shared model-gateway API key dynamic provisioning service (settings/key_gen.yaml).

Used by both single-instance HIVE submission (``api/routers/instances.py``) and
HIVE native per-case chains (``api/services/chain_hive_sandbox.py``) so both paths
share 100% identical ``key_gen.yaml`` rule matching, 40-byte UTF-8 key-name truncation,
upstream error extraction, and strict secret redaction (zero token/key leakage).
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any, Callable, Mapping, Optional
import urllib.parse

import httpx
import yaml

from ..core.config import settings

# Key name UTF-8 byte cap: upstream tokenfly rejects names > ~41 bytes with HTTP 200
# {"message": "Token name is too long"}. Keep conservative 40 bytes across all callers.
KEY_NAME_MAX_BYTES = 40

# Priority-ordered upstream failure message fields across supported model gateways.
UPSTREAM_MSG_FIELDS: tuple[str, ...] = ("message", "msg", "error", "detail", "error_msg")

_QUERY_SECRET_PARAM_RE = re.compile(
    r"((?:[?&]|(?<![A-Za-z0-9_]))(?:token|api_key|apikey|secret|access_token|auth_token)\s*[=:]\s*)([^\s&#,'\"\]\}。，；;]+)",
    re.IGNORECASE,
)


class UpstreamKeyError(Exception):
    """Raised when key_gen upstream explicitly rejects a request (e.g. HTTP 200 success:false)."""


def extract_upstream_message(data: Any) -> str:
    """Extract a human-readable error reason from an upstream JSON body; return '' if absent."""
    if not isinstance(data, Mapping):
        return ""
    for field in UPSTREAM_MSG_FIELDS:
        val = data.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, Mapping):
            nested = extract_upstream_message(val)
            if nested:
                return nested
    return ""


def sanitize_key_gen_text(text: Any, *, secret_values: tuple[str, ...] = ()) -> str:
    """Scrub gateway tokens, query-string secrets, and API keys from any error/log string."""
    out = str(text or "")
    out = _QUERY_SECRET_PARAM_RE.sub(r"\1[REDACTED]", out)
    for sec in secret_values:
        s = str(sec or "").strip()
        if s and len(s) >= 6:
            out = out.replace(s, "[REDACTED]")
    out = re.sub(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{12,}", "[REDACTED]", out)
    out = re.sub(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}", "Bearer [REDACTED]", out)
    return out


def sanitize_gateway_url(url: str) -> str:
    """Return scheme://host[:port][/path] with credentials, query string, and fragment stripped."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme and parsed.hostname:
            host = parsed.hostname
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = f"{host}:{parsed.port}" if parsed.port else host
            return f"{parsed.scheme}://{netloc}{parsed.path or ''}".rstrip("/")
    except Exception:
        pass
    return sanitize_key_gen_text(raw.split("?", 1)[0].split("#", 1)[0])


def normalize_key_gen_base_url(base_url: str) -> str:
    """Normalize a model gateway URL for cache-key deduplication & /api/invite joining."""
    cleaned = str(base_url or "").strip().rstrip("/")
    if cleaned.lower().endswith("/v1"):
        cleaned = cleaned[:-3].rstrip("/")
    return cleaned


def load_key_gen_config(settings_dir: Optional[str] = None) -> dict[str, Any]:
    """Load ``SETTINGS_DIR/key_gen.yaml``; return ``{}`` when absent or unreadable.

    Uses PyYAML directly so offline / minimal test environments without OmegaConf work
    identically; falls back to OmegaConf resolution only when ``${...}`` interpolations exist.
    """
    base_dir = settings_dir if settings_dir is not None else settings.SETTINGS_DIR
    cfg_path = os.path.join(base_dir, "key_gen.yaml")
    if not os.path.exists(cfg_path):
        return {}
    try:
        with open(cfg_path, "r", encoding="utf-8") as fp:
            raw_text = fp.read()
        if "${" in raw_text:
            try:
                from omegaconf import OmegaConf  # type: ignore

                loaded = OmegaConf.to_container(OmegaConf.load(cfg_path), resolve=True)
                return loaded if isinstance(loaded, dict) else {}
            except Exception:
                pass
        loaded = yaml.safe_load(raw_text)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def resolve_key_gen_rule(base_url: str, cfg: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve effective key-gen endpoint rule for ``base_url`` from loaded ``key_gen.yaml``.

    Rule precedence (100% aligned with single-instance ``instances.py``):
    - ``base_url`` matches an entry in ``endpoints`` -> use that entry's method/endpoint/params
      and ``response_key_field`` with the incoming ``base_url`` (``matched=True``);
    - ``base_url`` provided without matching any entry -> use incoming ``base_url`` + ``default``
      settings (``matched=False``);
    - ``base_url`` omitted -> use ``default.base_url`` (empty if wildcard ``"*"``).
    """
    default = cfg.get("default") if isinstance(cfg.get("default"), Mapping) else {}
    endpoints = cfg.get("endpoints") if isinstance(cfg.get("endpoints"), list) else []
    incoming = (base_url or "").strip()

    def _method(rule: Mapping[str, Any]) -> str:
        return str(rule.get("method") or default.get("method") or "GET").upper()

    if incoming:
        for rule in endpoints:
            if not isinstance(rule, Mapping):
                continue
            match = str(rule.get("match", "")).strip()
            if match and match in incoming:
                return {
                    "base_url": incoming,
                    "method": _method(rule),
                    "endpoint": rule.get("endpoint") or default.get("endpoint") or "/api/invite",
                    "params": dict(rule.get("params") or {}) if isinstance(rule.get("params"), Mapping) else {},
                    "response_key_field": (
                        rule.get("response_key_field")
                        or default.get("response_key_field")
                        or "api_key"
                    ),
                    "matched": True,
                }
        return {
            "base_url": incoming,
            "method": str(default.get("method") or "GET").upper(),
            "endpoint": default.get("endpoint") or "/api/invite",
            "params": dict(default.get("params") or {}) if isinstance(default.get("params"), Mapping) else {},
            "response_key_field": default.get("response_key_field") or "api_key",
            "matched": False,
        }

    default_base = str(default.get("base_url", "")).strip()
    if default_base == "*":
        default_base = ""
    return {
        "base_url": default_base,
        "method": str(default.get("method") or "GET").upper(),
        "endpoint": default.get("endpoint") or "/api/invite",
        "params": dict(default.get("params") or {}) if isinstance(default.get("params"), Mapping) else {},
        "response_key_field": default.get("response_key_field") or "api_key",
        "matched": bool(default_base),
    }


def truncate_key_name(name: str) -> str:
    """Truncate key name to ``KEY_NAME_MAX_BYTES`` on UTF-8 character boundaries."""
    s = str(name or "").strip()
    if len(s.encode("utf-8")) <= KEY_NAME_MAX_BYTES:
        return s
    out: list[str] = []
    used = 0
    for ch in s:
        n = len(ch.encode("utf-8"))
        if used + n > KEY_NAME_MAX_BYTES:
            break
        out.append(ch)
        used += n
    return "".join(out)


def _extract_rule_secret_values(rule: Mapping[str, Any]) -> tuple[str, ...]:
    params = rule.get("params")
    if not isinstance(params, Mapping):
        return ()
    secrets: list[str] = []
    for v in params.values():
        s = str(v or "").strip()
        if s and len(s) >= 6:
            secrets.append(s)
    return tuple(secrets)


async def request_api_key(
    base_url: str,
    invite_code: str,
    name: str,
    *,
    settings_dir: Optional[str] = None,
    cfg: Optional[Mapping[str, Any]] = None,
    http_client_factory: Optional[Callable[..., Any]] = None,
    require_config: bool = False,
    max_retries_429: int = 0,
    retry_base_delay: float = 0.6,
) -> str:
    """Request a real runtime API key from the configured gateway via ``settings/key_gen.yaml``."""
    eff_cfg = dict(cfg) if cfg is not None else load_key_gen_config(settings_dir=settings_dir)
    if require_config and not eff_cfg:
        raise ValueError(
            "未找到有效的 settings/key_gen.yaml 配置，无法按 invite_code 动态申领模型 API Key"
        )

    rule = resolve_key_gen_rule(base_url, eff_cfg)
    truncated_name = truncate_key_name(name)

    effective_base = normalize_key_gen_base_url(rule["base_url"])
    if not effective_base:
        raise ValueError("未配置 key 申请的 base_url（key_gen.yaml.default.base_url 或传入 model_base_url）")

    api_url = effective_base + "/" + str(rule["endpoint"]).lstrip("/")
    method = str(rule["method"] or "GET").upper()

    payload: dict[str, Any] = {"invite_code": invite_code, "name": truncated_name}
    extra = rule.get("params")
    if isinstance(extra, Mapping):
        for k, v in extra.items():
            if v is not None and str(v) != "":
                payload[str(k)] = v

    key_field = str(rule.get("response_key_field") or "api_key") or "api_key"
    timeout = eff_cfg.get("timeout", 15)
    client_cls = http_client_factory or httpx.AsyncClient
    secret_vals = _extract_rule_secret_values(rule)

    attempts = max(1, int(max_retries_429) + 1)
    async with client_cls(timeout=timeout) as client:
        for attempt_idx in range(attempts):
            if method == "POST":
                resp = await client.post(
                    api_url,
                    json=payload,
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
            else:
                resp = await client.get(api_url, params=payload)

            if resp.status_code in (429, 502, 503, 504) and attempt_idx + 1 < attempts:
                await asyncio.sleep(max(0.05, float(retry_base_delay)) * (2 ** attempt_idx))
                continue

            if resp.is_error:
                safe_url = sanitize_gateway_url(api_url)
                detail_msg = ""
                try:
                    detail_msg = extract_upstream_message(resp.json())
                except Exception:
                    detail_msg = ""
                if not detail_msg:
                    detail_msg = (resp.text or "").strip()[:200]
                detail_clean = sanitize_key_gen_text(detail_msg, secret_values=secret_vals)
                if detail_clean:
                    raise UpstreamKeyError(
                        f"上游返回 HTTP {resp.status_code} ({safe_url}): {detail_clean}"
                    )
                if resp.status_code == 429:
                    raise UpstreamKeyError(
                        f"上游返回 HTTP 429（申请过于频繁，被限流，请稍后再试，{safe_url}）"
                    )
                raise UpstreamKeyError(f"上游返回 HTTP {resp.status_code} ({safe_url})")
            data = resp.json()
            api_key = data.get(key_field, "") if isinstance(data, Mapping) else ""
            if not api_key or not str(api_key).strip():
                reason = extract_upstream_message(data) or "上游服务未返回 api_key"
                raise UpstreamKeyError(sanitize_key_gen_text(reason, secret_values=secret_vals))
            return str(api_key).strip()

    raise UpstreamKeyError("上游服务持续返回限流或网关错误，重试后仍未返回 api_key")
