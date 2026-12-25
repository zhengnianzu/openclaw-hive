"""Real HIVE / Omni-Env cluster sandbox adapter & dsh/scheme=27 runtime integration (TEAM-278).

Replaces the legacy ``hive_sandbox`` fallback to host-local subprocesses with real
Omni-Env cluster sandbox provisioning, execution, artifact collection, OBS upload, and
unconditional sandbox release in ``finally:``.

Key capabilities:
1. **dsh / scheme=27 Blueprint** (sanitized from ``reference-hive:8087`` ``dsh_默认`` v19.1):
   reuses ``sandbox_namespace=omni-env-default-worker``, ``cluster_id=internal-green-prod-worker-2``,
   resource quotas, non-secret env vars, ``dsh_settings.yaml`` & ``user_proxy_model.json``
   templates, while overriding model slots (e.g. ``deepseek-v4.1-flash-1214``), image,
   and dual Git sources per stage.
2. **Dual Transport Omni-Env Client**:
   - ``HttpOmniEnvClient`` (pure ``httpx``, zero private wheel dependency): speaks directly
     to Omni-Env controlplane (``/api/v1/sandboxes``, ``/route``, ``/close``) and dataplane
     (``/healthz``, ``/exec``, ``/upload``), with built-in HTTP (``dp_proxy.py``) and
     pure-stdlib SOCKS5 bridge support (immune to ``env_sdk``'s loopback ``no_proxy`` bug).
   - ``SdkOmniEnvClient``: auto-selected when ``omni_env_sdk`` + ``execution_client`` are
     installed and ``CHAIN_HIVE_TRANSPORT != "http"``.
3. **Zero Plaintext Secret Leakage**:
   Runtime credentials (controlplane API key, model slot API keys via ``secret_ref``,
   OBS AK/SK) are injected strictly in memory / ephemeral ``0600`` files and wiped in
   ``finally:``; never persisted to DB, receipts, logs, or OBS.
"""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path, PurePosixPath
import random
import re
import shlex
import shutil
import socket
import tarfile
import tempfile
import threading
import time
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol
import urllib.parse
import uuid
import weakref

import httpx
import yaml

from ..core.config import settings
from ..core.database import get_connection
from .chain_contracts import format_attempt_dir, sanitize_secret_text
from .chain_harness_adapter import (
    JIUWENSWARM_HARNESSES,
    SANDBOX_HARNESS_ALIASES as _SANDBOX_HARNESS_ALIASES,
    canonical_harness_type as _canonical_sandbox_harness,
    extract_agent_config_main_key as _extract_agent_config_main_key,
    get_harness_runtime_spec as _get_harness_runtime_spec,
    load_agent_config_from_dirs as _load_agent_config_from_dirs,
    render_harness_agent_configs as _render_harness_agent_configs,
)
from .chain_obs_loader import infer_sibling_obs_dir_for_user_dir
from .chain_obs_uploader import (
    ObsUploadReport,
    redact_obs_text,
    resolve_obs_runtime_credentials,
    resolve_obs_upload_mode,
    upload_stage_artifacts_to_obs,
)
from .model_key_gen import (
    UpstreamKeyError,
    extract_upstream_message,
    load_key_gen_config,
    normalize_key_gen_base_url,
    request_api_key,
    resolve_key_gen_rule,
    sanitize_gateway_url,
    sanitize_key_gen_text,
    truncate_key_name,
)

# ---------------------------------------------------------------------------
# Timeout & TTL defaults aligned 1:1 with production :8087 (TEAM-294)
# (:8087 instances.py: DEFAULT_MAX_TTL_SECOND=36000, MAIN_TIMEOUT_MARGIN=600,
#  QUERY_TIMEOUT_MARGIN=1200; hive.py: main_python_timeout=36000)
# ---------------------------------------------------------------------------
DEFAULT_MAX_TTL_SECONDS = 36000          # 10h (:8087 DEFAULT_MAX_TTL_SECOND)
MAX_MAX_TTL_SECONDS = 36000              # 10h (:8087 MAX_MAX_TTL_SECOND)
MAIN_TIMEOUT_MARGIN_SECONDS = 600        # 10m buffer before sandbox TTL expiry
QUERY_TIMEOUT_MARGIN_SECONDS = 1200      # 20m buffer before sandbox TTL expiry
DEFAULT_STAGE_TIMEOUT_SECONDS = DEFAULT_MAX_TTL_SECONDS - MAIN_TIMEOUT_MARGIN_SECONDS  # 35400s (~9.83h, >4h)
DEFAULT_DETACHED_POLL_INTERVAL_SECONDS = 10.0
DEFAULT_CC_API_TIMEOUT_MS = 18000000     # 5h (:8087 claude-code cc_settings.json)
DEFAULT_OPENCLAW_GATEWAY_PORT = 18789
DEFAULT_OPENCLAW_BASH = "/usr/local/node24/bin/openclaw"
DEFAULT_OPENCLAW_GATEWAY_TIMEOUT_SECONDS = 300
DEFAULT_OPENCLAW_START_TIMEOUT_SECONDS = 10

# Sanitized OpenClaw base blueprint (derived from platform/settings/openclaw.json.example; ZERO real keys)
OPENCLAW_DEFAULT_BLUEPRINT: dict[str, Any] = {
    "models": {
        "mode": "merge",
        "providers": {
            "local": {
                "baseUrl": "http://llm-gateway.example.internal:8082/v1",
                "apiKey": "",
                "api": "openai-completions",
                "timeoutSeconds": 300000,
                "models": [
                    {
                        "id": "deepseek-v4.1-flash-1214",
                        "name": "deepseek-v4.1-flash-1214",
                        "api": "openai-completions",
                        "reasoning": True,
                        "input": ["text"],
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                        "contextWindow": 200000,
                        "maxTokens": 327680,
                        "compat": {"maxTokensField": "max_tokens"},
                    }
                ],
            }
        },
    },
    "agents": {
        "defaults": {
            "model": {"primary": "local/deepseek-v4.1-flash-1214"},
            "models": {"local/deepseek-v4.1-flash-1214": {}},
            "workspace": "/home/ma-user/.openclaw/workspace",
            "compaction": {"mode": "safeguard"},
            "maxConcurrent": 4,
            "subagents": {"maxConcurrent": 8},
        },
        "list": [
            {
                "id": "main",
                "name": "main",
                "workspace": "/home/ma-user/.openclaw/workspace",
                "agentDir": "/home/ma-user/.openclaw/agents/main",
                "model": {"primary": "local/deepseek-v4.1-flash-1214"},
                "models": {"local/deepseek-v4.1-flash-1214": {}},
            }
        ],
    },
    "messages": {"ackReactionScope": "group-mentions"},
    "commands": {"native": "auto", "nativeSkills": "auto"},
    "gateway": {
        "port": DEFAULT_OPENCLAW_GATEWAY_PORT,
        "mode": "local",
        "bind": "loopback",
        "controlUi": {"allowedOrigins": ["null"]},
        "auth": {"mode": "token", "token": "hive-chain-local-gateway-token"},
        "tailscale": {"mode": "off", "resetOnExit": False},
    },
    "skills": {"install": {"nodeManager": "npm"}},
    "plugins": {
        "entries": {
            "microsoft": {"enabled": False},
            "web-readability": {"enabled": False},
        }
    },
    "tools": {
        "deny": ["web_search"],
        "web": {
            "search": {"enabled": True, "timeoutSeconds": 600},
            "fetch": {"enabled": True},
        },
    },
    "browser": {
        "enabled": True,
        "defaultProfile": "chrome",
        "headless": True,
        "noSandbox": True,
        "attachOnly": False,
        "ssrfPolicy": {"dangerouslyAllowPrivateNetwork": True},
        "remoteCdpTimeoutMs": 5000,
        "remoteCdpHandshakeTimeoutMs": 5000,
        "color": "#FF4500",
        "profiles": {
            "openclaw": {"cdpPort": 18800, "color": "#FF4500"},
            "chrome": {"cdpPort": 9222, "color": "#FF4500"},
        },
    },
}

# ---------------------------------------------------------------------------
# Sanitized dsh / scheme=27 (dsh_默认, version 19.1, id=265) blueprint
# ZERO credentials stored here; all secret values resolve exclusively at runtime.
# ---------------------------------------------------------------------------
DSH_SCHEME_27_BLUEPRINT: dict[str, Any] = {
    "preset_id": "dsh_scheme_27",
    "source_scheme_id": 27,
    "source_scheme_name": "dsh_默认",
    "source_version": "19.1",
    "harness_type": "dsh",
    "sandbox_type": "linux",
    "sandbox_key": "x86_cpu",
    "sandbox_namespace": "omni-env-default-worker",
    "cluster_id": "internal-green-prod-worker-2",
    "architecture": "x86",
    "accelerator": None,
    "lease_ttl_seconds": 900,
    "max_ttl_seconds": DEFAULT_MAX_TTL_SECONDS,
    "wait_timeout_seconds": 1200,
    "default_image": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
    "scheme_27_image": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.9.24v1",
    "default_controlplane_base_url": "http://controlplane.example.internal:30081",
    "public_controlplane_base_url": "http://controlplane-public.example.internal:30081",
    "resources": {
        "cpu_request": "2",
        "cpu_limit": "3",
        "memory_request": "4Gi",
        "memory_limit": "6Gi",
    },
    # Non-secret environment variables replicated from scheme=27 v19.1
    "env": [
        {"name": "PIP_INDEX_URL", "value": "https://mirrors.huaweicloud.com/repository/pypi/simple"},
        {"name": "PIP_TRUSTED_HOST", "value": "mirrors.huaweicloud.com"},
        {"name": "NODE_TLS_REJECT_UNAUTHORIZED", "value": "0"},
        {"name": "SERPER_API_URL", "value": "https://yibuapi.com/serper/"},
        {"name": "OPENCLAW_SDK_RETRY_MAX_WAIT_SECONDS", "value": "off"},
        {"name": "SEARCH_BACKEND_URL", "value": "https://yibuapi.com"},
        {"name": "DSH_MAX_TOKENS", "value": "131072"},
        {"name": "MCP_PLAYWRIGHT", "value": "off"},
        {"name": "IMAGE_READING", "value": "off"},
        {"name": "IMAGE_READING_PATH", "value": "/home/ma-user/claude_code_image_reading_tool/mcp-image-reading/server.js"},
        {"name": "VL_API_URL", "value": "http://llm-gateway.example.internal:8082/v1"},
        {"name": "VL_MODEL_ID", "value": "glm-5.3-flash"},
    ],
    # Env names whose values are optionally populated from host runtime env at execution time
    "runtime_secret_env_names": ("SERPER_API_KEY", "SEARCH_API_KEY", "VL_API_KEY"),
    "s3": {
        "s3_uploader_script": "/home/ma-user/obsutil/obsutil",
        "s3_download_script": "/home/ma-user/obsutil/obsutil",
        "bucket_name": "obs://s3-asset-b-hd-cce-aifm-nlp-exp",
    },
    "dsh_settings": {
        "ui-onboarding": {"welcomeNoticeVersion": "2026-08-13.1"},
        "agent-presets": {"default": "standard"},
        "agent-default-model": {"provider": "custom", "model": "deepseek-v4.1-flash-1214"},
        "llm-pi-ai": {
            "providers": {
                "custom": {
                    "displayName": "custom",
                    "apiKeyEnv": "CUSTOM_API_KEY",
                    "api": "openai-completions",
                    "baseURL": "http://llm-gateway.example.internal:8082/v1",
                    "reasoning": "high",
                    "models": [
                        {
                            "id": "deepseek-v4.1-flash-1214",
                            "contextWindow": 200000,
                            "maxTokens": 120000,
                            "input": ["text", "image"],
                            "reasoningEfforts": {"low": "low", "medium": "medium", "high": "high"},
                        }
                    ],
                }
            }
        },
        "credentials": {},
    },
    "user_proxy_model": {
        "user_simulator": {
            "model": "gemini-3-flash-preview",
            "base_url": "http://llm-proxy.example.internal:8084",
            "api_key": "",
        }
    },
    "task": {
        "suffix_api_keys": True,
        "main_python_file": "harness_automation.py",
        "main_python_timeout": DEFAULT_STAGE_TIMEOUT_SECONDS,
    },
}

# Canonical harness aliases & resolver imported from chain_harness_adapter (TEAM-340)

_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SAFE_SANDBOX_ID_RE = re.compile(r"[^a-z0-9-]+")
_TERMINAL_SANDBOX_STATUSES = frozenset({
    "closed", "closing", "close_pending", "deleted", "expired", "terminated", "failed", "error",
})
_DEFAULT_DATAPLANE_PROBE_TIMEOUT = 30.0
_DEFAULT_CONTROLPLANE_WAIT_TIMEOUT = 300.0
_REMOTE_CHUNK_BYTES = 192 * 1024
_REMOTE_PROBE_MARKER = "__CHAIN_FILE_CHUNK__"
_SUFFIX_API_KEY_MODELS = frozenset({
    "glm-53_agent_160k",
    "glm-53_agent_256k",
    "glm-53_agent_512k",
})
_PLACEHOLDER_API_KEYS = frozenset({
    "dummy",
    "placeholder",
    "changeme",
    "sk-key",
    "sk-xxx",
    "sk-xxxxx",
    "sk-test",
    "sk-placeholder",
    "sk-dummy",
    "your-api-key",
    "your_api_key",
    "your-token",
    "xxxx",
    "xxx",
    "replace_me",
    "todo",
    "test",
    "none",
    "null",
})
_PLACEHOLDER_IMAGE_VALUES = frozenset({"xxx", "xxxx", "placeholder", "todo", "none", "null"})
_SECRET_ENV_NAME_TOKENS = ("_KEY", "_TOKEN", "_SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH_TOKEN")


def _is_secret_env_name(name: str) -> bool:
    upper = str(name or "").strip().upper()
    return any(tok in upper for tok in _SECRET_ENV_NAME_TOKENS)


def _is_valid_image_ref(image: Any) -> bool:
    cleaned = str(image or "").strip()
    if not cleaned:
        return False
    return cleaned.lower() not in _PLACEHOLDER_IMAGE_VALUES
_DEFAULT_BATCH_KEY_CACHE_MAX_ENTRIES = 2048
_DEFAULT_BATCH_KEY_CACHE_TTL_SECONDS = 6 * 3600.0


ModelKeyRequester = Callable[[str, str, str], Awaitable[str]]
_MODEL_KEY_REQUESTER: Optional[ModelKeyRequester] = None


def set_model_key_requester(fn: Optional[ModelKeyRequester]) -> None:
    """Inject a custom async model key requester for tests (pass None to restore default)."""
    global _MODEL_KEY_REQUESTER
    _MODEL_KEY_REQUESTER = fn


def get_model_key_requester() -> Optional[ModelKeyRequester]:
    return _MODEL_KEY_REQUESTER


def _is_valid_non_placeholder_key(value: Any) -> bool:
    """Return True when ``value`` looks like a real runtime key rather than a short placeholder."""
    cleaned = str(value or "").strip()
    if not cleaned:
        return False
    if cleaned.lower() in _PLACEHOLDER_API_KEYS:
        return False
    # harness-12 placeholder keys are 5..8 chars; real runtime keys are > 10 chars
    return len(cleaned) > 10


def _slot_base_url(slot: Mapping[str, Any] | None) -> str:
    if not isinstance(slot, Mapping):
        return ""
    return str(slot.get("base_url") or slot.get("url") or "").strip()


def _slot_invite_code(
    slot: Mapping[str, Any] | None,
    stage_params: Mapping[str, Any] | None,
    role: str,
) -> str:
    if isinstance(slot, Mapping):
        direct = str(slot.get("invite_code") or "").strip()
        if direct:
            return direct
    if isinstance(stage_params, Mapping):
        inv_map = stage_params.get("model_invite_codes")
        if isinstance(inv_map, Mapping):
            aliases = ("user", "simulator") if role == "simulator" else (role,)
            for key in aliases:
                val = str(inv_map.get(key) or "").strip()
                if val:
                    return val
    return ""


def _should_suffix_slot_key(
    model_id: str,
    *,
    key_source: str,
    suffix_api_keys: bool,
    suffix_explicit: bool,
) -> bool:
    """Determine whether to append ``_<sandbox_suffix>`` to a model slot's API key.

    Respects explicit ``stage_params.suffix_api_keys`` or ``harness config.yaml task.suffix_api_keys``.
    When not explicitly configured, dynamically minted ``key_gen`` keys (e.g. ``new-api`` ``sk-...``)
    do NOT receive a sandbox suffix unless the model is in ``_SUFFIX_API_KEY_MODELS`` (GLM-53_agent_*),
    preventing ``401 invalid_token`` rejections from standard ``new-api`` gateways.
    """
    if suffix_explicit:
        return bool(suffix_api_keys)
    if key_source == "key_gen":
        return str(model_id or "").strip().lower() in _SUFFIX_API_KEY_MODELS
    return bool(suffix_api_keys)


class _BatchModelKeyCache:
    """Thread-safe, bounded LRU+TTL in-memory cache for per-batch dynamic ``key_gen`` API keys.

    Keys are NEVER persisted to SQLite, ``stage_context.json``, receipts, logs, or OBS.
    Cache key: ``(batch_id, normalized_base_url, invite_code, role)``.
    """

    def __init__(
        self,
        *,
        max_entries: int = _DEFAULT_BATCH_KEY_CACHE_MAX_ENTRIES,
        ttl_seconds: float = _DEFAULT_BATCH_KEY_CACHE_TTL_SECONDS,
    ) -> None:
        self._max_entries = max(16, int(max_entries))
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._entries: "OrderedDict[tuple[str, str, str, str], tuple[str, float]]" = OrderedDict()
        self._loop_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, str, str, str], asyncio.Lock]]" = (
            weakref.WeakKeyDictionary()
        )

    def _evict_expired_locked(self, now: float) -> None:
        expired = [k for k, (_v, exp) in self._entries.items() if exp <= now]
        for k in expired:
            self._entries.pop(k, None)

    def get(self, key: tuple[str, str, str, str]) -> Optional[str]:
        now = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now)
            item = self._entries.get(key)
            if item is None:
                return None
            val, exp = item
            if exp <= now:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return val

    def put(self, key: tuple[str, str, str, str], api_key: str) -> None:
        now = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now)
            self._entries[key] = (api_key, now + self._ttl_seconds)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def get_async_lock(self, key: tuple[str, str, str, str]) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._lock:
            per_loop = self._loop_locks.get(loop)
            if per_loop is None:
                per_loop = {}
                self._loop_locks[loop] = per_loop
            lock = per_loop.get(key)
            if lock is None:
                lock = asyncio.Lock()
                per_loop[key] = lock
            return lock

    def clear(self, batch_id: Optional[str] = None) -> int:
        with self._lock:
            if batch_id is None:
                cnt = len(self._entries)
                self._entries.clear()
                return cnt
            target = str(batch_id)
            keys = [k for k in self._entries if k[0] == target]
            for k in keys:
                self._entries.pop(k, None)
            for per_loop in list(self._loop_locks.values()):
                for k in [lk for lk in per_loop if lk[0] == target]:
                    per_loop.pop(k, None)
            return len(keys)

    def size(self) -> int:
        now = time.monotonic()
        with self._lock:
            self._evict_expired_locked(now)
            return len(self._entries)


_BATCH_MODEL_KEY_CACHE = _BatchModelKeyCache()


# ---------------------------------------------------------------------------
# Batch+stage single-flight code-bundle tarball cache (128+ concurrency)
# Avoids 128x redundant git ls-remote, tar extraction, and sync gzip stalls.
# ---------------------------------------------------------------------------
class _StageCodeBundleCache:
    """Thread-safe single-flight cache for immutable per-(batch, stage) code tarballs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._loop_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[Any, ...], asyncio.Lock]]" = (
            weakref.WeakKeyDictionary()
        )

    def get(self, key: tuple[Any, ...]) -> Optional[dict[str, Any]]:
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return None
            batch_tar: Path = entry["batch_tar"]
            verifier_tar: Optional[Path] = entry.get("verifier_tar")
            if not batch_tar.is_file() or (verifier_tar is not None and not verifier_tar.is_file()):
                self._entries.pop(key, None)
                return None
            return {
                "batch_tar": batch_tar,
                "verifier_tar": verifier_tar,
                "provenance": copy.deepcopy(entry.get("provenance") or {}),
                "overlay_keys": list(entry.get("overlay_keys") or []),
            }

    def put(self, key: tuple[Any, ...], entry: dict[str, Any]) -> None:
        with self._lock:
            old = self._entries.get(key)
            self._entries[key] = entry
        if old and old.get("cache_dir") and old.get("cache_dir") != entry.get("cache_dir"):
            shutil.rmtree(old["cache_dir"], ignore_errors=True)

    def get_async_lock(self, key: tuple[Any, ...]) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._lock:
            per_loop = self._loop_locks.get(loop)
            if per_loop is None:
                per_loop = {}
                self._loop_locks[loop] = per_loop
            lock = per_loop.get(key)
            if lock is None:
                lock = asyncio.Lock()
                per_loop[key] = lock
            return lock

    def clear(self, batch_id: Optional[str] = None) -> int:
        dirs_to_remove: list[Path] = []
        with self._lock:
            if batch_id is None:
                cnt = len(self._entries)
                for entry in self._entries.values():
                    if entry.get("cache_dir"):
                        dirs_to_remove.append(Path(entry["cache_dir"]))
                self._entries.clear()
                for per_loop in list(self._loop_locks.values()):
                    per_loop.clear()
            else:
                target = str(batch_id)
                keys = [k for k in self._entries if k[0] == target]
                cnt = len(keys)
                for k in keys:
                    entry = self._entries.pop(k, None)
                    if entry and entry.get("cache_dir"):
                        dirs_to_remove.append(Path(entry["cache_dir"]))
                for per_loop in list(self._loop_locks.values()):
                    for k in [lk for lk in per_loop if lk[0] == target]:
                        per_loop.pop(k, None)
        for d in dirs_to_remove:
            shutil.rmtree(d, ignore_errors=True)
        return cnt

    def size(self) -> int:
        with self._lock:
            return len(self._entries)


_STAGE_CODE_BUNDLE_CACHE = _StageCodeBundleCache()


def clear_batch_code_bundle_cache(batch_id: Optional[str] = None) -> int:
    """Evict cached per-stage code tarballs for a finished/cancelled batch (or all batches)."""
    return _STAGE_CODE_BUNDLE_CACHE.clear(batch_id)


def clear_batch_model_key_cache(batch_id: Optional[str] = None) -> int:
    """Evict in-memory dynamic model API keys & cached code tarballs for a finished/cancelled batch."""
    clear_batch_code_bundle_cache(batch_id)
    return _BATCH_MODEL_KEY_CACHE.clear(batch_id)


# ---------------------------------------------------------------------------
# Per-event-loop burst semaphores (smooth 128+ sandbox ramp without capping
# steady-state concurrency)
# ---------------------------------------------------------------------------
DEFAULT_SANDBOX_CREATE_CONCURRENCY = 32
DEFAULT_SANDBOX_UPLOAD_CONCURRENCY = 16
_BURST_SEM_LOCK = threading.Lock()
_LOOP_BURST_SEMAPHORES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, int], asyncio.Semaphore]]" = (
    weakref.WeakKeyDictionary()
)


def _get_burst_semaphore(env_name: str, default_limit: int) -> Optional[asyncio.Semaphore]:
    raw = str(os.environ.get(env_name) or "").strip()
    if raw:
        try:
            limit = int(raw)
        except ValueError:
            limit = default_limit
    else:
        limit = default_limit
    if limit <= 0:
        return None
    loop = asyncio.get_running_loop()
    key = (env_name, limit)
    with _BURST_SEM_LOCK:
        per_loop = _LOOP_BURST_SEMAPHORES.get(loop)
        if per_loop is None:
            per_loop = {}
            _LOOP_BURST_SEMAPHORES[loop] = per_loop
        sem = per_loop.get(key)
        if sem is None:
            sem = asyncio.Semaphore(limit)
            per_loop[key] = sem
        return sem


def _format_key_gen_error(
    exc: Exception,
    *,
    base_url: str,
    invite_code: str,
    role: str,
    secret_values: tuple[str, ...] = (),
) -> HiveSandboxError:
    safe_url = sanitize_gateway_url(base_url) or "<default>"
    detail = ""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            detail = extract_upstream_message(exc.response.json())
        except Exception:
            detail = ""
        if not detail:
            detail = (exc.response.text or "").strip()[:240]
        if not detail:
            detail = f"HTTP {exc.response.status_code}"
    else:
        detail = str(exc)
    clean_detail = redact_obs_text(sanitize_key_gen_text(detail, secret_values=secret_values))[:360]
    msg = (
        f"模型槽 [{role}] 通过 key_gen.yaml 动态申领真实 API Key 失败（Fail-Closed，不回退占位串）："
        f"gateway={safe_url} invite_code={invite_code!r} -> {clean_detail}。"
        "排查指引(TEAM-287)：请核对阶段 model_slots 的 base_url / invite_code 及 HIVE 宿主 settings/key_gen.yaml 规则与网关连通性。"
    )
    return HiveSandboxError(msg, error_code="MODEL_KEY_GEN_FAILED")


async def resolve_or_request_batch_api_key(
    *,
    batch_id: str,
    base_url: str,
    invite_code: str,
    role: str,
) -> str:
    """Mint or reuse an in-memory real API key for ``(batch_id, normalized_base_url, invite_code, role)``.

    Fail-closed on any ``key_gen.yaml`` miss, upstream rejection, or network error.
    """
    norm_base = normalize_key_gen_base_url(base_url)
    clean_invite = str(invite_code or "").strip()
    clean_role = str(role or "main").strip().lower() or "main"
    cache_key = (str(batch_id or ""), norm_base, clean_invite, clean_role)

    cached = _BATCH_MODEL_KEY_CACHE.get(cache_key)
    if cached:
        return cached

    async_lock = _BATCH_MODEL_KEY_CACHE.get_async_lock(cache_key)
    async with async_lock:
        cached_again = _BATCH_MODEL_KEY_CACHE.get(cache_key)
        if cached_again:
            return cached_again

        short_bid = re.sub(r"[^A-Za-z0-9_-]+", "", str(batch_id or "chain"))[-14:] or "chain"
        key_name = truncate_key_name(f"ch_{short_bid}_{clean_role}")
        rule_secrets: tuple[str, ...] = ()
        try:
            requester = _MODEL_KEY_REQUESTER
            if requester is not None:
                minted = await requester(base_url, clean_invite, key_name)
            else:
                cfg = load_key_gen_config()
                if not cfg:
                    raise ValueError(
                        "未找到有效的 settings/key_gen.yaml 配置文件，无法按 invite_code 动态申领 API Key"
                    )
                rule = resolve_key_gen_rule(base_url, cfg)
                params_map = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
                rule_secrets = tuple(
                    str(v).strip() for v in params_map.values() if v is not None and len(str(v).strip()) >= 6
                )
                if base_url.strip() and cfg.get("endpoints") and not rule.get("matched"):
                    # Fail-Closed if endpoints are explicitly listed and none match this gateway
                    # and default does not carry a wildcard or matching base_url.
                    default_base = normalize_key_gen_base_url(str((cfg.get("default") or {}).get("base_url") or ""))
                    if default_base and default_base != "*" and default_base != norm_base:
                        raise ValueError(
                            f"网关 {sanitize_gateway_url(base_url)} 未命中 settings/key_gen.yaml 中的 endpoints 规则"
                        )
                minted = await request_api_key(
                    base_url,
                    clean_invite,
                    key_name,
                    cfg=cfg,
                    require_config=True,
                    max_retries_429=2,
                    retry_base_delay=0.5,
                )
        except HiveSandboxError:
            raise
        except Exception as exc:
            raise _format_key_gen_error(
                exc,
                base_url=base_url,
                invite_code=clean_invite,
                role=clean_role,
                secret_values=rule_secrets,
            ) from exc

        minted_str = str(minted or "").strip()
        if not minted_str:
            raise _format_key_gen_error(
                UpstreamKeyError("上游服务返回空 api_key"),
                base_url=base_url,
                invite_code=clean_invite,
                role=clean_role,
                secret_values=rule_secrets,
            )

        _BATCH_MODEL_KEY_CACHE.put(cache_key, minted_str)
        return minted_str


class HiveSandboxError(RuntimeError):
    """Structured error raised during HIVE cluster sandbox orchestration."""

    def __init__(self, message: str, *, error_code: str = "HIVE_SANDBOX_ERROR") -> None:
        super().__init__(redact_obs_text(message))
        self.error_code = error_code


@dataclass
class ResolvedSandboxBundle:
    sandbox_type: str
    sandbox_key: str
    sandbox_namespace: str
    cluster_id: str
    architecture: str
    image: str
    resources: dict[str, str]
    lease_ttl_seconds: int
    max_ttl_seconds: int
    wait_timeout_seconds: int
    controlplane_base_url: str
    controlplane_api_key: str
    dataplane_proxy_url: str
    controlplane_proxy_url: str
    no_proxy: str
    env: list[dict[str, str]]
    s3_uploader_script: str
    s3_download_script: str
    s3_bucket_name: str
    dsh_settings: dict[str, Any]
    user_proxy_model: dict[str, Any]
    suffix_api_keys: bool
    scheme_preset: str = "dsh_scheme_27"
    sandbox_config_id: Optional[int] = None
    harness_config_id: Optional[int] = None
    harness_config_version_id: Optional[int] = None
    harness_config_source: str = "builtin_scheme_27"
    harness_config_version: str = ""
    model_key_sources: dict[str, str] = field(default_factory=dict)
    harness_type: str = "dsh"
    cc_settings: dict[str, Any] = field(default_factory=dict)
    openclaw_settings: dict[str, Any] = field(default_factory=dict)
    openclaw_gateway_port: int = DEFAULT_OPENCLAW_GATEWAY_PORT
    openclaw_bash: str = DEFAULT_OPENCLAW_BASH
    openclaw_gateway_timeout: int = DEFAULT_OPENCLAW_GATEWAY_TIMEOUT_SECONDS
    openclaw_start_timeout: int = DEFAULT_OPENCLAW_START_TIMEOUT_SECONDS
    agent_config_files: dict[str, str] = field(default_factory=dict)
    agent_config_dirs: tuple[str, ...] = ()
    agent_config_summary: dict[str, Any] = field(default_factory=dict)
    base_agent_config: Optional[dict[str, Any]] = None

    def sanitized_summary(self) -> dict[str, Any]:
        """Secret-free descriptor safe for receipts, stage_context, and logs."""
        default_model_cfg = dict(self.dsh_settings.get("agent-default-model") or {})
        provider_key = str(default_model_cfg.get("provider") or "custom").strip() or "custom"
        provider_cfgs = ((self.dsh_settings.get("llm-pi-ai") or {}).get("providers") or {})
        active_p = (
            provider_cfgs.get(provider_key)
            if isinstance(provider_cfgs, Mapping) and isinstance(provider_cfgs.get(provider_key), Mapping)
            else (provider_cfgs.get("custom") if isinstance(provider_cfgs, Mapping) else {})
        )
        creds = self.dsh_settings.get("credentials") if isinstance(self.dsh_settings.get("credentials"), Mapping) else {}
        api_key_env = str((active_p or {}).get("apiKeyEnv") or "CUSTOM_API_KEY")
        main_proxy = self.user_proxy_model.get("main") if isinstance(self.user_proxy_model.get("main"), Mapping) else {}
        sim_proxy = (
            self.user_proxy_model.get("user_simulator")
            if isinstance(self.user_proxy_model.get("user_simulator"), Mapping)
            else {}
        )
        eval_proxy = (
            self.user_proxy_model.get("evaluator")
            if isinstance(self.user_proxy_model.get("evaluator"), Mapping)
            else {}
        )
        qc_proxy = (
            self.user_proxy_model.get("qc")
            if isinstance(self.user_proxy_model.get("qc"), Mapping)
            else {}
        )
        cc_env = self.cc_settings.get("env") if isinstance(self.cc_settings.get("env"), Mapping) else {}
        oc_providers = (
            ((self.openclaw_settings.get("models") or {}).get("providers") or {})
            if isinstance(self.openclaw_settings, Mapping)
            else {}
        )
        oc_local = oc_providers.get("local") if isinstance(oc_providers, Mapping) and isinstance(oc_providers.get("local"), Mapping) else {}
        oc_models = oc_local.get("models") if isinstance(oc_local.get("models"), list) else []
        oc_model_id = str(oc_models[0].get("id") or "") if oc_models and isinstance(oc_models[0], Mapping) else ""
        oc_base_url = str(oc_local.get("baseUrl") or "")
        oc_key_ok = bool(str(oc_local.get("apiKey") or "").strip())
        env_map = {
            str(e.get("name")): str(e.get("value") or "")
            for e in self.env
            if isinstance(e, Mapping) and e.get("name")
        }
        search_keys_configured = {
            k: _is_valid_non_placeholder_key(env_map.get(k, ""))
            for k in ("SERPER_API_KEY", "SEARCH_API_KEY", "VL_API_KEY")
        }
        main_key_ok = bool(
            str(creds.get(api_key_env) or "").strip()
            or str(main_proxy.get("api_key") or "").strip()
            or str(cc_env.get("ANTHROPIC_AUTH_TOKEN") or "").strip()
            or oc_key_ok
        )
        sim_key_ok = bool(str(sim_proxy.get("api_key") or "").strip())
        eval_key_ok = bool(str(eval_proxy.get("api_key") or "").strip())
        qc_key_ok = bool(str(qc_proxy.get("api_key") or "").strip())
        key_sources = dict(self.model_key_sources or {})
        agent_sum = dict(self.agent_config_summary or {})
        return {
            "scheme_preset": self.scheme_preset,
            "harness_type": self.harness_type,
            "sandbox_config_id": self.sandbox_config_id,
            "harness_config_id": self.harness_config_id,
            "harness_config_version_id": self.harness_config_version_id,
            "harness_config_source": self.harness_config_source,
            "harness_config_version": self.harness_config_version,
            "sandbox_type": self.sandbox_type,
            "sandbox_key": self.sandbox_key,
            "sandbox_namespace": self.sandbox_namespace,
            "cluster_id": self.cluster_id,
            "image": self.image,
            "resources": dict(self.resources),
            "lease_ttl_seconds": self.lease_ttl_seconds,
            "max_ttl_seconds": self.max_ttl_seconds,
            "wait_timeout_seconds": self.wait_timeout_seconds,
            "controlplane_base_url": self.controlplane_base_url,
            "controlplane_auth_configured": bool(self.controlplane_api_key),
            "dataplane_proxy_configured": bool(self.dataplane_proxy_url),
            "s3_bucket_name": self.s3_bucket_name,
            "model_default": default_model_cfg,
            "model_api": str((active_p or {}).get("api") or ""),
            "model_base_url": sanitize_gateway_url(str((active_p or {}).get("baseURL") or "")),
            "cc_settings_configured": bool(cc_env),
            "cc_base_url": sanitize_gateway_url(str(cc_env.get("ANTHROPIC_BASE_URL") or "")),
            "cc_model": str(cc_env.get("ANTHROPIC_MODEL") or ""),
            "openclaw_settings_configured": bool(oc_local),
            "openclaw_base_url": sanitize_gateway_url(oc_base_url),
            "openclaw_model": oc_model_id,
            "openclaw_gateway_port": int(self.openclaw_gateway_port or DEFAULT_OPENCLAW_GATEWAY_PORT),
            "agent_config_configured": bool(agent_sum.get("configured") or self.agent_config_files),
            "agent_config_filename": str(agent_sum.get("filename") or ""),
            "agent_config_sandbox_path": str(agent_sum.get("sandbox_path") or ""),
            "agent_config_model": str(agent_sum.get("model") or ""),
            "agent_config_base_url": sanitize_gateway_url(str(agent_sum.get("base_url") or "")),
            "agent_config_extra_files_count": int(agent_sum.get("extra_files_count") or 0),
            "search_keys_configured": search_keys_configured,
            "main_override_synced": bool(str(main_proxy.get("model") or "").strip()),
            "main_api_key_configured": main_key_ok,
            "main_api_key_source": key_sources.get("main", "none"),
            "simulator_model": str(sim_proxy.get("model") or ""),
            "simulator_base_url": sanitize_gateway_url(str(sim_proxy.get("base_url") or "")),
            "simulator_api_key_configured": sim_key_ok,
            "simulator_api_key_source": key_sources.get("simulator", "none"),
            "evaluator_model": str(eval_proxy.get("model") or ""),
            "evaluator_base_url": sanitize_gateway_url(str(eval_proxy.get("base_url") or "")),
            "evaluator_api_key_configured": eval_key_ok,
            "evaluator_api_key_source": key_sources.get("evaluator", "none"),
            "qc_model": str(qc_proxy.get("model") or ""),
            "qc_base_url": sanitize_gateway_url(str(qc_proxy.get("base_url") or "")),
            "qc_api_key_configured": qc_key_ok,
            "qc_api_key_source": key_sources.get("qc", "none"),
            "model_key_sources": key_sources,
            "api_key_source": key_sources.get("main", "none"),
            "has_api_key": main_key_ok,
            "suffix_api_keys": self.suffix_api_keys,
            "env_keys": sorted(
                str(e.get("name")) for e in self.env if isinstance(e, Mapping) and e.get("name")
            ),
        }


@dataclass
class SandboxExecOutcome:
    exit_code: int
    stdout: str = ""
    stderr: str = ""


class ClusterSandboxClient(Protocol):
    """Protocol implemented by both HTTP and SDK Omni-Env sandbox clients (and test doubles)."""

    sandbox_id: str
    cluster_ingress_addr: str

    async def create_and_wait_ready(self, bundle: ResolvedSandboxBundle, *, sandbox_id: str) -> str: ...
    async def exec_command(
        self,
        command: list[str],
        *,
        timeout: int = 300,
        cwd: str = "",
        env: Optional[Mapping[str, str]] = None,
    ) -> SandboxExecOutcome: ...
    async def upload_file(self, local_path: str | Path, remote_path: str) -> None: ...
    async def download_file(self, remote_path: str, local_path: str | Path) -> bool: ...
    async def close(self) -> None: ...


HiveSandboxClientFactory = Callable[[ResolvedSandboxBundle], ClusterSandboxClient]
_CLIENT_FACTORY: Optional[HiveSandboxClientFactory] = None


def set_hive_sandbox_client_factory(factory: Optional[HiveSandboxClientFactory]) -> None:
    """Inject a custom Omni-Env sandbox client factory (pass None to restore default)."""
    global _CLIENT_FACTORY
    _CLIENT_FACTORY = factory


def get_hive_sandbox_client_factory() -> Optional[HiveSandboxClientFactory]:
    return _CLIENT_FACTORY


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_no_proxy_for_sdk(raw_no_proxy: str) -> str:
    """Strip loopback entries from ``no_proxy`` (guards against env_sdk _hostname_is_loopback bug)."""
    items = [p.strip() for p in str(raw_no_proxy or "").split(",") if p.strip()]
    safe = [p for p in items if p.lower() not in {"127.0.0.1", "localhost", "::1"}]
    return ",".join(safe)


def resolve_runtime_secret(
    secret_ref: Any = "",
    *,
    fallback_env_names: tuple[str, ...] = (),
) -> str:
    """Resolve a runtime secret from env vars without ever reading plaintext from config/DB.

    Supported ``secret_ref`` forms:
    - ``env:<VAR_NAME>`` -> ``os.environ.get(<VAR_NAME>)``
    - ``<VAR_NAME>`` -> ``os.environ.get(<VAR_NAME>)`` (fallback ``HIVE_SECRET_<VAR>`` / ``CHAIN_SECRET_<VAR>``)
    """
    ref = str(secret_ref or "").strip()
    if ref:
        if ref.lower().startswith("env:"):
            var_name = ref[4:].strip()
            if _ENV_VAR_NAME_RE.fullmatch(var_name):
                val = str(os.environ.get(var_name) or "").strip()
                if val:
                    return val
        elif _ENV_VAR_NAME_RE.fullmatch(ref):
            for cand in (ref, f"HIVE_SECRET_{ref}", f"CHAIN_SECRET_{ref}"):
                val = str(os.environ.get(cand) or "").strip()
                if val:
                    return val

    for env_name in fallback_env_names:
        val = str(os.environ.get(env_name) or "").strip()
        if val:
            return val
    return ""


def _build_sandbox_id(batch_id: str, case_id: str, stage_index: int, attempt: int) -> str:
    raw = f"chain-{batch_id}-{case_id}-s{stage_index}-a{attempt}".lower()
    cleaned = _SAFE_SANDBOX_ID_RE.sub("-", raw).strip("-")
    if len(cleaned) > 42:
        cleaned = cleaned[:42].rstrip("-")
    suffix = uuid.uuid4().hex[:8]
    return f"{cleaned or 'chain'}-{suffix}"


def _load_db_sandbox_yaml(sandbox_config_id: Optional[int], sandbox_type: str) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """Load sandbox_configs DB row and its YAML file if present; return (row_dict, yaml_dict)."""
    try:
        with get_connection() as conn:
            row = None
            if sandbox_config_id is not None:
                row = conn.execute(
                    "SELECT * FROM sandbox_configs WHERE id = ?", (int(sandbox_config_id),)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM sandbox_configs WHERE sandbox_type = ? AND enabled = 1 "
                    "ORDER BY is_default DESC, id DESC LIMIT 1",
                    (sandbox_type or "linux",),
                ).fetchone()
    except Exception:
        return None, None

    if not row:
        return None, None
    row_dict = dict(row)
    sandbox_dir = Path(settings.SETTINGS_DIR) / "sandbox"
    raw_file = str(row_dict.get("file") or "").strip()
    cand_path = (
        sandbox_dir / os.path.basename(raw_file)
        if raw_file
        else sandbox_dir / f"{row_dict.get('sandbox_type') or 'linux'}_{row_dict.get('id')}.yaml"
    )
    if cand_path.is_file():
        try:
            loaded = yaml.safe_load(cand_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                return row_dict, loaded
        except Exception:
            pass
    try:
        from ..routers import sandbox_configs as sandbox_configs_router

        path = sandbox_configs_router._file_for(row_dict)
        if os.path.isfile(path):
            cfg = sandbox_configs_router._load_yaml(path)
            return row_dict, cfg
    except Exception:
        pass
    return row_dict, None


def _safe_load_yaml_tolerant(text: str) -> Any:
    """Parse YAML, retrying with leading/inline tabs expanded if hand-edited harness YAML has tabs."""
    try:
        return yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return yaml.safe_load(text.replace("\t", "  ")) or {}


def _load_db_harness_files(
    harness_type: str,
    harness_config_id: Optional[int],
    harness_config_version_id: Optional[int],
    *,
    fallback_to_default: bool = False,
) -> dict[str, Any]:
    """Read optional harness_configs directory (config.yaml / dsh_settings.yaml / user_proxy_model.json).

    When ``harness_config_id`` and ``harness_config_version_id`` are both empty and
    ``fallback_to_default=True``, falls back to the DB default harness scheme
    (``harness_type=<eff_type> AND is_default=1``) when present on disk, preserving
    100% compatibility with the built-in sanitized ``scheme=27`` blueprint when DB has none.
    """
    eff_type = _canonical_sandbox_harness(harness_type)
    explicit_request = bool(harness_config_id or harness_config_version_id)
    resolved_config_id = int(harness_config_id) if harness_config_id else None
    resolved_version_id = int(harness_config_version_id) if harness_config_version_id else None
    resolved_version = ""
    source_kind = "explicit" if explicit_request else "builtin_scheme_27"

    def _resolve_default_harness_id(conn) -> Optional[int]:
        row = conn.execute(
            "SELECT id FROM harness_configs WHERE harness_type = ? AND is_default = 1 "
            "ORDER BY updated_at DESC, id DESC LIMIT 1",
            (eff_type,),
        ).fetchone()
        if row:
            return int(row["id"])
        row2 = conn.execute(
            "SELECT id FROM harness_configs WHERE harness_type = ? "
            "ORDER BY id ASC LIMIT 1",
            (eff_type,),
        ).fetchone()
        return int(row2["id"]) if row2 else None

    if explicit_request:
        # Guard against cross-harness scheme leakage (e.g. template inherited dsh harness_config_id=12
        # onto a claude-code stage). If the explicit config/version belongs to a different harness_type,
        # ignore it and fall back cleanly to the DB default scheme for eff_type when permitted.
        try:
            with get_connection() as conn:
                mismatch = False
                if resolved_version_id:
                    vrow = conn.execute(
                        "SELECT config_id FROM harness_config_versions WHERE id = ?",
                        (resolved_version_id,),
                    ).fetchone()
                    if vrow:
                        srow = conn.execute(
                            "SELECT harness_type FROM harness_configs WHERE id = ?",
                            (int(vrow["config_id"]),),
                        ).fetchone()
                        if srow and _canonical_sandbox_harness(srow["harness_type"]) != eff_type:
                            mismatch = True
                elif resolved_config_id:
                    srow = conn.execute(
                        "SELECT harness_type FROM harness_configs WHERE id = ?",
                        (resolved_config_id,),
                    ).fetchone()
                    if srow and _canonical_sandbox_harness(srow["harness_type"]) != eff_type:
                        mismatch = True
                if mismatch:
                    explicit_request = False
                    orig_cid, orig_vid = resolved_config_id, resolved_version_id
                    resolved_config_id = None
                    resolved_version_id = None
                    source_kind = "builtin_scheme_27"
                    logging.getLogger(__name__).warning(
                        "[hive-sandbox] ignoring cross-harness harness_config_id=%s/version_id=%s for harness=%s",
                        orig_cid,
                        orig_vid,
                        eff_type,
                    )
        except Exception:
            pass

    if not explicit_request:
        if not fallback_to_default:
            return {}
        try:
            with get_connection() as conn:
                default_id = _resolve_default_harness_id(conn)
            if not default_id:
                return {}
            resolved_config_id = default_id
            source_kind = "db_default"
        except Exception:
            return {}

    sdir = ""
    try:
        from ..routers import harness_configs as harness_configs_router

        with get_connection() as conn:
            sdir, ver_row, _desc = harness_configs_router.resolve_settings_dir(
                conn, eff_type, resolved_version_id, resolved_config_id
            )
            if isinstance(ver_row, Mapping):
                if ver_row.get("id") is not None:
                    resolved_version_id = int(ver_row["id"])
                if ver_row.get("config_id") is not None:
                    resolved_config_id = int(ver_row["config_id"])
                resolved_version = str(ver_row.get("version") or "")
            # Guard against resolve_settings_dir falling back to flat SETTINGS_DIR when no scheme dir exists
            if not explicit_request and os.path.abspath(sdir) == os.path.abspath(settings.SETTINGS_DIR):
                sdir = ""
    except Exception:
        # Pure-stdlib/PyYAML fallback when omegaconf is not installed in the test environment
        try:
            with get_connection() as conn:
                scheme_row = None
                ver_name = ""
                if resolved_version_id:
                    vrow = conn.execute(
                        "SELECT * FROM harness_config_versions WHERE id = ?",
                        (int(resolved_version_id),),
                    ).fetchone()
                    if vrow:
                        ver_name = str(vrow["version"] or "")
                        resolved_config_id = int(vrow["config_id"])
                        scheme_row = conn.execute(
                            "SELECT * FROM harness_configs WHERE id = ?", (vrow["config_id"],)
                        ).fetchone()
                elif resolved_config_id:
                    scheme_row = conn.execute(
                        "SELECT * FROM harness_configs WHERE id = ?", (int(resolved_config_id),)
                    ).fetchone()
                    if scheme_row:
                        vrow = conn.execute(
                            "SELECT id, version FROM harness_config_versions "
                            "WHERE config_id = ? AND status = 'published' "
                            "ORDER BY created_at DESC, id DESC LIMIT 1",
                            (int(resolved_config_id),),
                        ).fetchone()
                        if vrow:
                            resolved_version_id = int(vrow["id"])
                            ver_name = str(vrow["version"] or "")
                if scheme_row and _canonical_sandbox_harness(scheme_row["harness_type"]) != eff_type:
                    scheme_row = None
                if scheme_row:
                    rel_dir = str(scheme_row["harness_dir"] or "").strip("/") or f"harness/{scheme_row['harness_type']}/harness-{scheme_row['id']}"
                    base = Path(settings.HARNESS_DIR) / rel_dir
                    if ver_name and (base / ver_name).is_dir():
                        sdir = str(base / ver_name)
                        resolved_version = ver_name
                    elif (base / "draft").is_dir():
                        sdir = str(base / "draft")
                        resolved_version = "draft"
        except Exception:
            return {}
    out: dict[str, Any] = {}
    if sdir and os.path.isdir(sdir):
        root = Path(sdir)
        for fname, key in (
            ("config.yaml", "config_yaml"),
            ("dsh_settings.yaml", "dsh_settings"),
            ("cc_settings.json", "cc_settings"),
            ("openclaw.json", "openclaw_settings"),
            ("user_proxy_model.json", "user_proxy_model"),
        ):
            fpath = root / fname
            if not fpath.is_file():
                continue
            try:
                text = fpath.read_text(encoding="utf-8")
                parsed = json.loads(text) if fname.endswith(".json") else _safe_load_yaml_tolerant(text)
                if isinstance(parsed, dict):
                    out[key] = parsed
            except Exception:
                continue

    # TEAM-340: Load harness-specific agent_config (opencode.json, config.toml, models.json,
    # openclaw_tui.json, hermes_config.yaml, jw_*_config.yaml, openjiuwen.json, grok_config.toml,
    # .taichu.json, etc.) from DB scheme dir first, falling back to platform/settings/ (.example).
    if eff_type not in ("dsh", "claude-code", "openclaw"):
        cand_dirs: list[tuple[Path, bool]] = []
        if sdir and os.path.isdir(sdir):
            cand_dirs.append((Path(sdir), False))
        if settings.SETTINGS_DIR and os.path.isdir(settings.SETTINGS_DIR):
            cand_dirs.append((Path(settings.SETTINGS_DIR), True))
        agent_cfg_doc, agent_cfg_src = _load_agent_config_from_dirs(eff_type, cand_dirs)
        if isinstance(agent_cfg_doc, dict):
            out["agent_config"] = agent_cfg_doc
            out["_agent_config_source_path"] = agent_cfg_src

    if out:
        out["_meta"] = {
            "source": source_kind,
            "harness_config_id": resolved_config_id,
            "harness_config_version_id": resolved_version_id,
            "version": resolved_version,
        }
    return out


def _normalize_provider_base_url(url: str, api_type: str = "openai-completions") -> str:
    """Align base URL ``/v1`` suffix semantics with ``prepare_config.normalize_base_url`` and ``instances.py``."""
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    api = str(api_type or "openai-completions").strip().lower()
    if api == "openai-completions":
        u = cleaned.rstrip("/")
        return u if u.endswith("/v1") else f"{u}/v1"
    if api == "anthropic-messages":
        u = cleaned.rstrip("/")
        return u[:-3].rstrip("/") if u.endswith("/v1") else u
    return cleaned


def _apply_sandbox_key_suffix(key: str, sandbox_suffix: str, suffix_api_keys: bool) -> str:
    cleaned = str(key or "").strip()
    if not cleaned:
        return ""
    if suffix_api_keys and sandbox_suffix and not cleaned.endswith(f"_{sandbox_suffix}"):
        return f"{cleaned}_{sandbox_suffix}"
    return cleaned


def _normalize_resources(raw_res: Mapping[str, Any] | None, fallback: Mapping[str, str]) -> dict[str, str]:
    res = dict(raw_res or {})
    if "requests" in res or "limits" in res:
        req = res.get("requests") or {}
        lim = res.get("limits") or {}
        return {
            "cpu_request": str(req.get("cpu") or fallback["cpu_request"]),
            "cpu_limit": str(lim.get("cpu") or fallback["cpu_limit"]),
            "memory_request": str(req.get("memory") or fallback["memory_request"]),
            "memory_limit": str(lim.get("memory") or fallback["memory_limit"]),
        }
    return {
        "cpu_request": str(res.get("cpu_request") or fallback["cpu_request"]),
        "cpu_limit": str(res.get("cpu_limit") or fallback["cpu_limit"]),
        "memory_request": str(res.get("memory_request") or fallback["memory_request"]),
        "memory_limit": str(res.get("memory_limit") or fallback["memory_limit"]),
    }


def _merge_env_entries(
    base_env: list[dict[str, str]],
    extra_env: Any,
    runtime_secret_names: tuple[str, ...],
) -> list[dict[str, str]]:
    """Merge K8s-style env list without clobbering valid secret keys with placeholders (TEAM-298)."""
    by_name: dict[str, str] = {}
    order: list[str] = []

    def _put(name: str, value: str, *, protect_valid_secret: bool = False) -> None:
        k = str(name or "").strip()
        if not k:
            return
        v = str(value)
        if protect_valid_secret and k in by_name and _is_secret_env_name(k):
            if _is_valid_non_placeholder_key(by_name[k]) and not _is_valid_non_placeholder_key(v):
                # Never overwrite a real runtime secret (e.g. 51-char SERPER_API_KEY) with a placeholder ("sk-key")
                return
        if k not in by_name:
            order.append(k)
        by_name[k] = v

    for item in base_env:
        if isinstance(item, Mapping) and item.get("name"):
            _put(str(item["name"]), str(item.get("value", "")))

    if isinstance(extra_env, Mapping):
        for k, v in extra_env.items():
            _put(str(k), str(v), protect_valid_secret=True)
    elif isinstance(extra_env, list):
        for item in extra_env:
            if isinstance(item, Mapping) and item.get("name"):
                _put(str(item["name"]), str(item.get("value", "")), protect_valid_secret=True)

    # Populate optional runtime secret env vars solely from host process environment
    for sec_name in runtime_secret_names:
        val = str(os.environ.get(sec_name) or "").strip()
        if val:
            _put(sec_name, val, protect_valid_secret=True)

    return [{"name": k, "value": by_name[k]} for k in order]


_DSH_THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
_DSH_THINKING_BUDGET_KEYS = ("minimal", "low", "medium", "high")
_DSH_THINKING_FORMATS = (
    "openai",
    "deepseek",
    "openrouter",
    "together",
    "zai",
    "qwen",
    "string-thinking",
    "ant-ling",
)


def _norm_pos_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    try:
        parsed = int(value)
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def _norm_dsh_reasoning(value: Any) -> Optional[str]:
    if value is False:
        return "off"
    if not isinstance(value, str):
        return None
    level = value.strip().lower()
    return level if level in _DSH_THINKING_LEVELS else None


def _norm_dsh_reasoning_efforts(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return False if value is False else None
    if not isinstance(value, Mapping):
        return None
    normalized: dict[str, Any] = {}
    for k, v in value.items():
        if k is False:
            normalized.setdefault("off", v)
        elif isinstance(k, str):
            normalized[k.strip().lower()] = v
    efforts: dict[str, Optional[str]] = {}
    for level in _DSH_THINKING_LEVELS:
        if level not in normalized:
            continue
        wire = normalized[level]
        if wire is None:
            if level == "off":
                efforts[level] = None
        elif wire is False and level == "off":
            efforts[level] = "off"
        elif isinstance(wire, str) and wire.strip():
            efforts[level] = wire.strip()
    return efforts if any(level != "off" for level in efforts) else None


def _norm_dsh_compat(value: Any) -> Optional[dict[str, Any]]:
    if not isinstance(value, Mapping):
        return None
    out: dict[str, Any] = {}
    fmt = value.get("thinkingFormat")
    if isinstance(fmt, str) and fmt.strip() in _DSH_THINKING_FORMATS:
        out["thinkingFormat"] = fmt.strip()
    supports = value.get("supportsReasoningEffort")
    if isinstance(supports, bool):
        out["supportsReasoningEffort"] = supports
    return out or None


def _merge_dsh_compat(*candidates: Any) -> Optional[dict[str, Any]]:
    merged: dict[str, Any] = {}
    for cand in candidates:
        norm = _norm_dsh_compat(cand)
        if norm:
            merged.update(norm)
    return merged or None


def _norm_dsh_thinking_budgets(value: Any) -> Optional[dict[str, int]]:
    if not isinstance(value, Mapping):
        return None
    out: dict[str, int] = {}
    for key in _DSH_THINKING_BUDGET_KEYS:
        budget = _norm_pos_int(value.get(key))
        if budget is not None:
            out[key] = budget
    return out or None


def _pick_slot_field(slot: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in slot and slot[key] is not None:
            return slot[key]
    return None


def _apply_model_slots_to_dsh_and_proxy(
    *,
    dsh_settings: dict[str, Any],
    user_proxy_model: dict[str, Any],
    model_slots: Mapping[str, Any],
    sandbox_suffix: str = "",
    suffix_api_keys: bool = True,
    suffix_explicit: bool = False,
    dynamic_slot_keys: Optional[Mapping[str, str]] = None,
    key_sources_out: Optional[dict[str, str]] = None,
    harness_type: str = "dsh",
    base_cc_settings: Optional[Mapping[str, Any]] = None,
    base_agent_config: Optional[Mapping[str, Any]] = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Overlay stage ``model_slots`` (main / simulator / evaluator) onto DSH & proxy templates.

    Key precedence per role (TEAM-284 / TEAM-287):
    1. Explicit runtime ``secret_ref`` or valid non-placeholder host env var;
    2. Dynamically minted ``key_gen.yaml`` real API key (``dynamic_slot_keys[role]``);
    3. Inherited DB default / explicit Harness scheme credential.

    Also synchronizes the resolved ``main`` route into ``user_proxy_model["main"]`` so
    ``openclaw-task/harness_automation.py`` (L325-328, L962-978) consumes the exact
    ``provider``/``model``/``base_url``/``api``/``api_key`` without silently falling back to
    hardcoded ``deepseek-official / deepseek-v4-flash`` (TEAM-284).
    For ``claude-code`` (TEAM-294), ``main`` and ``evaluator`` default to ``anthropic-messages``
    (stripping trailing ``/v1`` from ``ANTHROPIC_BASE_URL``), matching ``instances.py`` and
    ``claude_agent_sdk`` even when running DeepSeek models.
    """
    dsh = copy.deepcopy(dsh_settings)
    proxy = copy.deepcopy(user_proxy_model)
    dyn_keys = dict(dynamic_slot_keys or {})
    sources: dict[str, str] = {}
    eff_harness = _canonical_sandbox_harness(harness_type)
    is_claude_code = eff_harness == "claude-code"
    cc_db_env = (
        base_cc_settings.get("env")
        if isinstance(base_cc_settings, Mapping) and isinstance(base_cc_settings.get("env"), Mapping)
        else {}
    )
    cc_db_key = str(cc_db_env.get("ANTHROPIC_AUTH_TOKEN") or cc_db_env.get("ANTHROPIC_API_KEY") or "").strip()
    agent_cfg_db_key = _extract_agent_config_main_key(eff_harness, base_agent_config)

    main_slot = model_slots.get("main") if isinstance(model_slots.get("main"), Mapping) else {}
    main_id = str(main_slot.get("id") or "").strip()
    main_base_url = _slot_base_url(main_slot)
    main_api_type = str(main_slot.get("api_type") or "").strip()
    main_provider_req = str(main_slot.get("provider") or "").strip()
    main_max_tokens = main_slot.get("max_tokens")
    main_context_window = _norm_pos_int(_pick_slot_field(main_slot, "context_window", "contextWindow"))
    main_reasoning = _norm_dsh_reasoning(_pick_slot_field(main_slot, "reasoning"))
    main_reasoning_efforts = _norm_dsh_reasoning_efforts(
        _pick_slot_field(main_slot, "reasoning_efforts", "reasoningEfforts")
    )
    main_compat = _norm_dsh_compat(_pick_slot_field(main_slot, "compat"))
    main_thinking_budgets = _norm_dsh_thinking_budgets(
        _pick_slot_field(main_slot, "thinking_budgets", "thinkingBudgets")
    )
    main_secret_ref = str(main_slot.get("secret_ref") or "").strip()

    default_model_block = dsh.setdefault("agent-default-model", {})
    provider_key = (
        main_provider_req
        or str(default_model_block.get("provider") or "").strip()
        or "custom"
    )
    providers = dsh.setdefault("llm-pi-ai", {}).setdefault("providers", {})
    custom = providers.setdefault(provider_key, {})
    custom.setdefault("displayName", provider_key)
    api_key_env = str(custom.get("apiKeyEnv") or f"{provider_key.replace('-', '_').upper()}_API_KEY")
    custom["apiKeyEnv"] = api_key_env

    prev_api = str(custom.get("api") or "").strip()
    if main_api_type:
        custom["api"] = main_api_type
    elif is_claude_code:
        # claude-code CLI ALWAYS speaks Anthropic Messages (/v1/messages) -> ANTHROPIC_BASE_URL has NO /v1
        custom["api"] = "anthropic-messages"
    elif main_id:
        low_id = main_id.lower()
        if "claude" in low_id or "opus" in low_id:
            custom.setdefault("api", "anthropic-messages")
        else:
            # DeepSeek / OpenAI-compatible models default to openai-completions
            custom.setdefault("api", "openai-completions")
            if custom.get("api") == "anthropic-messages":
                custom["api"] = "openai-completions"

    eff_api = str(custom.get("api") or ("anthropic-messages" if is_claude_code else "openai-completions")).strip()
    api_switched = bool(prev_api and prev_api != eff_api)

    env_main_base = str(os.environ.get("CHAIN_MAIN_MODEL_BASE_URL") or "").strip()
    if main_base_url:
        custom["baseURL"] = _normalize_provider_base_url(main_base_url, eff_api)
    elif env_main_base:
        custom["baseURL"] = _normalize_provider_base_url(env_main_base, eff_api)
    elif api_switched and custom.get("baseURL"):
        custom["baseURL"] = _normalize_provider_base_url(str(custom["baseURL"]), eff_api)

    if main_id:
        default_model_block["provider"] = provider_key
        default_model_block["model"] = main_id
        models_list = custom.get("models")
        if not isinstance(models_list, list) or not models_list:
            models_list = [{
                "id": main_id,
                "contextWindow": 200000,
                "maxTokens": int(main_max_tokens or 120000),
                "input": ["text", "image"],
                "reasoningEfforts": {"low": "low", "medium": "medium", "high": "high"},
            }]
        else:
            models_list = copy.deepcopy(models_list)
            models_list[0]["id"] = main_id
            if main_max_tokens:
                models_list[0]["maxTokens"] = int(main_max_tokens)
        custom["models"] = models_list
    elif not default_model_block.get("provider"):
        default_model_block["provider"] = provider_key

    # Normalize & overlay thinking/capacity fields onto dsh_settings (TEAM-328)
    models_list_now = custom.get("models") if isinstance(custom.get("models"), list) else []
    first_model_entry = models_list_now[0] if models_list_now and isinstance(models_list_now[0], dict) else {}
    if first_model_entry:
        if main_context_window is not None:
            first_model_entry["contextWindow"] = main_context_window
        if main_reasoning_efforts is not None:
            first_model_entry["reasoningEfforts"] = (
                False if main_reasoning_efforts is False else dict(main_reasoning_efforts)
            )
        elif "reasoningEfforts" in first_model_entry:
            norm_existing_efforts = _norm_dsh_reasoning_efforts(first_model_entry.get("reasoningEfforts"))
            if norm_existing_efforts is not None:
                first_model_entry["reasoningEfforts"] = (
                    False if norm_existing_efforts is False else dict(norm_existing_efforts)
                )
        if eff_api == "openai-completions":
            merged_entry_compat = _merge_dsh_compat(first_model_entry.get("compat"), main_compat)
            if merged_entry_compat:
                first_model_entry["compat"] = merged_entry_compat
        else:
            first_model_entry.pop("compat", None)

    if eff_api != "openai-completions":
        custom.pop("compat", None)

    eff_reasoning_efforts = (
        main_reasoning_efforts
        if main_reasoning_efforts is not None
        else _norm_dsh_reasoning_efforts(first_model_entry.get("reasoningEfforts"))
    )
    if eff_reasoning_efforts is False:
        if main_reasoning == "off":
            custom["reasoning"] = "off"
            default_model_block["reasoningEffort"] = "off"
        else:
            custom.pop("reasoning", None)
            default_model_block.pop("reasoningEffort", None)
    else:
        if main_reasoning is not None:
            custom["reasoning"] = main_reasoning
            default_model_block["reasoningEffort"] = main_reasoning
        elif custom.get("reasoning") is False:
            custom["reasoning"] = "off"
        if default_model_block.get("reasoningEffort") is False:
            default_model_block["reasoningEffort"] = "off"

    if main_thinking_budgets:
        custom["thinkingBudgets"] = dict(main_thinking_budgets)

    # Resolve effective main model id, base_url, capacity & thinking fields for syncing into user_proxy_model["main"]
    eff_main_model = (
        main_id
        or str(default_model_block.get("model") or "").strip()
        or str(first_model_entry.get("id") or "").strip()
    )
    eff_main_base_url = str(custom.get("baseURL") or "").strip()
    eff_max_tokens = main_max_tokens or first_model_entry.get("maxTokens")
    eff_context_window = main_context_window or _norm_pos_int(first_model_entry.get("contextWindow"))
    eff_reasoning = (
        main_reasoning
        if main_reasoning is not None
        else (
            _norm_dsh_reasoning(default_model_block.get("reasoningEffort"))
            or _norm_dsh_reasoning(custom.get("reasoning"))
            or _norm_dsh_reasoning(first_model_entry.get("reasoning"))
        )
    )
    if eff_reasoning_efforts is False and eff_reasoning != "off":
        eff_reasoning = None
    eff_compat = (
        _merge_dsh_compat(custom.get("compat"), first_model_entry.get("compat"), main_compat)
        if eff_api == "openai-completions"
        else None
    )
    eff_thinking_budgets = (
        main_thinking_budgets or _norm_dsh_thinking_budgets(custom.get("thinkingBudgets"))
    )

    # Resolve main model runtime API key:
    # 1) explicit secret_ref / valid env var -> 2) key_gen dynamic key -> 3) DB harness credential
    creds = dsh.setdefault("credentials", {})
    env_main_key = resolve_runtime_secret(
        main_secret_ref,
        fallback_env_names=(api_key_env, "CUSTOM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"),
    )
    dyn_main_key = str(dyn_keys.get("main") or "").strip()
    if env_main_key and (not dyn_main_key or _is_valid_non_placeholder_key(env_main_key)):
        main_key_src = "secret_ref" if main_secret_ref else "env"
        do_suffix = _should_suffix_slot_key(
            eff_main_model,
            key_source=main_key_src,
            suffix_api_keys=suffix_api_keys,
            suffix_explicit=suffix_explicit,
        )
        creds[api_key_env] = _apply_sandbox_key_suffix(env_main_key, sandbox_suffix, do_suffix)
        sources["main"] = main_key_src
    elif dyn_main_key:
        do_suffix = _should_suffix_slot_key(
            eff_main_model,
            key_source="key_gen",
            suffix_api_keys=suffix_api_keys,
            suffix_explicit=suffix_explicit,
        )
        creds[api_key_env] = _apply_sandbox_key_suffix(dyn_main_key, sandbox_suffix, do_suffix)
        sources["main"] = "key_gen"
    elif creds.get(api_key_env):
        do_suffix = _should_suffix_slot_key(
            eff_main_model,
            key_source="harness_db",
            suffix_api_keys=suffix_api_keys,
            suffix_explicit=suffix_explicit,
        )
        creds[api_key_env] = _apply_sandbox_key_suffix(str(creds[api_key_env]), sandbox_suffix, do_suffix)
        sources["main"] = "harness_db"
    elif is_claude_code and cc_db_key:
        # claude-code DB schemes (e.g. harness-4) store their token in cc_settings.json rather than dsh_settings.yaml;
        # propagate it into user_proxy_model["main"]["api_key"] so claudecode_client (setting_sources=["project"])
        # never boots with apiKeySource='none' -> authentication_failed.
        do_suffix = _should_suffix_slot_key(
            eff_main_model,
            key_source="harness_db",
            suffix_api_keys=suffix_api_keys,
            suffix_explicit=suffix_explicit,
        )
        creds[api_key_env] = _apply_sandbox_key_suffix(cc_db_key, sandbox_suffix, do_suffix)
        sources["main"] = "harness_db"
    elif agent_cfg_db_key:
        # Non-DSH harnesses (opencode/codex/pi/hermes/grok/openjiuwen/jiuwenswarm*/openclaw-tui/taichu)
        # store their scheme default key in their own agent_config file; propagate as Priority-3 fallback.
        do_suffix = _should_suffix_slot_key(
            eff_main_model,
            key_source="harness_db",
            suffix_api_keys=suffix_api_keys,
            suffix_explicit=suffix_explicit,
        )
        creds[api_key_env] = _apply_sandbox_key_suffix(agent_cfg_db_key, sandbox_suffix, do_suffix)
        sources["main"] = "harness_db"
    else:
        sources["main"] = "none"

    eff_main_key = str(creds.get(api_key_env) or "").strip()

    exa_key = resolve_runtime_secret("", fallback_env_names=("EXA_API_KEY",))
    if exa_key:
        creds["EXA_API_KEY"] = exa_key

    # Synchronize main route into user_proxy_model["main"] (TEAM-284)
    if eff_main_model or eff_main_base_url:
        main_proxy = copy.deepcopy(proxy.get("main")) if isinstance(proxy.get("main"), Mapping) else {}
        main_proxy["provider"] = provider_key
        if eff_main_model:
            main_proxy["model"] = eff_main_model
        if eff_main_base_url:
            main_proxy["base_url"] = eff_main_base_url
        if eff_api:
            main_proxy["api"] = eff_api
        if eff_max_tokens:
            try:
                tok_int = int(eff_max_tokens)
                if tok_int > 0:
                    main_proxy["max_tokens"] = tok_int
            except (TypeError, ValueError):
                pass
        if eff_context_window is not None:
            main_proxy["context_window"] = eff_context_window
        if eff_reasoning is not None:
            main_proxy["reasoning"] = eff_reasoning
        elif eff_reasoning_efforts is False:
            main_proxy.pop("reasoning", None)
        if eff_reasoning_efforts is not None:
            main_proxy["reasoning_efforts"] = (
                False if eff_reasoning_efforts is False else dict(eff_reasoning_efforts)
            )
        if eff_compat and eff_api == "openai-completions":
            main_proxy["compat"] = dict(eff_compat)
        elif eff_api != "openai-completions":
            main_proxy.pop("compat", None)
        if eff_thinking_budgets:
            main_proxy["thinking_budgets"] = dict(eff_thinking_budgets)
        if eff_main_key:
            main_proxy["api_key"] = eff_main_key
        elif main_proxy.get("api_key"):
            do_suffix = _should_suffix_slot_key(
                eff_main_model,
                key_source="harness_db",
                suffix_api_keys=suffix_api_keys,
                suffix_explicit=suffix_explicit,
            )
            main_proxy["api_key"] = _apply_sandbox_key_suffix(
                str(main_proxy["api_key"]), sandbox_suffix, do_suffix
            )
            if sources["main"] == "none":
                sources["main"] = "harness_db"
        proxy["main"] = main_proxy

    # Apply simulator slot to user_proxy_model.json (supports both `simulator` and `user` aliases)
    sim_slot = (
        model_slots.get("simulator")
        if isinstance(model_slots.get("simulator"), Mapping)
        else (model_slots.get("user") if isinstance(model_slots.get("user"), Mapping) else {})
    )
    sim_cfg = proxy.setdefault("user_simulator", {})
    if sim_slot.get("id"):
        sim_cfg["model"] = str(sim_slot["id"]).strip()
    sim_base_raw = _slot_base_url(sim_slot)
    if sim_base_raw:
        sim_cfg["base_url"] = _normalize_provider_base_url(sim_base_raw, "openai-completions")
    elif os.environ.get("SIMULATOR_OPENAI_BASE_URL"):
        sim_cfg["base_url"] = _normalize_provider_base_url(
            str(os.environ["SIMULATOR_OPENAI_BASE_URL"]), "openai-completions"
        )
    elif sim_cfg.get("base_url"):
        sim_cfg["base_url"] = _normalize_provider_base_url(str(sim_cfg["base_url"]), "openai-completions")

    sim_model_eff = str(sim_cfg.get("model") or "").strip()
    sim_secret_ref = str(sim_slot.get("secret_ref") or "").strip()
    env_sim_key = resolve_runtime_secret(
        sim_secret_ref,
        fallback_env_names=("SIMULATOR_OPENAI_API_KEY", "USER_SIMULATOR_API_KEY"),
    )
    dyn_sim_key = str(dyn_keys.get("simulator") or "").strip()
    if env_sim_key and (not dyn_sim_key or _is_valid_non_placeholder_key(env_sim_key)):
        sim_src = "secret_ref" if sim_secret_ref else "env"
        do_suffix = _should_suffix_slot_key(
            sim_model_eff,
            key_source=sim_src,
            suffix_api_keys=suffix_api_keys,
            suffix_explicit=suffix_explicit,
        )
        sim_cfg["api_key"] = _apply_sandbox_key_suffix(env_sim_key, sandbox_suffix, do_suffix)
        sources["simulator"] = sim_src
    elif dyn_sim_key:
        do_suffix = _should_suffix_slot_key(
            sim_model_eff,
            key_source="key_gen",
            suffix_api_keys=suffix_api_keys,
            suffix_explicit=suffix_explicit,
        )
        sim_cfg["api_key"] = _apply_sandbox_key_suffix(dyn_sim_key, sandbox_suffix, do_suffix)
        sources["simulator"] = "key_gen"
    elif sim_cfg.get("api_key"):
        do_suffix = _should_suffix_slot_key(
            sim_model_eff,
            key_source="harness_db",
            suffix_api_keys=suffix_api_keys,
            suffix_explicit=suffix_explicit,
        )
        sim_cfg["api_key"] = _apply_sandbox_key_suffix(str(sim_cfg["api_key"]), sandbox_suffix, do_suffix)
        sources["simulator"] = "harness_db"
    else:
        sources["simulator"] = "none"

    # Optional evaluator slot
    eval_slot = model_slots.get("evaluator") if isinstance(model_slots.get("evaluator"), Mapping) else {}
    eval_base_raw = _slot_base_url(eval_slot)
    dyn_eval_key = str(dyn_keys.get("evaluator") or "").strip()
    if eval_slot.get("id") or eval_base_raw or dyn_eval_key or eval_slot.get("secret_ref"):
        eval_cfg = proxy.setdefault("evaluator", {})
        if eval_slot.get("id"):
            eval_cfg["model"] = str(eval_slot["id"]).strip()
        default_eval_api = "anthropic-messages" if is_claude_code else "openai-completions"
        eval_api = str(eval_slot.get("api_type") or eval_cfg.get("api") or default_eval_api).strip()
        if is_claude_code and not eval_slot.get("api_type"):
            eval_api = "anthropic-messages"
        eval_cfg["api"] = eval_api
        if eval_base_raw:
            eval_cfg["base_url"] = _normalize_provider_base_url(eval_base_raw, eval_api)
        elif eval_cfg.get("base_url") and is_claude_code:
            eval_cfg["base_url"] = _normalize_provider_base_url(str(eval_cfg["base_url"]), eval_api)
        eval_cfg.setdefault("provider", "custom-eval")
        eval_model_eff = str(eval_cfg.get("model") or "").strip()
        eval_secret_ref = str(eval_slot.get("secret_ref") or "").strip()
        eval_env_names = ("EVALUATOR_API_KEY",) if dyn_eval_key else ("EVALUATOR_API_KEY", "CUSTOM_API_KEY")
        env_eval_key = resolve_runtime_secret(eval_secret_ref, fallback_env_names=eval_env_names)
        if env_eval_key and (not dyn_eval_key or _is_valid_non_placeholder_key(env_eval_key)):
            eval_src = "secret_ref" if eval_secret_ref else "env"
            do_suffix = _should_suffix_slot_key(
                eval_model_eff,
                key_source=eval_src,
                suffix_api_keys=suffix_api_keys,
                suffix_explicit=suffix_explicit,
            )
            eval_cfg["api_key"] = _apply_sandbox_key_suffix(env_eval_key, sandbox_suffix, do_suffix)
            sources["evaluator"] = eval_src
        elif dyn_eval_key:
            do_suffix = _should_suffix_slot_key(
                eval_model_eff,
                key_source="key_gen",
                suffix_api_keys=suffix_api_keys,
                suffix_explicit=suffix_explicit,
            )
            eval_cfg["api_key"] = _apply_sandbox_key_suffix(dyn_eval_key, sandbox_suffix, do_suffix)
            sources["evaluator"] = "key_gen"
        elif eval_cfg.get("api_key"):
            do_suffix = _should_suffix_slot_key(
                eval_model_eff,
                key_source="harness_db",
                suffix_api_keys=suffix_api_keys,
                suffix_explicit=suffix_explicit,
            )
            eval_cfg["api_key"] = _apply_sandbox_key_suffix(str(eval_cfg["api_key"]), sandbox_suffix, do_suffix)
            sources["evaluator"] = "harness_db"
        elif is_claude_code and (eff_main_key or cc_db_key):
            # In claude-code, evaluator also launches claude CLI via user_proxy_model["evaluator"] override;
            # fall back to resolved main / cc_settings token so evaluator never lacks ANTHROPIC_AUTH_TOKEN.
            fallback_src = (
                sources.get("main")
                if eff_main_key and sources.get("main") not in (None, "", "none")
                else "harness_db"
            )
            eval_cfg["api_key"] = eff_main_key or cc_db_key
            sources["evaluator"] = fallback_src
        else:
            sources["evaluator"] = "none"
    elif isinstance(proxy.get("evaluator"), Mapping) and proxy["evaluator"].get("api_key"):
        sources["evaluator"] = "harness_db"
    else:
        sources["evaluator"] = "none"

    # Optional independent Model QC slot (TEAM-296): always OpenAI-compatible (/v1), zero plaintext persistence
    qc_slot = model_slots.get("qc") if isinstance(model_slots.get("qc"), Mapping) else {}
    qc_base_raw = _slot_base_url(qc_slot)
    dyn_qc_key = str(dyn_keys.get("qc") or "").strip()
    env_qc_base = str(
        os.environ.get("QC_MODEL_API_URL")
        or os.environ.get("INLINE_QC_API_URL")
        or ""
    ).strip()
    qc_secret_ref = str(qc_slot.get("secret_ref") or "").strip()
    env_qc_key = resolve_runtime_secret(
        qc_secret_ref,
        fallback_env_names=("QC_MODEL_API_KEY", "INLINE_QC_API_KEY", "LLM_API_KEY"),
    )
    if qc_slot.get("id") or qc_base_raw or dyn_qc_key or qc_secret_ref or (env_qc_base and env_qc_key):
        qc_cfg = proxy.setdefault("qc", {})
        if qc_slot.get("id"):
            qc_cfg["model"] = str(qc_slot["id"]).strip()
        elif not qc_cfg.get("model"):
            qc_cfg["model"] = str(
                os.environ.get("QC_MODEL_NAME")
                or os.environ.get("INLINE_QC_MODEL")
                or eff_main_model
                or "mock_model"
            ).strip()
        qc_cfg["api"] = "openai-completions"
        if qc_base_raw:
            qc_cfg["base_url"] = _normalize_provider_base_url(qc_base_raw, "openai-completions")
        elif env_qc_base:
            qc_cfg["base_url"] = _normalize_provider_base_url(env_qc_base, "openai-completions")
        elif qc_cfg.get("base_url"):
            qc_cfg["base_url"] = _normalize_provider_base_url(str(qc_cfg["base_url"]), "openai-completions")
        elif eff_main_base_url:
            qc_cfg["base_url"] = _normalize_provider_base_url(eff_main_base_url, "openai-completions")
        if qc_slot.get("max_tokens"):
            try:
                tok_q = int(qc_slot["max_tokens"])
                if tok_q > 0:
                    qc_cfg["max_tokens"] = tok_q
            except (TypeError, ValueError):
                pass
        qc_model_eff = str(qc_cfg.get("model") or "").strip()
        if env_qc_key and (not dyn_qc_key or _is_valid_non_placeholder_key(env_qc_key)):
            qc_src = "secret_ref" if qc_secret_ref else "env"
            do_suffix = _should_suffix_slot_key(
                qc_model_eff,
                key_source=qc_src,
                suffix_api_keys=suffix_api_keys,
                suffix_explicit=suffix_explicit,
            )
            qc_cfg["api_key"] = _apply_sandbox_key_suffix(env_qc_key, sandbox_suffix, do_suffix)
            sources["qc"] = qc_src
        elif dyn_qc_key:
            do_suffix = _should_suffix_slot_key(
                qc_model_eff,
                key_source="key_gen",
                suffix_api_keys=suffix_api_keys,
                suffix_explicit=suffix_explicit,
            )
            qc_cfg["api_key"] = _apply_sandbox_key_suffix(dyn_qc_key, sandbox_suffix, do_suffix)
            sources["qc"] = "key_gen"
        elif qc_cfg.get("api_key"):
            do_suffix = _should_suffix_slot_key(
                qc_model_eff,
                key_source="harness_db",
                suffix_api_keys=suffix_api_keys,
                suffix_explicit=suffix_explicit,
            )
            qc_cfg["api_key"] = _apply_sandbox_key_suffix(str(qc_cfg["api_key"]), sandbox_suffix, do_suffix)
            sources["qc"] = "harness_db"
        elif is_claude_code and (eff_main_key or cc_db_key):
            fallback_src = (
                sources.get("main")
                if eff_main_key and sources.get("main") not in (None, "", "none")
                else "harness_db"
            )
            qc_cfg["api_key"] = eff_main_key or cc_db_key
            sources["qc"] = fallback_src
        else:
            sources["qc"] = "none"
    elif isinstance(proxy.get("qc"), Mapping) and proxy["qc"].get("api_key"):
        sources["qc"] = "harness_db"
    else:
        sources["qc"] = "none"

    if key_sources_out is not None:
        key_sources_out.clear()
        key_sources_out.update(sources)

    return dsh, proxy


def _build_cc_settings_overlay(
    *,
    base_cc_settings: Optional[Mapping[str, Any]],
    user_proxy_model: Mapping[str, Any],
    model_slots: Mapping[str, Any],
) -> dict[str, Any]:
    """Build sanitized runtime ``~/.claude/settings.json`` for ``claude-code`` stages (TEAM-294).

    Aligns with ``instances.py``: ``ANTHROPIC_BASE_URL`` strips trailing ``/v1``,
    ``ANTHROPIC_AUTH_TOKEN`` / ``ANTHROPIC_MODEL`` / ``ANTHROPIC_SMALL_FAST_MODEL`` follow the
    resolved ``main`` slot, and ``API_TIMEOUT_MS`` defaults to 18000000 (5h, matching :8087).
    """
    cfg: dict[str, Any] = copy.deepcopy(dict(base_cc_settings)) if isinstance(base_cc_settings, Mapping) else {}
    env_block = cfg.get("env")
    if not isinstance(env_block, dict):
        env_block = {}
        cfg["env"] = env_block

    main_proxy = user_proxy_model.get("main") if isinstance(user_proxy_model.get("main"), Mapping) else {}
    main_slot = model_slots.get("main") if isinstance(model_slots.get("main"), Mapping) else {}

    raw_base = (
        str(main_proxy.get("base_url") or "").strip()
        or _slot_base_url(main_slot)
        or str(env_block.get("ANTHROPIC_BASE_URL") or "").strip()
    )
    if raw_base:
        env_block["ANTHROPIC_BASE_URL"] = _normalize_provider_base_url(raw_base, "anthropic-messages")

    raw_key = str(main_proxy.get("api_key") or "").strip()
    if raw_key:
        env_block["ANTHROPIC_AUTH_TOKEN"] = raw_key

    raw_model = str(main_proxy.get("model") or main_slot.get("id") or "").strip()
    if raw_model:
        env_block["ANTHROPIC_MODEL"] = raw_model
        # Sync SMALL_FAST_MODEL to overridden model so non-Anthropic/mock gateways never fail on haiku
        env_block["ANTHROPIC_SMALL_FAST_MODEL"] = raw_model

    env_block.setdefault("API_TIMEOUT_MS", DEFAULT_CC_API_TIMEOUT_MS)
    return cfg


def _is_loopback_mock_url(raw_url: Any, *, allow_any_loopback: bool = False) -> Optional[int]:
    """Return loopback port if ``raw_url`` targets in-sandbox mock (``127.0.0.1:18555`` / ``localhost:18555``)."""
    raw = str(raw_url or "").strip()
    if not raw:
        return None
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return None
    if (parsed.hostname or "").lower() in {"127.0.0.1", "localhost"} and parsed.port:
        if parsed.port == 18555 or allow_any_loopback:
            return int(parsed.port)
    return None


def _detect_in_sandbox_loopback_mock_port(
    bundle: ResolvedSandboxBundle,
    stage_params: Optional[Mapping[str, Any]] = None,
) -> Optional[int]:
    """Return loopback mock port (e.g. 18555) when stage targets in-sandbox ``cc_mock_server.mjs``.

    Aligns with ``hive.py`` ``:18555`` in-sandbox mock server. Activates when
    ``stage_params.auto_start_loopback_mock`` is not ``False`` AND either:
    - ``stage_params.mock_llm_port`` is explicitly set, or
    - any model slot (``main`` / ``user_simulator`` / ``evaluator`` / ``qc`` / ``cc_settings``)
      points to ``http://127.0.0.1:18555`` / ``http://localhost:18555`` (or any loopback port when
      ``stage_params.enable_in_sandbox_mock=True``).
    """
    params = dict(stage_params or {})
    if params.get("auto_start_loopback_mock") is False:
        return None
    explicit_port = params.get("mock_llm_port")
    if explicit_port not in (None, "", 0, "0"):
        try:
            p = int(explicit_port)
            if 1024 <= p <= 65535:
                return p
        except (TypeError, ValueError):
            pass

    allow_any_loopback = bool(params.get("enable_in_sandbox_mock"))
    candidate_urls: list[str] = []
    cc_env = bundle.cc_settings.get("env") if isinstance(bundle.cc_settings, Mapping) else {}
    if isinstance(cc_env, Mapping) and cc_env.get("ANTHROPIC_BASE_URL"):
        candidate_urls.append(str(cc_env["ANTHROPIC_BASE_URL"]))
    for role in ("main", "user_simulator", "evaluator", "qc"):
        sec = bundle.user_proxy_model.get(role) if isinstance(bundle.user_proxy_model, Mapping) else None
        if isinstance(sec, Mapping) and sec.get("base_url"):
            candidate_urls.append(str(sec["base_url"]))

    for raw in candidate_urls:
        port = _is_loopback_mock_url(raw, allow_any_loopback=allow_any_loopback)
        if port is not None:
            return port
    return None


def _normalize_openclaw_base_url(url: str) -> str:
    """OpenClaw gateway requires ``/v1`` suffix on ``baseUrl`` for both OpenAI & Anthropic protocols."""
    cleaned = str(url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    return cleaned if cleaned.endswith("/v1") else f"{cleaned}/v1"


def _extract_gateway_port_from_ws_url(ws_url: Any, default_port: int = DEFAULT_OPENCLAW_GATEWAY_PORT) -> int:
    raw = str(ws_url or "").strip()
    if not raw:
        return int(default_port)
    try:
        parsed = urllib.parse.urlparse(raw)
        if parsed.port and 1 <= int(parsed.port) <= 65535:
            return int(parsed.port)
    except Exception:
        pass
    return int(default_port)


def _build_openclaw_settings_overlay(
    *,
    base_openclaw_settings: Optional[Mapping[str, Any]],
    user_proxy_model: Mapping[str, Any],
    model_slots: Mapping[str, Any],
    gateway_port: int = DEFAULT_OPENCLAW_GATEWAY_PORT,
    oc_agent_names: Optional[list[str]] = None,
    home: str = "/home/ma-user",
) -> dict[str, Any]:
    """Build sanitized runtime ``~/.openclaw/openclaw.json`` aligned with ``prepare_config._prepare_openclaw`` & ``instances.py`` (TEAM-298).

    - Supports both OpenClaw 6.6 ``agents.list`` and 10.6 ``agents.entries`` (with ``ownership="explicit"``);
    - Ensures ``baseUrl`` carries ``/v1`` suffix for all injected providers;
    - Injects independent ``main`` and per-agent (e.g. ``evaluator``) providers + explicit ``agentDir`` and ``workspace``;
    - Pre-registers all agent names declared in the task config to avoid 90s gateway restarts on ``create_agent``.
    """
    cfg: dict[str, Any] = (
        copy.deepcopy(dict(base_openclaw_settings))
        if isinstance(base_openclaw_settings, Mapping) and base_openclaw_settings
        else copy.deepcopy(OPENCLAW_DEFAULT_BLUEPRINT)
    )
    models_sec = cfg.setdefault("models", {})
    models_sec.setdefault("mode", "merge")
    providers = models_sec.setdefault("providers", {})
    agents_sec = cfg.setdefault("agents", {})
    defaults_sec = agents_sec.setdefault("defaults", {})
    defaults_sec.setdefault("workspace", str(PurePosixPath(home, ".openclaw", "workspace")))

    entries_mode = isinstance(agents_sec.get("entries"), dict)
    agents_entries: Optional[dict[str, Any]] = agents_sec.setdefault("entries", {}) if entries_mode else None
    agents_list: Optional[list[Any]] = agents_sec.setdefault("list", []) if not entries_mode else None

    main_proxy = user_proxy_model.get("main") if isinstance(user_proxy_model.get("main"), Mapping) else {}
    main_slot = model_slots.get("main") if isinstance(model_slots.get("main"), Mapping) else {}

    local_prov = providers.setdefault("local", {})
    local_models = local_prov.get("models")
    if not isinstance(local_models, list) or not local_models or not isinstance(local_models[0], Mapping):
        local_models = copy.deepcopy(OPENCLAW_DEFAULT_BLUEPRINT["models"]["providers"]["local"]["models"])
        local_prov["models"] = local_models

    raw_main_model = (
        str(main_proxy.get("model") or "").strip()
        or str(main_slot.get("id") or "").strip()
        or str(local_models[0].get("id") or "").strip()
        or "deepseek-v4.1-flash-1214"
    )
    raw_main_api = (
        str(main_slot.get("api_type") or "").strip()
        or str(main_proxy.get("api") or "").strip()
        or ("anthropic-messages" if ("claude" in raw_main_model.lower() or "opus" in raw_main_model.lower()) else "openai-completions")
    )
    raw_main_base = (
        str(main_proxy.get("base_url") or "").strip()
        or _slot_base_url(main_slot)
        or str(local_prov.get("baseUrl") or "").strip()
    )
    raw_main_key = str(main_proxy.get("api_key") or "").strip()
    if not raw_main_key:
        existing_lk = str(local_prov.get("apiKey") or "").strip()
        if _is_valid_non_placeholder_key(existing_lk):
            raw_main_key = existing_lk

    local_prov["api"] = raw_main_api
    local_prov.setdefault("timeoutSeconds", 300000)
    if raw_main_base:
        local_prov["baseUrl"] = _normalize_openclaw_base_url(raw_main_base)
    if raw_main_key:
        local_prov["apiKey"] = raw_main_key
    elif not _is_valid_non_placeholder_key(local_prov.get("apiKey")):
        local_prov["apiKey"] = ""

    local_models[0]["id"] = raw_main_model
    local_models[0]["name"] = raw_main_model
    local_models[0]["api"] = raw_main_api
    if main_proxy.get("max_tokens"):
        try:
            mt = int(main_proxy["max_tokens"])
            if mt > 0:
                local_models[0]["maxTokens"] = mt
        except (TypeError, ValueError):
            pass

    main_ref = f"local/{raw_main_model}"
    defaults_sec["model"] = {"primary": main_ref}
    defaults_sec["models"] = {main_ref: {}}

    def _upsert_agent(agent_name: str, *, model_ref: Optional[str] = None) -> None:
        ws_path = (
            str(PurePosixPath(home, ".openclaw", "workspace"))
            if agent_name == "main"
            else str(PurePosixPath(home, ".openclaw", f"workspace-{agent_name}"))
        )
        if entries_mode and agents_entries is not None:
            existing = dict(agents_entries.get(agent_name) or {}) if isinstance(agents_entries.get(agent_name), Mapping) else {}
            existing.setdefault("workspace", ws_path)
            existing.setdefault("agentDir", str(PurePosixPath(home, ".openclaw", "agents", agent_name, "agent")))
            if model_ref:
                existing["model"] = {"primary": model_ref}
                existing["models"] = {model_ref: {}}
            agents_entries[agent_name] = existing
        elif agents_list is not None:
            idx = next(
                (i for i, e in enumerate(agents_list) if isinstance(e, Mapping) and e.get("id") == agent_name),
                None,
            )
            existing = dict(agents_list[idx]) if idx is not None else {"id": agent_name, "name": agent_name}
            existing["id"] = agent_name
            existing.setdefault("name", agent_name)
            existing.setdefault("workspace", ws_path)
            existing.setdefault("agentDir", str(PurePosixPath(home, ".openclaw", "agents", agent_name)))
            if model_ref:
                existing["model"] = {"primary": model_ref}
                existing["models"] = {model_ref: {}}
            if idx is None:
                agents_list.append(existing)
            else:
                agents_list[idx] = existing

    # Register main agent & also mirror main_proxy provider when non-local provider is configured
    main_proxy_provider = str(main_proxy.get("provider") or "").strip()
    if main_proxy_provider and main_proxy_provider != "local" and raw_main_base and raw_main_key:
        providers[main_proxy_provider] = {
            "baseUrl": _normalize_openclaw_base_url(raw_main_base),
            "apiKey": raw_main_key,
            "api": raw_main_api,
            "timeoutSeconds": 300000,
            "models": copy.deepcopy(local_models),
        }
        _upsert_agent("main", model_ref=f"{main_proxy_provider}/{raw_main_model}")
    else:
        _upsert_agent("main", model_ref=main_ref)

    # Inject additional usable agents from user_proxy_model (e.g. evaluator) matching prepare_config._prepare_openclaw
    for agent_name, ag_cfg in user_proxy_model.items():
        if agent_name in ("user_simulator", "qc", "main") or not isinstance(ag_cfg, Mapping):
            continue
        ag_model = str(ag_cfg.get("model") or "").strip()
        ag_base = str(ag_cfg.get("base_url") or "").strip()
        ag_key = str(ag_cfg.get("api_key") or "").strip()
        ag_prov = str(ag_cfg.get("provider") or f"custom-{agent_name}").strip()
        if not (ag_model and ag_base and ag_key):
            continue
        ag_api = str(ag_cfg.get("api") or "openai-completions").strip()
        providers[ag_prov] = {
            "baseUrl": _normalize_openclaw_base_url(ag_base),
            "apiKey": ag_key,
            "api": ag_api,
            "timeoutSeconds": 300000,
            "models": [
                {
                    "id": ag_model,
                    "name": ag_model,
                    "api": ag_api,
                    "reasoning": True,
                    "input": ["text"],
                    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                    "contextWindow": 200000,
                    "maxTokens": 327680,
                    "compat": {"maxTokensField": "max_tokens"},
                }
            ],
        }
        _upsert_agent(agent_name, model_ref=f"{ag_prov}/{ag_model}")

    # Pre-register any additional agent names declared in the task config (e.g. evaluator without custom slot)
    for raw_name in (oc_agent_names or []):
        clean_name = str(raw_name or "").strip()
        if not clean_name:
            continue
        _upsert_agent(clean_name)

    if entries_mode and agents_entries is not None:
        agents_sec["ownership"] = "explicit"
        for name, e in agents_entries.items():
            if isinstance(e, dict) and not e.get("agentDir"):
                e["agentDir"] = str(PurePosixPath(home, ".openclaw", "agents", name, "agent"))
    elif agents_list is not None:
        for e in agents_list:
            if not isinstance(e, dict):
                continue
            name = str(e.get("id") or e.get("name") or "").strip()
            if name and not e.get("agentDir"):
                e["agentDir"] = str(PurePosixPath(home, ".openclaw", "agents", name))

    gw = cfg.setdefault("gateway", {})
    gw["port"] = int(gateway_port or DEFAULT_OPENCLAW_GATEWAY_PORT)
    gw.setdefault("mode", "local")
    gw.setdefault("bind", "loopback")
    gw.setdefault("controlUi", {"allowedOrigins": ["null"]})
    gw_auth = gw.setdefault("auth", {})
    gw_auth.setdefault("mode", "token")
    if not str(gw_auth.get("token") or "").strip() or str(gw_auth.get("token") or "").strip().lower() in _PLACEHOLDER_API_KEYS:
        gw_auth["token"] = "hive-chain-local-gateway-token"

    # Strip placeholder web search apiKey if left from example template
    web_search = ((cfg.get("tools") or {}).get("web") or {}).get("search")
    if isinstance(web_search, dict) and not _is_valid_non_placeholder_key(web_search.get("apiKey")):
        web_search.pop("apiKey", None)

    return cfg


def resolve_stage_timeout_seconds(
    stage_params: Optional[Mapping[str, Any]],
    *,
    max_ttl_seconds: int = DEFAULT_MAX_TTL_SECONDS,
) -> tuple[int, int]:
    """Resolve ``(stage_timeout_seconds, effective_max_ttl_seconds)`` aligned with :8087 (TEAM-294).

    Guarantees ``effective_max_ttl_seconds > stage_timeout_seconds`` (with 600s upload margin when
    within 10h ceiling) so the stage always exits & harvests artifacts before sandbox TTL expiry.
    """
    params = dict(stage_params or {})
    eff_max_ttl = max(60, min(MAX_MAX_TTL_SECONDS, int(max_ttl_seconds or DEFAULT_MAX_TTL_SECONDS)))
    raw_timeout = params.get("timeout_seconds")
    if raw_timeout not in (None, "", 0, "0"):
        timeout_sec = max(2, min(MAX_MAX_TTL_SECONDS, int(raw_timeout)))
        if eff_max_ttl < timeout_sec + MAIN_TIMEOUT_MARGIN_SECONDS:
            eff_max_ttl = min(MAX_MAX_TTL_SECONDS, timeout_sec + MAIN_TIMEOUT_MARGIN_SECONDS)
        return timeout_sec, eff_max_ttl

    # Unspecified stage timeout -> derive from sandbox max_ttl_seconds minus 600s (:8087 rule: 35400s)
    derived = max(60, eff_max_ttl - MAIN_TIMEOUT_MARGIN_SECONDS)
    return min(DEFAULT_STAGE_TIMEOUT_SECONDS, derived), eff_max_ttl


def resolve_stage_sandbox_bundle(
    ctx: Any,
    *,
    sandbox_suffix: str = "",
    dynamic_slot_keys: Optional[Mapping[str, str]] = None,
) -> ResolvedSandboxBundle:
    """Resolve effective cluster sandbox, scheme=27 blueprint, and model/proxy configs for one stage."""
    bp = copy.deepcopy(DSH_SCHEME_27_BLUEPRINT)
    params = dict(getattr(ctx, "stage_params", None) or {})
    sandbox_type = str(getattr(ctx, "sandbox_type", None) or bp["sandbox_type"]).strip().lower() or "linux"
    sandbox_config_id = getattr(ctx, "sandbox_config_id", None)
    harness_config_id = params.get("harness_config_id")
    harness_config_version_id = params.get("harness_config_version_id")
    use_db_default_harness = params.get("use_db_default_harness", True) is not False
    scheme_preset = str(params.get("scheme_preset") or "dsh_scheme_27").strip()

    sb_row, sb_yaml = _load_db_sandbox_yaml(sandbox_config_id, sandbox_type)
    harness_files = _load_db_harness_files(
        getattr(ctx, "harness_type", "dsh"),
        int(harness_config_id) if harness_config_id else None,
        int(harness_config_version_id) if harness_config_version_id else None,
        fallback_to_default=use_db_default_harness,
    )
    harness_meta = dict(harness_files.get("_meta") or {})
    harness_source = str(harness_meta.get("source") or "builtin_scheme_27")

    # Start from scheme=27 defaults, layer harness config.yaml, then sandbox_config YAML, then stage overrides
    merged_yaml: dict[str, Any] = {}
    harness_cfg_yaml = harness_files.get("config_yaml") if isinstance(harness_files.get("config_yaml"), Mapping) else {}
    if harness_cfg_yaml:
        merged_yaml.update(copy.deepcopy(dict(harness_cfg_yaml)))
    if isinstance(sb_yaml, Mapping):
        for sec in ("global", "sandbox", "sandbox_namespace", "s3"):
            if sec in sb_yaml:
                merged_yaml[sec] = copy.deepcopy(sb_yaml[sec])

    sandbox_key = (
        (sb_row or {}).get("sandbox_key")
        or merged_yaml.get("sandbox_active_key")
        or ("windows" if sandbox_type == "windows" else bp["sandbox_key"])
    )
    sb_section = ((merged_yaml.get("sandbox") or {}).get(sandbox_key) or {})
    sb_inner = sb_section.get("sandbox") or {}
    harness_sb_section = ((harness_cfg_yaml.get("sandbox") or {}).get(sandbox_key) or {}) if harness_cfg_yaml else {}
    harness_sb_inner = harness_sb_section.get("sandbox") or {}
    gl_section = merged_yaml.get("global") or {}
    s3_section = merged_yaml.get("s3") or {}

    # Controlplane URL & API key (env vars override template placeholders)
    env_cp_url = (
        str(os.environ.get("CHAIN_CONTROLPLANE_URL") or "").strip()
        or str(os.environ.get("OMNI_ENV_CONTROLPLANE_URL") or "").strip()
        or str(os.environ.get("HIVE_CONTROLPLANE_URL") or "").strip()
    )
    controlplane_url = (
        str(params.get("controlplane_base_url") or "").strip()
        or env_cp_url
        or str(gl_section.get("controlplane_base_url") or "").strip()
        or bp["default_controlplane_base_url"]
    )
    if controlplane_url == "http://local_host:30081":
        controlplane_url = env_cp_url or bp["default_controlplane_base_url"]

    controlplane_api_key = resolve_runtime_secret(
        params.get("controlplane_api_key_ref"),
        fallback_env_names=("CHAIN_CONTROLPLANE_API_KEY", "OMNI_ENV_API_KEY", "HIVE_CONTROLPLANE_API_KEY"),
    ) or str(gl_section.get("api_key") or "").strip()

    dataplane_proxy_url = (
        str(params.get("dataplane_proxy_url") or params.get("proxy_url") or "").strip()
        or str(os.environ.get("CHAIN_DATAPLANE_PROXY_URL") or "").strip()
        or str(os.environ.get("HIVE_DATAPLANE_PROXY_URL") or "").strip()
        or str(gl_section.get("proxy_url") or "").strip()
    )
    controlplane_proxy_url = (
        str(params.get("controlplane_proxy_url") or "").strip()
        or str(os.environ.get("CHAIN_CONTROLPLANE_PROXY_URL") or "").strip()
    )
    raw_no_proxy = (
        str(params.get("no_proxy") or "").strip()
        or str(os.environ.get("HIVE_CONTROLPLANE_NO_PROXY") or "").strip()
        or str(gl_section.get("no_proxy") or "").strip()
    )
    if not raw_no_proxy and controlplane_url:
        parsed_cp = urllib.parse.urlparse(controlplane_url)
        if parsed_cp.hostname:
            raw_no_proxy = parsed_cp.hostname
    no_proxy = _sanitize_no_proxy_for_sdk(raw_no_proxy)

    # Image precedence: explicit stage image_name -> sandbox_config YAML image -> explicit harness config image -> blueprint default
    sb_yaml_image = (
        str((((sb_yaml or {}).get("sandbox") or {}).get(sandbox_key) or {}).get("sandbox", {}).get("image") or "").strip()
        if isinstance(sb_yaml, Mapping)
        else ""
    )
    explicit_harness_image = (
        str(harness_sb_inner.get("image") or "").strip()
        if harness_source == "explicit"
        else ""
    )
    image = next(
        (
            str(cand).strip()
            for cand in (getattr(ctx, "image_name", None), sb_yaml_image, explicit_harness_image, bp["default_image"])
            if _is_valid_image_ref(cand)
        ),
        bp["default_image"],
    )
    sandbox_namespace = (
        str(params.get("sandbox_namespace") or "").strip()
        or str(merged_yaml.get("sandbox_namespace") or "").strip()
        or bp["sandbox_namespace"]
    )
    cluster_id = (
        str(params.get("cluster_id") or "").strip()
        or str(sb_section.get("cluster_id") or "").strip()
        or str(harness_sb_section.get("cluster_id") or "").strip()
        or bp["cluster_id"]
    )
    resources = _normalize_resources(
        params.get("resources") or sb_inner.get("resources") or harness_sb_inner.get("resources"),
        bp["resources"],
    )
    eff_harness = _canonical_sandbox_harness(getattr(ctx, "harness_type", "dsh"))
    lease_ttl = int(
        params.get("lease_ttl_seconds")
        or sb_section.get("lease_ttl_seconds")
        or harness_sb_section.get("lease_ttl_seconds")
        or bp["lease_ttl_seconds"]
    )
    explicit_ttl = params.get("ttl_seconds") or params.get("max_ttl_seconds")
    yaml_ttl = int(
        sb_section.get("max_ttl_seconds")
        or sb_section.get("max_ttl_second")
        or harness_sb_section.get("max_ttl_seconds")
        or harness_sb_section.get("max_ttl_second")
        or 0
    )
    if explicit_ttl not in (None, "", 0, "0"):
        max_ttl = max(60, min(MAX_MAX_TTL_SECONDS, int(explicit_ttl)))
    else:
        # Align with production :8087 instances.py (DEFAULT_MAX_TTL_SECOND=36000):
        # never let stale 3600s/8000s values in default-linux/harness-4 YAML silently cap long tasks.
        max_ttl = min(MAX_MAX_TTL_SECONDS, max(yaml_ttl, int(bp["max_ttl_seconds"])))
    _eff_timeout_check, max_ttl = resolve_stage_timeout_seconds(params, max_ttl_seconds=max_ttl)
    wait_timeout = int(
        params.get("wait_timeout_seconds")
        or sb_section.get("wait_timeout_seconds")
        or harness_sb_section.get("wait_timeout_seconds")
        or bp["wait_timeout_seconds"]
    )

    # Layer env: blueprint -> harness config_yaml env -> sandbox_config env -> host runtime secret env -> stage params
    merged_env = _merge_env_entries(list(bp["env"]), harness_sb_inner.get("env") or [], ())
    merged_env = _merge_env_entries(
        merged_env,
        sb_inner.get("env") or [],
        bp["runtime_secret_env_names"],
    )
    if params.get("env"):
        merged_env = _merge_env_entries(merged_env, params["env"], ())
    if eff_harness == "claude-code":
        if not any(str(item.get("name") or "") == "API_TIMEOUT_MS" for item in merged_env):
            merged_env.append({"name": "API_TIMEOUT_MS", "value": str(DEFAULT_CC_API_TIMEOUT_MS)})

    base_dsh = (
        copy.deepcopy(harness_files["dsh_settings"])
        if isinstance(harness_files.get("dsh_settings"), Mapping)
        else copy.deepcopy(bp["dsh_settings"])
    )
    base_proxy = (
        copy.deepcopy(harness_files["user_proxy_model"])
        if isinstance(harness_files.get("user_proxy_model"), Mapping)
        else copy.deepcopy(bp["user_proxy_model"])
    )
    base_cc = (
        copy.deepcopy(harness_files["cc_settings"])
        if isinstance(harness_files.get("cc_settings"), Mapping)
        else None
    )
    base_openclaw = (
        copy.deepcopy(harness_files["openclaw_settings"])
        if isinstance(harness_files.get("openclaw_settings"), Mapping)
        else None
    )
    base_agent_cfg = (
        copy.deepcopy(harness_files["agent_config"])
        if isinstance(harness_files.get("agent_config"), Mapping)
        else None
    )
    harness_task_cfg = harness_cfg_yaml.get("task") if isinstance(harness_cfg_yaml.get("task"), Mapping) else {}
    if "suffix_api_keys" in params and params.get("suffix_api_keys") is not None:
        suffix_api_keys = bool(params["suffix_api_keys"])
        suffix_explicit = True
    elif "suffix_api_keys" in harness_task_cfg and harness_task_cfg.get("suffix_api_keys") is not None:
        suffix_api_keys = bool(harness_task_cfg["suffix_api_keys"])
        suffix_explicit = True
    elif eff_harness != "dsh":
        # Align with :8087 production instances: modern non-DSH harnesses default suffix_api_keys=false
        suffix_api_keys = False
        suffix_explicit = False
    else:
        suffix_api_keys = bool(bp["task"]["suffix_api_keys"])
        suffix_explicit = False

    model_key_sources: dict[str, str] = {}
    dsh_settings, user_proxy_model = _apply_model_slots_to_dsh_and_proxy(
        dsh_settings=base_dsh,
        user_proxy_model=base_proxy,
        model_slots=dict(getattr(ctx, "model_slots", None) or {}),
        sandbox_suffix=sandbox_suffix,
        suffix_api_keys=suffix_api_keys,
        suffix_explicit=suffix_explicit,
        dynamic_slot_keys=dynamic_slot_keys,
        key_sources_out=model_key_sources,
        harness_type=eff_harness,
        base_cc_settings=base_cc,
        base_agent_config=base_agent_cfg,
    )
    # Strictly for in-sandbox loopback mock (127.0.0.1:18555 / localhost:18555 or explicit enable_in_sandbox_mock):
    # populate a non-secret loopback token on slots lacking a key so local mock runs never fail on empty headers,
    # while preserving strict Fail-Closed behavior for all real / non-loopback gateways.
    _allow_any_lb = bool(params.get("enable_in_sandbox_mock"))
    if params.get("auto_start_loopback_mock") is not False:
        for _slot_key, _src_name in (
            ("main", "main"),
            ("user_simulator", "simulator"),
            ("evaluator", "evaluator"),
            ("qc", "qc"),
        ):
            _sec = user_proxy_model.get(_slot_key)
            if (
                isinstance(_sec, dict)
                and not str(_sec.get("api_key") or "").strip()
                and _is_loopback_mock_url(_sec.get("base_url"), allow_any_loopback=_allow_any_lb) is not None
            ):
                _sec["api_key"] = "mock-loopback-sandbox-key"
                model_key_sources[_src_name] = "loopback_mock"
    cc_settings: dict[str, Any] = {}
    if eff_harness == "claude-code" or base_cc is not None:
        cc_settings = _build_cc_settings_overlay(
            base_cc_settings=base_cc,
            user_proxy_model=user_proxy_model,
            model_slots=dict(getattr(ctx, "model_slots", None) or {}),
        )
    oc_gateway_port = int(
        params.get("openclaw_gateway_port")
        or sb_section.get("openclaw_gateway_port")
        or harness_sb_section.get("openclaw_gateway_port")
        or DEFAULT_OPENCLAW_GATEWAY_PORT
    )
    oc_bash = str(
        params.get("openclaw_bash")
        or sb_section.get("openclaw_bash")
        or harness_sb_section.get("openclaw_bash")
        or DEFAULT_OPENCLAW_BASH
    ).strip() or DEFAULT_OPENCLAW_BASH
    oc_gateway_timeout = max(
        5,
        int(
            params.get("openclaw_gateway_timeout")
            or harness_task_cfg.get("openclaw_gateway_timeout")
            or DEFAULT_OPENCLAW_GATEWAY_TIMEOUT_SECONDS
        ),
    )
    oc_start_timeout = max(
        1,
        int(
            params.get("openclaw_start_timeout")
            or sb_section.get("openclaw_start_timeout")
            or harness_sb_section.get("openclaw_start_timeout")
            or DEFAULT_OPENCLAW_START_TIMEOUT_SECONDS
        ),
    )
    openclaw_settings: dict[str, Any] = {}
    raw_oc_agents = params.get("oc_agent_names")
    oc_agent_names_init = [str(a).strip() for a in raw_oc_agents if str(a).strip()] if isinstance(raw_oc_agents, list) else []
    if eff_harness == "openclaw" or base_openclaw is not None:
        openclaw_settings = _build_openclaw_settings_overlay(
            base_openclaw_settings=base_openclaw,
            user_proxy_model=user_proxy_model,
            model_slots=dict(getattr(ctx, "model_slots", None) or {}),
            gateway_port=oc_gateway_port,
            oc_agent_names=oc_agent_names_init,
        )

    # TEAM-340: Render agent config file(s) for all other 8087 harnesses (opencode, codex, pi,
    # openclaw-tui, hermes, openjiuwen, grok, jiuwenswarm-dev, jiuwenswarm-xiaoyi, jiuwenswarm, taichu).
    agent_config_files: dict[str, str] = {}
    agent_config_dirs: tuple[str, ...] = ()
    agent_config_summary: dict[str, Any] = {}
    if eff_harness not in ("dsh", "claude-code", "openclaw"):
        rendered = _render_harness_agent_configs(
            harness_type=eff_harness,
            base_agent_cfg=base_agent_cfg,
            user_proxy_model=user_proxy_model,
            model_slots=dict(getattr(ctx, "model_slots", None) or {}),
            openclaw_overlay_fn=_build_openclaw_settings_overlay,
            openclaw_gateway_port=oc_gateway_port,
            oc_agent_names=oc_agent_names_init,
        )
        if rendered is not None:
            agent_config_files = rendered.all_files()
            agent_config_dirs = rendered.mkdir_rel_dirs
            agent_config_summary = dict(rendered.summary)
            # openjiuwen normalizes anthropic -> Anthropic in user_proxy_model.json as well
            if eff_harness == "openjiuwen":
                for _ag in user_proxy_model.values():
                    if isinstance(_ag, dict) and "anthropic" in str(_ag.get("api") or "").lower():
                        _ag["api"] = "Anthropic"
    eff_main_model = str((dsh_settings.get("agent-default-model") or {}).get("model") or "")
    eff_suffix_api_keys = _should_suffix_slot_key(
        eff_main_model,
        key_source=model_key_sources.get("main", "none"),
        suffix_api_keys=suffix_api_keys,
        suffix_explicit=suffix_explicit,
    )

    eff_harness_config_id = harness_meta.get("harness_config_id")
    if eff_harness_config_id is None and harness_config_id:
        eff_harness_config_id = int(harness_config_id)
    eff_harness_version_id = harness_meta.get("harness_config_version_id")
    if eff_harness_version_id is None and harness_config_version_id:
        eff_harness_version_id = int(harness_config_version_id)

    return ResolvedSandboxBundle(
        sandbox_type=sandbox_type,
        sandbox_key=str(sandbox_key),
        sandbox_namespace=sandbox_namespace,
        cluster_id=cluster_id,
        architecture=str(sb_section.get("architecture") or bp["architecture"]),
        image=image,
        resources=resources,
        lease_ttl_seconds=lease_ttl,
        max_ttl_seconds=max_ttl,
        wait_timeout_seconds=wait_timeout,
        controlplane_base_url=controlplane_url.rstrip("/"),
        controlplane_api_key=controlplane_api_key,
        dataplane_proxy_url=dataplane_proxy_url,
        controlplane_proxy_url=controlplane_proxy_url,
        no_proxy=no_proxy,
        env=merged_env,
        s3_uploader_script=str(s3_section.get("s3_uploader_script") or bp["s3"]["s3_uploader_script"]),
        s3_download_script=str(s3_section.get("s3_download_script") or bp["s3"]["s3_download_script"]),
        s3_bucket_name=str(s3_section.get("bucket_name") or bp["s3"]["bucket_name"]),
        dsh_settings=dsh_settings,
        user_proxy_model=user_proxy_model,
        suffix_api_keys=eff_suffix_api_keys,
        scheme_preset=scheme_preset,
        sandbox_config_id=int(sb_row["id"]) if sb_row and sb_row.get("id") is not None else sandbox_config_id,
        harness_config_id=eff_harness_config_id,
        harness_config_version_id=eff_harness_version_id,
        harness_config_source=harness_source,
        harness_config_version=str(harness_meta.get("version") or ""),
        model_key_sources=model_key_sources,
        harness_type=eff_harness,
        cc_settings=cc_settings,
        openclaw_settings=openclaw_settings,
        openclaw_gateway_port=oc_gateway_port,
        openclaw_bash=oc_bash,
        openclaw_gateway_timeout=oc_gateway_timeout,
        openclaw_start_timeout=oc_start_timeout,
        agent_config_files=agent_config_files,
        agent_config_dirs=agent_config_dirs,
        agent_config_summary=agent_config_summary,
        base_agent_config=base_agent_cfg,
    )


async def resolve_stage_sandbox_bundle_async(
    ctx: Any,
    *,
    sandbox_suffix: str = "",
) -> ResolvedSandboxBundle:
    """Async variant of ``resolve_stage_sandbox_bundle`` with ``key_gen.yaml`` dynamic API key provisioning (TEAM-287).

    For each role (``main`` / ``simulator`` / ``evaluator``), when Priority 1 (explicit ``secret_ref``
    or valid non-placeholder env var) does not supply a key AND an ``invite_code`` is present on the
    model slot (or ``stage_params.model_invite_codes``), requests a real ``sk-...`` key via
    ``settings/key_gen.yaml`` and caches it strictly in process memory for the batch lifecycle.
    """
    model_slots = dict(getattr(ctx, "model_slots", None) or {})
    stage_params = dict(getattr(ctx, "stage_params", None) or {})
    batch_id = str(getattr(ctx, "batch_id", "") or "")

    # Pre-resolve non-dynamic base URLs for fallback if a slot sets invite_code without explicit base_url
    prelim_bundle = resolve_stage_sandbox_bundle(ctx, sandbox_suffix=sandbox_suffix)
    prelim_summary = prelim_bundle.sanitized_summary()

    role_specs: tuple[tuple[str, Mapping[str, Any], tuple[str, ...], str], ...] = (
        (
            "main",
            model_slots.get("main") if isinstance(model_slots.get("main"), Mapping) else {},
            ("CUSTOM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"),
            str(prelim_summary.get("model_base_url") or prelim_summary.get("agent_config_base_url") or ""),
        ),
        (
            "simulator",
            (
                model_slots.get("simulator")
                if isinstance(model_slots.get("simulator"), Mapping)
                else (model_slots.get("user") if isinstance(model_slots.get("user"), Mapping) else {})
            ),
            ("SIMULATOR_OPENAI_API_KEY", "USER_SIMULATOR_API_KEY"),
            str(prelim_summary.get("simulator_base_url") or ""),
        ),
        (
            "evaluator",
            model_slots.get("evaluator") if isinstance(model_slots.get("evaluator"), Mapping) else {},
            ("EVALUATOR_API_KEY",),
            str(prelim_summary.get("evaluator_base_url") or ""),
        ),
        (
            "qc",
            model_slots.get("qc") if isinstance(model_slots.get("qc"), Mapping) else {},
            ("QC_MODEL_API_KEY", "INLINE_QC_API_KEY", "LLM_API_KEY"),
            str(prelim_summary.get("qc_base_url") or prelim_summary.get("model_base_url") or ""),
        ),
    )

    dynamic_slot_keys: dict[str, str] = {}
    for role, slot, fallback_envs, fallback_url in role_specs:
        # Only request dynamic key if the slot itself is configured (has invite_code, base_url/url, or id)
        invite_code = _slot_invite_code(slot, stage_params, role)
        if not invite_code:
            continue
        slot_url = _slot_base_url(slot)
        slot_id = str(slot.get("id") or "").strip() if isinstance(slot, Mapping) else ""
        # For optional evaluator/simulator/qc, skip key_gen when neither id nor url nor slot-level invite_code is set
        if role in ("evaluator", "simulator", "qc") and not (slot_id or slot_url or (isinstance(slot, Mapping) and str(slot.get("invite_code") or "").strip())):
            continue

        secret_ref = str(slot.get("secret_ref") or "").strip() if isinstance(slot, Mapping) else ""
        env_key = resolve_runtime_secret(secret_ref, fallback_env_names=fallback_envs)
        if _is_valid_non_placeholder_key(env_key):
            # Priority 1 explicit secret_ref / valid env var wins over dynamic key_gen
            continue

        eff_url = slot_url or fallback_url
        minted = await resolve_or_request_batch_api_key(
            batch_id=batch_id,
            base_url=eff_url,
            invite_code=invite_code,
            role=role,
        )
        dynamic_slot_keys[role] = minted

    if not dynamic_slot_keys:
        return prelim_bundle
    return resolve_stage_sandbox_bundle(
        ctx,
        sandbox_suffix=sandbox_suffix,
        dynamic_slot_keys=dynamic_slot_keys,
    )


# ---------------------------------------------------------------------------
# Shared refcounted pure-stdlib HTTP->SOCKS5 bridge (for socks5:// proxies
# when httpx[socks] / socksio is not installed in the deployment venv).
# Shares ONE dp_proxy.ProxyServer (request_queue_size=2048) per (host, port)
# across all concurrent sandboxes to avoid 128x port/thread/exec_module churn.
# ---------------------------------------------------------------------------
_SOCKS_BRIDGE_POOL_LOCK = threading.RLock()
_CACHED_DP_PROXY_MOD: Any = None
_SHARED_SOCKS_BRIDGES: dict[tuple[str, int], list[Any]] = {}  # key -> [bridge, refcount]


def _load_dp_proxy_module() -> Any:
    global _CACHED_DP_PROXY_MOD
    with _SOCKS_BRIDGE_POOL_LOCK:
        if _CACHED_DP_PROXY_MOD is not None:
            return _CACHED_DP_PROXY_MOD
        hive_scripts = Path(settings.HIVE_ROOT).resolve() / "scripts"
        if not (hive_scripts / "dp_proxy.py").is_file():
            hive_scripts = Path(__file__).resolve().parents[3] / "scripts"
        import importlib.util

        spec = importlib.util.spec_from_file_location("_chain_dp_proxy", hive_scripts / "dp_proxy.py")
        if spec is None or spec.loader is None:
            raise HiveSandboxError("无法加载 scripts/dp_proxy.py 桥接 SOCKS5 代理", error_code="DATAPLANE_PROXY_ERROR")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        # Suppress verbose per-request "[dp_proxy] OPEN ..." log spam under 128-way concurrent polling
        if hasattr(mod, "log"):
            mod.log = lambda _msg: None
        _CACHED_DP_PROXY_MOD = mod
        return mod


class _EphemeralSocksHttpBridge:
    """Starts an in-process dp_proxy.ProxyServer bound to 127.0.0.1:0 forwarding to SOCKS5."""

    def __init__(self, socks_host: str, socks_port: int) -> None:
        self._socks = (socks_host, socks_port)
        self._server: Any = None
        self._thread: Optional[threading.Thread] = None
        self.http_proxy_url: str = ""

    def is_alive(self) -> bool:
        return self._server is not None and self._thread is not None and self._thread.is_alive()

    def start(self) -> str:
        mod = _load_dp_proxy_module()
        self._server = mod.ProxyServer(("127.0.0.1", 0), {}, self._socks)
        bound_port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name=f"chain-socks-bridge-{self._socks[1]}",
            daemon=True,
        )
        self._thread.start()
        self.http_proxy_url = f"http://127.0.0.1:{bound_port}"
        return self.http_proxy_url

    def stop(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass


def _acquire_shared_socks_bridge(socks_host: str, socks_port: int) -> _EphemeralSocksHttpBridge:
    key = (socks_host, int(socks_port))
    with _SOCKS_BRIDGE_POOL_LOCK:
        entry = _SHARED_SOCKS_BRIDGES.get(key)
        if entry is not None and entry[0].is_alive():
            entry[1] += 1
            return entry[0]
        bridge = _EphemeralSocksHttpBridge(key[0], key[1])
        bridge.start()
        _SHARED_SOCKS_BRIDGES[key] = [bridge, 1]
        return bridge


def _release_shared_socks_bridge(
    socks_host: str,
    socks_port: int,
    bridge: _EphemeralSocksHttpBridge,
) -> Optional[_EphemeralSocksHttpBridge]:
    """Decrement shared bridge refcount; return bridge to stop ONLY when the last client releases it."""
    key = (socks_host, int(socks_port))
    with _SOCKS_BRIDGE_POOL_LOCK:
        entry = _SHARED_SOCKS_BRIDGES.get(key)
        if entry is None or entry[0] is not bridge:
            return None
        entry[1] -= 1
        if entry[1] <= 0:
            _SHARED_SOCKS_BRIDGES.pop(key, None)
            return bridge
        return None


_SIGNED_ROUTE_HEADER = "X-Sandbox-Signed-Route"
_PLANE_ID_HEADER = "X-Omni-Plane-Id"
_TRANSIENT_DP_STATUSES = frozenset({502, 503, 504})
_EXEC_RETRYABLE_STATUSES = frozenset({502, 503})
_PRECONNECT_RETRY_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ProxyError,
    httpx.PoolTimeout,
)
_ROUTE_REFRESH_STATUSES = frozenset({401, 403})
_NO_KEEPALIVE_LIMITS = httpx.Limits(max_connections=256, max_keepalive_connections=0, keepalive_expiry=0.0)


def _quote_remote_file_path(remote_path: str) -> str:
    return urllib.parse.quote(str(remote_path), safe="/")


# ---------------------------------------------------------------------------
# Transport 1: Pure-httpx Omni-Env Cluster Sandbox Client
# ---------------------------------------------------------------------------
class HttpOmniEnvClient:
    """Direct HTTP client for Omni-Env controlplane & dataplane (zero private SDK wheel needed)."""

    def __init__(self, bundle: ResolvedSandboxBundle) -> None:
        self.bundle = bundle
        self.sandbox_id: str = ""
        self.cluster_ingress_addr: str = ""
        self._signed_route: str = ""
        self._route_headers: dict[str, str] = {}
        self._plane_id: str = ""
        self._partition_id: Optional[int] = None
        self._shard_hint: str = ""
        self._supports_native_files: Optional[bool] = None
        self._created: bool = False
        self._closed: bool = False
        self._socks_bridges: dict[tuple[str, int], _EphemeralSocksHttpBridge] = {}
        self._cp_client: Optional[httpx.AsyncClient] = None
        self._dp_client: Optional[httpx.AsyncClient] = None
        self._lease_task: Optional[asyncio.Task[Any]] = None

    def _cp_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.bundle.controlplane_api_key:
            headers["X-API-Key"] = self.bundle.controlplane_api_key
        return headers

    def _cp_routing_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._plane_id:
            headers[_PLANE_ID_HEADER] = self._plane_id
        if self._partition_id is not None:
            headers["X-Partition-Id"] = str(int(self._partition_id))
        if self._shard_hint:
            headers["X-Shard-Hint"] = self._shard_hint
        return headers

    def _dp_headers(self, extra: Optional[Mapping[str, str]] = None) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "Connection": "close",
            **self._route_headers,
        }
        if self._signed_route:
            headers[_SIGNED_ROUTE_HEADER] = self._signed_route
        if extra:
            headers.update({str(k): str(v) for k, v in extra.items()})
        return headers

    def _resolve_http_proxy(self, raw_proxy_url: str, *, err_code: str = "DATAPLANE_PROXY_INVALID") -> str:
        proxy_url = str(raw_proxy_url or "").strip()
        if not proxy_url:
            return ""
        if proxy_url.lower().startswith(("socks5://", "socks5h://")):
            parsed = urllib.parse.urlparse(proxy_url)
            if not parsed.hostname or not parsed.port:
                raise HiveSandboxError(f"无效的 SOCKS5 代理地址: {proxy_url!r}", error_code=err_code)
            key = (parsed.hostname, int(parsed.port))
            bridge = self._socks_bridges.get(key)
            if bridge is None or not bridge.is_alive():
                bridge = _acquire_shared_socks_bridge(key[0], key[1])
                self._socks_bridges[key] = bridge
            return bridge.http_proxy_url
        return proxy_url

    def _ensure_cp_client(self) -> httpx.AsyncClient:
        if self._cp_client is None:
            proxy_url = self._resolve_http_proxy(
                self.bundle.controlplane_proxy_url, err_code="CONTROLPLANE_PROXY_INVALID"
            )
            kwargs: dict[str, Any] = {
                "base_url": self.bundle.controlplane_base_url,
                "headers": self._cp_headers(),
                "timeout": httpx.Timeout(60.0, connect=15.0),
                "trust_env": False,
                "limits": _NO_KEEPALIVE_LIMITS,
            }
            if proxy_url:
                kwargs["proxy"] = proxy_url
            self._cp_client = httpx.AsyncClient(**kwargs)
        return self._cp_client

    def _ensure_dp_client(self) -> httpx.AsyncClient:
        if self._dp_client is None:
            proxy_url = self._resolve_http_proxy(
                self.bundle.dataplane_proxy_url, err_code="DATAPLANE_PROXY_INVALID"
            )
            kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(600.0, connect=15.0),
                "trust_env": False,
                "limits": _NO_KEEPALIVE_LIMITS,
            }
            if proxy_url:
                kwargs["proxy"] = proxy_url
            self._dp_client = httpx.AsyncClient(**kwargs)
        return self._dp_client

    def _ingest_controlplane_metadata(self, doc: Mapping[str, Any]) -> None:
        sb = doc.get("sandbox") if isinstance(doc.get("sandbox"), Mapping) else {}
        rc = doc.get("request_context") if isinstance(doc.get("request_context"), Mapping) else {}
        plane_id = str(doc.get("plane_id") or sb.get("plane_id") or rc.get("plane_id") or "").strip()
        if plane_id:
            self._plane_id = plane_id
        part_id = sb.get("partition_id")
        if part_id is None and isinstance(doc.get("routing_owner"), Mapping):
            part_id = doc["routing_owner"].get("partition_id")
        if part_id is not None:
            try:
                self._partition_id = int(part_id)
            except (TypeError, ValueError):
                pass
        shard = str(rc.get("shard_hint") or doc.get("shard_hint") or "").strip()
        if shard:
            self._shard_hint = shard

    def _ingest_route(self, route_doc: Mapping[str, Any]) -> bool:
        route_inner = route_doc.get("route") or route_doc.get("data") or route_doc
        if not isinstance(route_inner, Mapping):
            return False
        ingress = str(
            route_inner.get("cluster_ingress_addr")
            or route_inner.get("ingress_addr")
            or route_inner.get("dataplane_url")
            or ""
        ).strip()
        if not ingress:
            return False
        self.cluster_ingress_addr = ingress.rstrip("/")
        signed = str(
            route_inner.get("signed_route_payload")
            or route_inner.get("signed_route")
            or ""
        ).strip()
        if signed:
            self._signed_route = signed
        if isinstance(route_inner.get("headers"), Mapping):
            self._route_headers = {str(k): str(v) for k, v in route_inner["headers"].items()}
        return True

    async def _refresh_route(self) -> bool:
        if not self.sandbox_id or self._cp_client is None:
            return False
        try:
            r = await self._cp_client.post(
                f"/api/v1/sandboxes/{self.sandbox_id}/route/refresh",
                json={},
                headers=self._cp_routing_headers(),
                timeout=20.0,
            )
            if r.status_code == 200 and r.content:
                if self._ingest_route(r.json()):
                    return True
        except Exception:
            pass
        try:
            r2 = await self._cp_client.get(
                f"/api/v1/sandboxes/{self.sandbox_id}/route",
                headers=self._cp_routing_headers(),
                timeout=20.0,
            )
            if r2.status_code == 200 and r2.content:
                return self._ingest_route(r2.json())
        except Exception:
            pass
        return False

    async def _lease_renew_loop(self, interval_seconds: float) -> None:
        while not self._closed:
            try:
                await asyncio.sleep(interval_seconds)
                if self._closed or not self.sandbox_id or self._cp_client is None:
                    return
                await self._cp_client.post(
                    "/api/v1/sandboxes/lease/renew",
                    json={"items": [{"sandbox_id": self.sandbox_id}]},
                    headers=self._cp_routing_headers(),
                    timeout=15.0,
                )
            except asyncio.CancelledError:
                return
            except Exception:
                continue

    @staticmethod
    def _build_create_payload(bundle: ResolvedSandboxBundle, sandbox_id: str) -> dict[str, Any]:
        required_runtime = "windows" if bundle.sandbox_type == "windows" else "k8s"
        resources_block = {
            "requests": {
                "cpu": bundle.resources["cpu_request"],
                "memory": bundle.resources["memory_request"],
            },
            "limits": {
                "cpu": bundle.resources["cpu_limit"],
                "memory": bundle.resources["memory_limit"],
            },
        }
        payload: dict[str, Any] = {
            "sandbox_id": sandbox_id,
            "instance_id": sandbox_id,
            "required_runtime": required_runtime,
            "required_architecture": bundle.architecture,
            "sandbox_image": bundle.image,
            "ttl_seconds": int(bundle.lease_ttl_seconds),
            "lease_ttl_seconds": int(bundle.lease_ttl_seconds),
            "max_ttl_seconds": int(bundle.max_ttl_seconds),
            "wait_timeout_seconds": int(bundle.wait_timeout_seconds),
            "env": bundle.env,
            "resources": resources_block,
            "sandbox_namespace": bundle.sandbox_namespace,
        }
        if bundle.cluster_id:
            payload["cluster_id"] = bundle.cluster_id
        return payload

    async def create_and_wait_ready(self, bundle: ResolvedSandboxBundle, *, sandbox_id: str) -> str:
        cp = self._ensure_cp_client()
        payload = self._build_create_payload(bundle, sandbox_id)

        resp: Optional[httpx.Response] = None
        for create_attempt in range(3):
            try:
                resp = await cp.post(
                    "/api/v1/sandboxes",
                    json=payload,
                    headers={"X-Sandbox-Id": sandbox_id},
                )
            except _PRECONNECT_RETRY_ERRORS as exc:
                if create_attempt < 2:
                    await asyncio.sleep((0.5 * (create_attempt + 1)) * random.uniform(0.8, 1.3))
                    continue
                raise HiveSandboxError(
                    f"无法连接 Omni-Env 控制面 {bundle.controlplane_base_url}: {type(exc).__name__}: {exc}",
                    error_code="CONTROLPLANE_UNREACHABLE",
                ) from exc
            except httpx.HTTPError as exc:
                raise HiveSandboxError(
                    f"无法连接 Omni-Env 控制面 {bundle.controlplane_base_url}: {type(exc).__name__}: {exc}",
                    error_code="CONTROLPLANE_UNREACHABLE",
                ) from exc

            if resp.status_code in _EXEC_RETRYABLE_STATUSES and create_attempt < 2:
                await asyncio.sleep((0.6 * (create_attempt + 1)) * random.uniform(0.8, 1.3))
                continue
            break

        assert resp is not None

        if resp.status_code not in (200, 201, 202):
            raise HiveSandboxError(
                f"Omni-Env 控制面建箱失败 (HTTP {resp.status_code}): {resp.text[:400]}",
                error_code="SANDBOX_CREATE_FAILED",
            )
        doc = resp.json() if resp.content else {}
        sb_obj = doc.get("sandbox") or doc.get("data") or doc
        self.sandbox_id = str(sb_obj.get("sandbox_id") or sb_obj.get("instance_id") or sb_obj.get("id") or sandbox_id)
        self._created = True
        self._ingest_controlplane_metadata(doc)
        if isinstance(doc.get("route"), Mapping):
            self._ingest_route(doc)

        wait_limit = min(
            float(bundle.wait_timeout_seconds or _DEFAULT_CONTROLPLANE_WAIT_TIMEOUT),
            float(os.environ.get("CHAIN_SANDBOX_WAIT_TIMEOUT") or _DEFAULT_CONTROLPLANE_WAIT_TIMEOUT),
        )
        deadline = time.monotonic() + max(5.0, wait_limit)
        last_status = str(sb_obj.get("status") or "").lower()

        # 1) Call Omni-Env controlplane /wait-ready first (transitions pending -> running & returns signed route)
        if last_status != "running" or not self.cluster_ingress_addr:
            try:
                remaining = max(5.0, deadline - time.monotonic())
                wr = await cp.get(
                    f"/api/v1/sandboxes/{self.sandbox_id}/wait-ready",
                    params={"timeout_seconds": round(remaining, 1)},
                    headers=self._cp_routing_headers(),
                    timeout=httpx.Timeout(remaining + 20.0, connect=15.0),
                )
                if wr.status_code == 200 and wr.content:
                    wdoc = wr.json()
                    self._ingest_controlplane_metadata(wdoc)
                    self._ingest_route(wdoc)
                    wsb = wdoc.get("sandbox") or wdoc.get("data") or {}
                    if isinstance(wsb, Mapping) and wsb.get("status"):
                        last_status = str(wsb.get("status")).lower()
                    elif self.cluster_ingress_addr:
                        last_status = "running"
                elif wr.status_code not in (404, 405, 408, 501):
                    # Non-fallback error; let poll loop inspect status / diagnostic if still alive
                    pass
            except httpx.HTTPError:
                pass

        # 2) Fallback poll GET /api/v1/sandboxes/{id} until running (supports mock / legacy servers)
        while last_status != "running":
            if last_status in _TERMINAL_SANDBOX_STATUSES:
                raise HiveSandboxError(
                    f"沙箱 {self.sandbox_id} 进入异常终态 status={last_status}",
                    error_code="SANDBOX_LAUNCH_FAILED",
                )
            if time.monotonic() >= deadline:
                raise HiveSandboxError(
                    f"等待沙箱 {self.sandbox_id} 就绪超时 ({wait_limit:.0f}s, last_status={last_status or 'unknown'})",
                    error_code="SANDBOX_READY_TIMEOUT",
                )
            await asyncio.sleep(1.0)
            st_resp = await cp.get(
                f"/api/v1/sandboxes/{self.sandbox_id}",
                headers=self._cp_routing_headers(),
            )
            if st_resp.status_code == 200 and st_resp.content:
                st_doc = st_resp.json()
                self._ingest_controlplane_metadata(st_doc)
                if isinstance(st_doc.get("route"), Mapping):
                    self._ingest_route(st_doc)
                sb_info = st_doc.get("sandbox") or st_doc.get("data") or st_doc
                last_status = str(sb_info.get("status") or "").lower()

        # 3) Fetch dataplane route + signed_route_payload if not already populated
        if not self.cluster_ingress_addr:
            for attempt_idx in range(3):
                r_resp = await cp.get(
                    f"/api/v1/sandboxes/{self.sandbox_id}/route",
                    headers=self._cp_routing_headers(),
                )
                if r_resp.status_code == 200 and r_resp.content:
                    if self._ingest_route(r_resp.json()):
                        break
                if attempt_idx == 0:
                    await self._refresh_route()
                await asyncio.sleep(1.0)

        if not self.cluster_ingress_addr:
            raise HiveSandboxError(
                f"沙箱 {self.sandbox_id} 未返回有效数据面路由 cluster_ingress_addr",
                error_code="SANDBOX_ROUTE_MISSING",
            )

        # 4) Probe per-sandbox dataplane /healthz WITH X-Sandbox-Signed-Route
        dp = self._ensure_dp_client()
        probe_limit = float(os.environ.get("CHAIN_DATAPLANE_PROBE_TIMEOUT") or _DEFAULT_DATAPLANE_PROBE_TIMEOUT)
        probe_deadline = time.monotonic() + max(3.0, probe_limit)
        last_probe_err = ""
        refreshed_on_probe = False
        while True:
            try:
                hp = await dp.get(
                    f"{self.cluster_ingress_addr}/healthz",
                    headers=self._dp_headers(),
                    timeout=5.0,
                )
                if hp.status_code == 200:
                    # Start lightweight lease renewal task so long-running tasks don't lose their sandbox
                    lease_ttl = int(bundle.lease_ttl_seconds or 0)
                    if lease_ttl >= 60 and self._lease_task is None:
                        self._lease_task = asyncio.create_task(
                            self._lease_renew_loop(max(30.0, lease_ttl * 0.5))
                        )
                    return self.sandbox_id
                if hp.status_code in _ROUTE_REFRESH_STATUSES and not refreshed_on_probe:
                    refreshed_on_probe = True
                    await self._refresh_route()
                last_probe_err = f"HTTP {hp.status_code}"
            except httpx.HTTPError as exc:
                last_probe_err = f"{type(exc).__name__}: {exc}"
            if time.monotonic() >= probe_deadline:
                raise HiveSandboxError(
                    f"沙箱 {self.sandbox_id} 控制面已 running，但数据面 {self.cluster_ingress_addr}/healthz 不可达 "
                    f"({last_probe_err})；请确认数据面内网直连或配置 HIVE_DATAPLANE_PROXY_URL",
                    error_code="DATAPLANE_UNREACHABLE",
                )
            await asyncio.sleep(1.0)

    async def exec_command(
        self,
        command: list[str],
        *,
        timeout: int = 300,
        cwd: str = "",
        env: Optional[Mapping[str, str]] = None,
        idempotent: bool = False,
    ) -> SandboxExecOutcome:
        """Execute a command via Omni-Env dataplane.

        SAFETY INVARIANT (TEAM-294):
        NEVER retry non-idempotent commands after ``httpx.ReadTimeout``, ``HTTP 504``, or
        post-send read/protocol failures — the command is likely still executing inside the
        sandbox and blind re-execution would corrupt files/isolation state. Only pre-connect
        transient failures (``ConnectError`` / ``ConnectTimeout`` / ``ProxyError`` / ``PoolTimeout``)
        and ``502``/``503`` (plus ``401``/``403`` signed-route refresh) are retried.
        """
        if not self.cluster_ingress_addr:
            raise HiveSandboxError("沙箱数据面路由未初始化", error_code="DATAPLANE_NOT_READY")
        dp = self._ensure_dp_client()

        # Primary Omni-Env v1 schema: POST /api/v1/exec {"args": {"argv": [...], "mode": "direct", ...}}
        v1_args: dict[str, Any] = {
            "argv": [str(c) for c in command],
            "mode": "direct",
            "timeout_seconds": int(timeout),
        }
        if cwd:
            v1_args["cwd"] = cwd
        if env:
            v1_args["env"] = {str(k): str(v) for k, v in env.items()}

        legacy_body: dict[str, Any] = {
            "sandbox_id": self.sandbox_id,
            "command": list(command),
            "timeout": int(timeout),
            "timeout_seconds": int(timeout),
            "mode": "direct",
        }
        if cwd:
            legacy_body["cwd"] = cwd
        if env:
            legacy_body["env"] = {str(k): str(v) for k, v in env.items()}

        last_err = ""
        for path, req_body in (
            ("/api/v1/exec", {"args": v1_args}),
            ("/exec", legacy_body),
            ("/extend", {"cmd_name": "exec_command", "args": v1_args}),
        ):
            refreshed = False
            for retry_idx in range(3):
                try:
                    resp = await dp.post(
                        f"{self.cluster_ingress_addr}{path}",
                        json=req_body,
                        headers=self._dp_headers({"Content-Type": "application/json"}),
                        timeout=float(timeout) + 30.0,
                    )
                except httpx.ReadTimeout as exc:
                    # P0 FIX (TEAM-294): NEVER blindly re-execute on ReadTimeout!
                    raise HiveSandboxError(
                        f"沙箱数据面执行命令读超时 ({self.cluster_ingress_addr}{path}, timeout={timeout}s，"
                        f"已禁止重执行以防覆写沙箱现场): {exc}",
                        error_code="STAGE_EXEC_TIMEOUT",
                    ) from exc
                except _PRECONNECT_RETRY_ERRORS as exc:
                    if retry_idx < 2:
                        await asyncio.sleep(0.5 * (retry_idx + 1))
                        continue
                    raise HiveSandboxError(
                        f"沙箱数据面连接失败 ({self.cluster_ingress_addr}{path}): {type(exc).__name__}: {exc}",
                        error_code="DATAPLANE_EXEC_FAILED",
                    ) from exc
                except httpx.HTTPError as exc:
                    if idempotent and retry_idx < 2:
                        await asyncio.sleep(0.5 * (retry_idx + 1))
                        continue
                    raise HiveSandboxError(
                        f"沙箱数据面执行命令失败 ({self.cluster_ingress_addr}{path}): {type(exc).__name__}: {exc}",
                        error_code="DATAPLANE_EXEC_FAILED",
                    ) from exc

                if resp.status_code in _ROUTE_REFRESH_STATUSES and not refreshed and await self._refresh_route():
                    refreshed = True
                    continue
                if resp.status_code == 504:
                    if idempotent and retry_idx < 2:
                        await asyncio.sleep(0.5 * (retry_idx + 1))
                        continue
                    raise HiveSandboxError(
                        f"沙箱数据面 exec 网关超时 HTTP 504 ({self.cluster_ingress_addr}{path}，"
                        f"已禁止重执行以防覆写沙箱现场): {resp.text[:300]}",
                        error_code="STAGE_EXEC_TIMEOUT",
                    )
                if resp.status_code in _EXEC_RETRYABLE_STATUSES and retry_idx < 2:
                    await asyncio.sleep(0.5 * (retry_idx + 1))
                    continue
                if resp.status_code in (404, 405):
                    last_err = f"{path} -> HTTP {resp.status_code}"
                    break
                if resp.status_code >= 400:
                    raise HiveSandboxError(
                        f"沙箱数据面 exec 返回异常 HTTP {resp.status_code}: {resp.text[:400]}",
                        error_code="DATAPLANE_EXEC_HTTP_ERROR",
                    )
                doc = resp.json() if resp.content else {}
                inner = doc.get("response") if isinstance(doc.get("response"), Mapping) else (
                    doc.get("data") if isinstance(doc.get("data"), Mapping) else doc
                )
                exit_code = inner.get("exit_code")
                if exit_code is None:
                    exit_code = 0 if int(doc.get("code", 200)) == 200 else 1
                return SandboxExecOutcome(
                    exit_code=int(exit_code),
                    stdout=str(inner.get("stdout") or ""),
                    stderr=str(inner.get("stderr") or ""),
                )
        raise HiveSandboxError(
            f"沙箱数据面未匹配可用 exec 端点 ({last_err})",
            error_code="DATAPLANE_EXEC_UNSUPPORTED",
        )

    async def upload_file(self, local_path: str | Path, remote_path: str) -> None:
        lp = Path(local_path)
        if not lp.is_file():
            raise HiveSandboxError(f"待上传文件不存在: {lp}", error_code="UPLOAD_LOCAL_MISSING")
        dp = self._ensure_dp_client()
        raw_bytes = lp.read_bytes()

        # 1) Primary Omni-Env native streaming upload: POST /api/v1/files/<quoted_remote_path>
        files_url = f"{self.cluster_ingress_addr}/api/v1/files/{_quote_remote_file_path(remote_path)}"
        refreshed = False
        for retry_idx in range(3):
            try:
                resp = await dp.post(
                    files_url,
                    content=raw_bytes,
                    headers=self._dp_headers({
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(len(raw_bytes)),
                    }),
                    timeout=180.0,
                )
                if resp.status_code in (200, 201):
                    self._supports_native_files = True
                    return
                if resp.status_code in _ROUTE_REFRESH_STATUSES and not refreshed and await self._refresh_route():
                    refreshed = True
                    continue
                if resp.status_code in _TRANSIENT_DP_STATUSES and retry_idx < 2:
                    await asyncio.sleep(0.5 * (retry_idx + 1))
                    continue
                if resp.status_code in (404, 405):
                    break
                raise HiveSandboxError(
                    f"沙箱文件上传失败 (HTTP {resp.status_code}): {resp.text[:300]}",
                    error_code="DATAPLANE_UPLOAD_FAILED",
                )
            except httpx.HTTPError:
                if retry_idx < 2:
                    await asyncio.sleep(0.5 * (retry_idx + 1))
                    continue
                break

        # 2) Secondary legacy multipart /upload endpoint
        try:
            resp = await dp.post(
                f"{self.cluster_ingress_addr}/upload",
                data={"remote_path": remote_path, "sandbox_id": self.sandbox_id},
                files={"file": (lp.name, raw_bytes, "application/octet-stream")},
                headers=self._dp_headers(),
                timeout=120.0,
            )
            if resp.status_code in (200, 201):
                return
            if resp.status_code not in (404, 405):
                raise HiveSandboxError(
                    f"沙箱文件上传失败 (HTTP {resp.status_code}): {resp.text[:300]}",
                    error_code="DATAPLANE_UPLOAD_FAILED",
                )
        except httpx.HTTPError:
            pass

        # 3) Fallback: chunked base64 write via exec_command (zero dependency on /files schema)
        parent = str(PurePosixPath(remote_path).parent)
        init_res = await self.exec_command(
            ["/bin/bash", "-c", f"mkdir -p {shlex.quote(parent)} && : > {shlex.quote(remote_path)}"],
            timeout=30,
        )
        if init_res.exit_code != 0:
            raise HiveSandboxError(
                f"沙箱创建上传目录失败 {remote_path}: {init_res.stderr[:300]}",
                error_code="DATAPLANE_UPLOAD_FAILED",
            )
        chunk_size = 48 * 1024
        for offset in range(0, len(raw_bytes), chunk_size):
            b64 = base64.b64encode(raw_bytes[offset : offset + chunk_size]).decode("ascii")
            py_cmd = (
                "import base64; "
                f"open({remote_path!r}, 'ab').write(base64.b64decode({b64!r}))"
            )
            res = await self.exec_command(["python3", "-c", py_cmd], timeout=60)
            if res.exit_code != 0:
                raise HiveSandboxError(
                    f"沙箱分片写入文件失败 {remote_path}: {res.stderr[:300]}",
                    error_code="DATAPLANE_UPLOAD_FAILED",
                )

    async def download_file(self, remote_path: str, local_path: str | Path) -> bool:
        """Download a file from sandbox via Omni-Env native stream endpoint, with base64 fallback."""
        lp = Path(local_path)
        dp = self._ensure_dp_client()

        # 1) Primary Omni-Env native streaming download: GET /api/v1/files/<path>?operation=download_stream
        if self._supports_native_files is not False:
            dl_url = f"{self.cluster_ingress_addr}/api/v1/files/{_quote_remote_file_path(remote_path)}?operation=download_stream"
            refreshed = False
            for retry_idx in range(2):
                try:
                    async with dp.stream("GET", dl_url, headers=self._dp_headers(), timeout=180.0) as resp:
                        if resp.status_code == 200:
                            self._supports_native_files = True
                            lp.parent.mkdir(parents=True, exist_ok=True)
                            with lp.open("wb") as fp:
                                async for chunk in resp.aiter_bytes(64 * 1024):
                                    fp.write(chunk)
                            return True
                        body_bytes = await resp.aread()
                        if resp.status_code in _ROUTE_REFRESH_STATUSES and not refreshed and await self._refresh_route():
                            refreshed = True
                            continue
                        if resp.status_code in _TRANSIENT_DP_STATUSES and retry_idx < 1:
                            await asyncio.sleep(0.5)
                            continue
                        if resp.status_code == 404:
                            if self._supports_native_files is True:
                                return False
                            body_low = body_bytes.decode("utf-8", errors="replace").lower()
                            if "no such file" in body_low or "file_not_found" in body_low or "does not exist" in body_low:
                                self._supports_native_files = True
                                return False
                            # Unknown 404 (e.g. legacy mock server without /api/v1/files): try base64 fallback
                            self._supports_native_files = False
                            break
                        if resp.status_code == 405:
                            self._supports_native_files = False
                            break
                        return False
                except httpx.HTTPError:
                    if retry_idx < 1:
                        await asyncio.sleep(0.5)
                        continue
                    break

        # 2) Fallback: chunked base64 read via exec_command (matches sandbox_log_tap.py pattern)
        lp.parent.mkdir(parents=True, exist_ok=True)
        chunks: list[bytes] = []
        offset = 0
        while True:
            py_code = (
                "import base64,os;"
                f"p={remote_path!r};o={offset};lim={_REMOTE_CHUNK_BYTES};"
                "ex=os.path.isfile(p);"
                "sz=os.path.getsize(p) if ex else 0;"
                "f=open(p,'rb') if ex else None;"
                "f.seek(o) if f else None;"
                "d=f.read(lim) if f else b'';"
                "f.close() if f else None;"
                f"print({_REMOTE_PROBE_MARKER!r}+str(int(ex))+':'+str(sz)+':'+base64.b64encode(d).decode('ascii'))"
            )
            res = await self.exec_command(["python3", "-c", py_code], timeout=60)
            if res.exit_code != 0:
                return False
            marker_val = None
            for line in (res.stdout or "").splitlines():
                pos = line.find(_REMOTE_PROBE_MARKER)
                if pos >= 0:
                    marker_val = line[pos + len(_REMOTE_PROBE_MARKER) :].strip()
            if marker_val is None:
                return False
            ex_s, sz_s, b64 = marker_val.split(":", 2)
            if not int(ex_s):
                return False
            total_size = int(sz_s)
            data = base64.b64decode(b64) if b64 else b""
            chunks.append(data)
            offset += len(data)
            if offset >= total_size or not data:
                break
        lp.write_bytes(b"".join(chunks))
        return True

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._lease_task is not None:
            self._lease_task.cancel()
            try:
                await self._lease_task
            except BaseException:
                pass
            self._lease_task = None
        try:
            if self._created and self.sandbox_id and self._cp_client is not None:
                for attempt_idx in range(3):
                    try:
                        resp = await self._cp_client.post(
                            f"/api/v1/sandboxes/{self.sandbox_id}/close",
                            json={},
                            headers=self._cp_routing_headers(),
                            timeout=20.0,
                        )
                        if resp.status_code in (404, 405):
                            await self._cp_client.delete(
                                f"/api/v1/sandboxes/{self.sandbox_id}",
                                headers=self._cp_routing_headers(),
                                timeout=20.0,
                            )
                            break
                        if resp.status_code < 500:
                            break
                    except Exception:
                        if attempt_idx < 2:
                            await asyncio.sleep(0.5 * (attempt_idx + 1))
                            continue
        finally:
            if self._dp_client is not None:
                try:
                    await self._dp_client.aclose()
                except Exception:
                    pass
                self._dp_client = None
            if self._cp_client is not None:
                try:
                    await self._cp_client.aclose()
                except Exception:
                    pass
                self._cp_client = None
            leased_bridges = list(self._socks_bridges.items())
            self._socks_bridges.clear()
            for (b_host, b_port), bridge in leased_bridges:
                to_stop = _release_shared_socks_bridge(b_host, b_port, bridge)
                if to_stop is not None:
                    try:
                        await asyncio.to_thread(to_stop.stop)
                    except Exception:
                        to_stop.stop()


# ---------------------------------------------------------------------------
# Transport 2: omni_env_sdk / execution_client Adapter (auto-used when installed)
# ---------------------------------------------------------------------------
def _sdk_available() -> bool:
    try:
        import env_sdk.compat.legacy_adapter  # noqa: F401
        import execution_client.client.client  # noqa: F401
        return True
    except ImportError:
        return False


class SdkOmniEnvClient:
    """Adapter wrapping installed ``omni_env_sdk`` + ``execution_client``."""

    def __init__(self, bundle: ResolvedSandboxBundle) -> None:
        self.bundle = bundle
        self.sandbox_id: str = ""
        self.cluster_ingress_addr: str = ""
        self._exec_client: Any = None
        self._closed: bool = False

    async def create_and_wait_ready(self, bundle: ResolvedSandboxBundle, *, sandbox_id: str) -> str:
        from omegaconf import OmegaConf
        from env_sdk.compat.legacy_adapter import build_make_config
        from execution_client.client.client import make
        from execution_client.models.request import EnvMakeRequest
        from execution_client.models.response import Result

        raw_cfg: dict[str, Any] = {
            "global": {
                "controlplane_base_url": bundle.controlplane_base_url,
                "api_key": bundle.controlplane_api_key,
                "logger": {"name": "chain_hive_sandbox", "level": "INFO", "console": True, "file": False},
            },
            "sandbox_namespace": bundle.sandbox_namespace,
            "sandbox_id_prefix": sandbox_id,
            "sandbox": {
                bundle.sandbox_key: {
                    "cluster_id": bundle.cluster_id,
                    "architecture": bundle.architecture,
                    "accelerator": None,
                    "lease_ttl_seconds": bundle.lease_ttl_seconds,
                    "max_ttl_second": bundle.max_ttl_seconds,
                    "max_ttl_seconds": bundle.max_ttl_seconds,
                    "wait_timeout_seconds": bundle.wait_timeout_seconds,
                    "sandbox": {
                        "image": bundle.image,
                        "env": bundle.env,
                        "resources": dict(bundle.resources),
                    },
                }
            },
            "s3": {
                "s3_uploader_script": bundle.s3_uploader_script,
                "s3_download_script": bundle.s3_download_script,
                "bucket_name": bundle.s3_bucket_name,
            },
        }
        if bundle.dataplane_proxy_url:
            raw_cfg["global"]["proxy_url"] = bundle.dataplane_proxy_url
            safe_np = _sanitize_no_proxy_for_sdk(bundle.no_proxy)
            if safe_np:
                raw_cfg["global"]["no_proxy"] = safe_np

        yaml_cfg = OmegaConf.create(raw_cfg)
        client_cfg = build_make_config(bundle.sandbox_key, config=yaml_cfg)
        client_cfg.env_make.env_id = sandbox_id
        request = EnvMakeRequest(**OmegaConf.to_container(client_cfg.env_make, resolve=True))
        res = await make(request, config=client_cfg)
        if isinstance(res, Result):
            raise HiveSandboxError(
                f"SDK 创建沙箱失败: {getattr(res, 'msg', '') or res}",
                error_code="SANDBOX_CREATE_FAILED",
            )
        self._exec_client = res
        self.sandbox_id = str(res.get_env_id())
        return self.sandbox_id

    async def exec_command(
        self,
        command: list[str],
        *,
        timeout: int = 300,
        cwd: str = "",
        env: Optional[Mapping[str, str]] = None,
    ) -> SandboxExecOutcome:
        from execution_client.models.request import ExtendExecCommand

        eff_cmd = list(command)
        if cwd or env:
            prefix_parts: list[str] = []
            if env:
                prefix_parts.append(
                    "export " + " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env.items())
                )
            if cwd:
                prefix_parts.append(f"cd {shlex.quote(cwd)}")
            joined = " && ".join(prefix_parts + [shlex.join(eff_cmd)])
            eff_cmd = ["/bin/bash", "-c", joined]
        req = ExtendExecCommand(command=eff_cmd, timeout=int(timeout))
        result = await self._exec_client.extend(args=req.to_dict())
        data = getattr(result, "data", None) or {}
        return SandboxExecOutcome(
            exit_code=int(data.get("exit_code", 0 if getattr(result, "code", 200) == 200 else 1)),
            stdout=str(data.get("stdout") or ""),
            stderr=str(data.get("stderr") or ""),
        )

    async def upload_file(self, local_path: str | Path, remote_path: str) -> None:
        from execution_client.core.error_code import ErrorCode
        from execution_client.models.request import ExtendUploadFile

        req = ExtendUploadFile(upload_path=str(local_path), remote_path=remote_path)
        result = await self._exec_client.extend(args=req.to_dict())
        if getattr(result, "code", None) != ErrorCode.SUCCESS[0]:
            raise HiveSandboxError(
                f"SDK 文件上传失败 ({remote_path}): {getattr(result, 'msg', result)}",
                error_code="DATAPLANE_UPLOAD_FAILED",
            )

    async def download_file(self, remote_path: str, local_path: str | Path) -> bool:
        lp = Path(local_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        chunks: list[bytes] = []
        offset = 0
        while True:
            py_code = (
                "import base64,os;"
                f"p={remote_path!r};o={offset};lim={_REMOTE_CHUNK_BYTES};"
                "ex=os.path.isfile(p);"
                "sz=os.path.getsize(p) if ex else 0;"
                "f=open(p,'rb') if ex else None;"
                "f.seek(o) if f else None;"
                "d=f.read(lim) if f else b'';"
                "f.close() if f else None;"
                f"print({_REMOTE_PROBE_MARKER!r}+str(int(ex))+':'+str(sz)+':'+base64.b64encode(d).decode('ascii'))"
            )
            res = await self.exec_command(["python3", "-c", py_code], timeout=60)
            if res.exit_code != 0:
                return False
            marker_val = None
            for line in (res.stdout or "").splitlines():
                pos = line.find(_REMOTE_PROBE_MARKER)
                if pos >= 0:
                    marker_val = line[pos + len(_REMOTE_PROBE_MARKER) :].strip()
            if marker_val is None:
                return False
            ex_s, sz_s, b64 = marker_val.split(":", 2)
            if not int(ex_s):
                return False
            total_size = int(sz_s)
            data = base64.b64decode(b64) if b64 else b""
            chunks.append(data)
            offset += len(data)
            if offset >= total_size or not data:
                break
        lp.write_bytes(b"".join(chunks))
        return True

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._exec_client is not None:
            try:
                await self._exec_client.close()
            except Exception:
                pass
            self._exec_client = None


def create_cluster_sandbox_client(bundle: ResolvedSandboxBundle) -> ClusterSandboxClient:
    """Create the appropriate Omni-Env cluster sandbox client (injected / SDK / pure HTTP)."""
    if _CLIENT_FACTORY is not None:
        return _CLIENT_FACTORY(bundle)
    pref = str(os.environ.get("CHAIN_HIVE_TRANSPORT") or "auto").strip().lower()
    if pref != "http" and _sdk_available():
        return SdkOmniEnvClient(bundle)
    return HttpOmniEnvClient(bundle)


def _package_local_dir_to_tar(
    src_dir: Path,
    tar_path: Path,
    *,
    top_name: str,
    overlay_files: Optional[Mapping[str, Path]] = None,
) -> Path:
    """Package a local code directory (excluding caches/artifacts) into a tarball for sandbox upload."""
    ignore_names = {"__pycache__", ".pytest_cache", ".git", "logs", "outputs", "downloads", ".venv", "node_modules"}
    added_arcs: set[str] = set()
    with tarfile.open(tar_path, "w:gz") as tf:
        for p in sorted(src_dir.rglob("*")):
            rel = p.relative_to(src_dir)
            if any(part in ignore_names for part in rel.parts):
                continue
            arc = f"{top_name}/{rel.as_posix()}"
            tf.add(p, arcname=arc, recursive=False)
            added_arcs.add(arc)
        if overlay_files:
            for rel_posix, host_file in overlay_files.items():
                arc = f"{top_name}/{rel_posix.lstrip('/')}"
                if arc not in added_arcs and host_file.is_file():
                    tf.add(host_file, arcname=arc, recursive=False)
                    added_arcs.add(arc)
    return tar_path


def _extract_batch_obs_inputs_from_db(batch_id: str) -> dict[str, str]:
    try:
        with get_connection() as conn:
            row = conn.execute("SELECT config_json FROM chain_batches WHERE id = ?", (batch_id,)).fetchone()
        if not row or not row["config_json"]:
            return {}
        cfg = json.loads(row["config_json"])
        obs_inputs = cfg.get("obs_inputs") if isinstance(cfg, Mapping) else None
        if isinstance(obs_inputs, Mapping):
            return {str(k): str(v) for k, v in obs_inputs.items() if isinstance(v, str) and v.strip()}
    except Exception:
        pass
    return {}


def _build_remote_extract_script(remote_tar: str, target_dir: str) -> str:
    q_tar = shlex.quote(remote_tar)
    q_target = shlex.quote(target_dir)
    return "\n".join([
        "set -euo pipefail",
        f"target={q_target}",
        'parent=$(dirname "$target")',
        'mkdir -p "$parent"',
        'stage=$(mktemp -d "$parent/.chain_extract.XXXXXX")',
        'trap \'rm -rf "$stage"\' EXIT',
        f'tar -xf {q_tar} -C "$stage"',
        "shopt -s dotglob nullglob",
        'entries=("$stage"/*)',
        'rm -rf "$target" && mkdir -p "$target"',
        'if [ "${#entries[@]}" -eq 1 ] && [ -d "${entries[0]}" ]; then',
        '  cp -a "${entries[0]}/." "$target/"',
        'elif [ "${#entries[@]}" -gt 0 ]; then',
        '  cp -a "$stage/." "$target/"',
        "fi",
        f"rm -f {q_tar}",
    ])


_PRECOMPILED_TOOL_MISSING_RE = re.compile(
    r"Missing precompiled tool version for\s+(DSH_[A-Z0-9_]+_ROOT)\s*:\s*([^\s,;]+)",
    re.IGNORECASE,
)
_OPENAI_MISSING_KEY_RE = re.compile(
    r"The api_key client option must be set|OPENAI_API_KEY environment variable",
    re.IGNORECASE,
)
_MODEL_AUTH_FAILED_RE = re.compile(
    r"(?:invalid_token|new_api_error|AuthenticationError|authentication_failed|"
    r"['\"]code['\"]\s*:\s*['\"]AUTH['\"]|"
    r"\b401\b[^\n]{0,160}(?:invalid[\s_-]*token|unauthorized|authentication|invalid[\s_-]*api[\s_-]*key|incorrect[\s_-]*api[\s_-]*key|new_api_error))",
    re.IGNORECASE,
)
RECOMMENDED_LEGO_2612_IMAGES: tuple[str, ...] = (
    "multiharness:26.12.03-dsh-subagent-2522",
    "multiharness:26.12.02-dsh-tools-fix-v9",
)


def classify_lego_image_compatibility(image_ref: str) -> dict[str, Any]:
    """Classify a HIVE image record for Lego 12/21+ precompiled tool compatibility (TEAM-285)."""
    text = str(image_ref or "").strip()
    low = text.lower()
    if not text:
        return {
            "lego_compat_tier": "unknown",
            "recommended_for_lego_1221": False,
            "lego_compat_note": "Lego 12/21+ 任务包建议选用含三 provider（hermes/openclaw/pi）预编译工具树的 26.12.x 镜像。",
        }
    if any(tok in low for tok in ("26.12.03-dsh-subagent", "26.12.02-dsh-tools-fix-v9")):
        return {
            "lego_compat_tier": "recommended",
            "recommended_for_lego_1221": True,
            "lego_compat_note": "推荐用于 Lego 12/21+ 任务包：已包含三 provider（hermes/openclaw/pi）预编译工具树与 /opt/dsh/vendor 验收。",
        }
    if "student" in low and "26.12." in low:
        return {
            "lego_compat_tier": "student",
            "recommended_for_lego_1221": False,
            "lego_compat_note": "Student 专项镜像（需配套同提交代码包）；普通 Teacher/Lego 批跑建议选 26.12.03-dsh-subagent-2522。",
        }
    if re.search(r"26\.(?:8|9|10)\.|26\.11\.(?:4|12|17)(?:[^0-9]|$)", low):
        return {
            "lego_compat_tier": "legacy",
            "recommended_for_lego_1221": False,
            "lego_compat_note": "早期镜像，可能缺少 /opt/dsh/vendor 预编译工具树（如 DSH_HERMES_ROOT 0.18.2），Lego 12/21+ 任务包建议升级至 26.12.03-dsh-subagent-2522。",
        }
    return {
        "lego_compat_tier": "standard",
        "recommended_for_lego_1221": False,
        "lego_compat_note": "",
    }


def enrich_sandbox_stage_error(
    error_code: str,
    error_message: str,
    *,
    image_name: str = "",
    logs_text: str = "",
    model_base_url: str = "",
) -> tuple[str, str]:
    """Attach actionable remediation hints for known TEAM-284/285/287 sandbox errors without mutating unrelated errors."""
    code = str(error_code or "").strip()
    msg = redact_obs_text(sanitize_key_gen_text(str(error_message or "").strip()))
    safe_logs = redact_obs_text(sanitize_key_gen_text(str(logs_text or "").strip()))
    combined = "\n".join(p for p in (msg, safe_logs) if p)
    if not combined:
        return code, msg

    m_tool = _PRECOMPILED_TOOL_MISSING_RE.search(combined)
    if m_tool:
        env_key, tool_ver = m_tool.group(1), m_tool.group(2)
        if code in ("", "PRODUCE_EXCEPTION", "PRODUCE_FAILED"):
            code = "PRECOMPILED_TOOL_MISSING"
        if "multiharness:26.12." not in msg:
            img_label = image_name or "<未指定>"
            msg = (
                f"{msg} | 排查指引(TEAM-285)：当前镜像 ({img_label}) 缺少预编译工具树 "
                f"{env_key}={tool_ver}（/opt/dsh/vendor/.../PROVENANCE.json）。"
                f"Lego 12/21+ 任务包请升级至含三 provider（hermes/openclaw/pi）预编译工具树的 26.12.x 镜像"
                f"（推荐 {' 或 '.join(RECOMMENDED_LEGO_2612_IMAGES)}），避免使用早期 26.11.4 镜像。"
            )
        return code, msg

    if _OPENAI_MISSING_KEY_RE.search(combined):
        if code in ("", "PRODUCE_EXCEPTION", "PRODUCE_FAILED"):
            code = "SIMULATOR_API_KEY_MISSING"
        if "SIMULATOR_OPENAI_API_KEY" not in msg:
            msg = (
                f"{msg} | 排查指引(TEAM-284)：单题启用了 use_simulator=true，但运行期未解析到有效模拟器 API Key。"
                "请绑定含已配凭据的 HIVE Harness 方案（如默认 dsh 方案 harness_config_id），"
                "或在阶段 model_slots.simulator.secret_ref / 宿主 hive.env 配置 SIMULATOR_OPENAI_API_KEY 与 SIMULATOR_OPENAI_BASE_URL。"
            )
        return code, msg

    if _MODEL_AUTH_FAILED_RE.search(combined):
        if code in ("", "PRODUCE_EXCEPTION", "PRODUCE_FAILED", "PRODUCE_TRAJECTORY_MISSING", "SANDBOX_RUNNER_NONZERO_EXIT"):
            code = "MODEL_AUTH_FAILED"
        if "排查指引(TEAM-287)" not in msg:
            gw_label = sanitize_gateway_url(model_base_url) or "<未指定网关>"
            auth_snippet = ""
            for ln in safe_logs.splitlines():
                if _MODEL_AUTH_FAILED_RE.search(ln):
                    auth_snippet = ln.strip()[:240]
                    break
            prefix = f"{msg}（底层鉴权报错：{auth_snippet}）" if (auth_snippet and auth_snippet not in msg) else (msg or auth_snippet)
            msg = (
                f"{prefix} | 排查指引(TEAM-287)：模型网关鉴权失败 (HTTP 401 / invalid_token / AUTH，网关={gw_label})。"
                "请检查阶段 model_slots（main/simulator/evaluator）的 base_url 与 invite_code、"
                "宿主 settings/key_gen.yaml 规则是否命中该网关，以及是否误对 new-api 网关开启了 suffix_api_keys。"
            )
        return code, msg

    return code, msg


def _persist_cluster_failure_artifacts(
    *,
    mirror_root: Path,
    ctx: Any,
    sandbox_id: str,
    bundle: ResolvedSandboxBundle,
    error_code: str,
    error_message: str,
    log_lines: list[str],
) -> tuple[dict[str, Any], str]:
    attempt_dir = format_attempt_dir(ctx.attempt)
    stage_dir = mirror_root / "tasks" / ctx.case_id / ctx.node_id / attempt_dir
    stage_dir.mkdir(parents=True, exist_ok=True)
    log_file = stage_dir / "stage.log"
    log_lines.append(f"[hive-sandbox] ERROR error_code={error_code}: {error_message}")
    log_file.write_text("\n".join(redact_obs_text(ln) for ln in log_lines) + "\n", encoding="utf-8")
    receipt = {
        "format": "pipeline-node-result/v2",
        "run_id": ctx.batch_id,
        "case_id": ctx.case_id,
        "stage_index": ctx.stage_index,
        "node_id": ctx.node_id,
        "attempt": ctx.stage_obs_uri.rstrip("/"),
        "attempt_number": ctx.attempt,
        "artifact_layout": "tasks",
        "execution_mode": ctx.execution_mode,
        "traj_uuid": ctx.traj_uuid,
        "obs_uri": ctx.stage_obs_uri.rstrip("/") + "/",
        "sandbox_id": sandbox_id,
        "queue_id": ctx.queue_id,
        "image_name": bundle.image,
        "sandbox_bundle": bundle.sanitized_summary(),
        "status": "failed",
        "decision": "error",
        "stages": {
            "hive_sandbox": {
                "status": "failed",
                "error_code": error_code,
                "error": redact_obs_text(error_message),
            }
        },
        "outputs": {},
        "error": error_code,
        "error_message": redact_obs_text(error_message),
        "log_file": str(log_file),
    }
    (stage_dir / "result.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return receipt, str(log_file)


_DETACHED_POLL_MARKER = "__CHAIN_DETACHED_STATE__"
_DETACHED_LAUNCH_MARKER = "__CHAIN_DETACHED_LAUNCH__"
_DETACHED_MAX_POLL_CHUNK_BYTES = 32768
_DETACHED_RUNNER_SCRIPT = r'''#!/usr/bin/env python3
"""Detached stage runner supervisor for HIVE native chains (TEAM-294).

Runs inside the sandbox to decouple long-running stage execution from short HTTP
/api/v1/exec calls, enabling non-blocking launch, live incremental log streaming,
and clean process-group termination + evidence preservation on timeout.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _cmd_launch(args: argparse.Namespace, child_argv: list[str]) -> int:
    if not child_argv:
        sys.stderr.write("missing child command after --\n")
        return 2
    out_path = Path(args.out_file)
    pid_path = Path(args.pid_file)
    exit_path = Path(args.exit_file)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for stale in (pid_path, exit_path):
        try:
            if stale.exists():
                stale.unlink()
        except OSError:
            pass
    out_path.write_bytes(b"")

    sup_cmd = [
        sys.executable,
        os.path.abspath(__file__),
        "--supervise",
        "--cwd", args.cwd or os.getcwd(),
        "--out-file", str(out_path),
        "--pid-file", str(pid_path),
        "--exit-file", str(exit_path),
        "--",
        *child_argv,
    ]
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        sup_cmd,
        cwd=args.cwd or os.getcwd(),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    print(f"__CHAIN_DETACHED_LAUNCH__{json.dumps({'wrapper_pid': proc.pid})}", flush=True)
    return 0


def _cmd_supervise(args: argparse.Namespace, child_argv: list[str]) -> int:
    out_path = Path(args.out_file)
    pid_path = Path(args.pid_file)
    exit_path = Path(args.exit_file)
    cwd = args.cwd or os.getcwd()
    started = time.time()

    argv = list(child_argv)
    if argv and argv[0] in ("python3", "python"):
        argv[0] = sys.executable

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    _atomic_write_json(pid_path, {"wrapper_pid": os.getpid(), "child_pid": 0, "pgid": 0, "started_at": started})

    rc = -1
    err_msg = ""
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("ab", buffering=0) as out_fp:
            child = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
            try:
                pgid = os.getpgid(child.pid)
            except OSError:
                pgid = child.pid
            _atomic_write_json(
                pid_path,
                {"wrapper_pid": os.getpid(), "child_pid": child.pid, "pgid": pgid, "started_at": started},
            )
            rc = int(child.wait())
    except Exception as exc:
        rc = -1
        err_msg = f"{type(exc).__name__}: {exc}"
        try:
            with out_path.open("ab", buffering=0) as out_fp:
                out_fp.write(f"\n[detached-supervisor] EXCEPTION: {err_msg}\n".encode("utf-8", errors="replace"))
        except OSError:
            pass
    finally:
        finished = time.time()
        _atomic_write_json(
            exit_path,
            {
                "exit_code": rc,
                "started_at": started,
                "finished_at": finished,
                "elapsed_seconds": round(max(0.0, finished - started), 3),
                "error": err_msg,
            },
        )
    return 0


def _cmd_poll(args: argparse.Namespace) -> int:
    out_path = Path(args.out_file)
    pid_path = Path(args.pid_file)
    exit_path = Path(args.exit_file)
    offset = max(0, int(args.offset or 0))
    max_bytes = max(1024, min(262144, int(args.max_bytes or 32768)))

    chunk = b""
    total_size = 0
    if out_path.is_file():
        try:
            total_size = out_path.stat().st_size
            if offset < total_size:
                with out_path.open("rb") as fp:
                    fp.seek(offset)
                    chunk = fp.read(max_bytes)
            elif offset > total_size:
                offset = total_size
        except OSError:
            pass
    new_offset = offset + len(chunk)

    pid_info = {}
    if pid_path.is_file():
        try:
            pid_info = json.loads(pid_path.read_text(encoding="utf-8"))
        except Exception:
            pid_info = {}
    wrapper_pid = int(pid_info.get("wrapper_pid") or 0)
    child_pid = int(pid_info.get("child_pid") or 0)

    exit_info = None
    if exit_path.is_file():
        try:
            exit_info = json.loads(exit_path.read_text(encoding="utf-8"))
        except Exception:
            exit_info = {"exit_code": -1, "error": "corrupt_exit_file"}

    alive = _pid_alive(child_pid) if child_pid > 0 else _pid_alive(wrapper_pid)

    traj_files = 0
    traj_latest_mtime = 0.0
    traj_dir = Path(args.traj_dir) if args.traj_dir else None
    if traj_dir and traj_dir.is_dir():
        try:
            for dp, _, fns in os.walk(traj_dir):
                for fn in fns:
                    if fn.endswith(".json") or fn.endswith(".jsonl"):
                        traj_files += 1
                        mt = os.path.getmtime(os.path.join(dp, fn))
                        if mt > traj_latest_mtime:
                            traj_latest_mtime = mt
        except OSError:
            pass

    state = {
        "exited": exit_info is not None,
        "exit_info": exit_info,
        "alive": alive,
        "wrapper_pid": wrapper_pid,
        "child_pid": child_pid,
        "offset": new_offset,
        "total_size": total_size,
        "chunk_b64": base64.b64encode(chunk).decode("ascii") if chunk else "",
        "traj_files": traj_files,
        "traj_latest_mtime": round(traj_latest_mtime, 1),
    }
    print(f"__CHAIN_DETACHED_STATE__{json.dumps(state, ensure_ascii=False)}", flush=True)
    return 0


def _cmd_terminate(args: argparse.Namespace) -> int:
    pid_path = Path(args.pid_file)
    pid_info = {}
    if pid_path.is_file():
        try:
            pid_info = json.loads(pid_path.read_text(encoding="utf-8"))
        except Exception:
            pid_info = {}
    pgid = int(pid_info.get("pgid") or 0)
    child_pid = int(pid_info.get("child_pid") or 0)
    wrapper_pid = int(pid_info.get("wrapper_pid") or 0)

    def _send(sig: int) -> None:
        if pgid > 0:
            try:
                os.killpg(pgid, sig)
                return
            except OSError:
                pass
        for p in (child_pid, wrapper_pid):
            if p > 0:
                try:
                    os.kill(p, sig)
                except OSError:
                    pass

    _send(signal.SIGTERM)
    deadline = time.monotonic() + max(0.5, float(args.grace_seconds or 2.0))
    while time.monotonic() < deadline:
        if not (_pid_alive(child_pid) or _pid_alive(wrapper_pid)):
            break
        time.sleep(0.1)
    if _pid_alive(child_pid) or _pid_alive(wrapper_pid):
        _send(signal.SIGKILL)
    print(json.dumps({"terminated": True, "pgid": pgid, "child_pid": child_pid}), flush=True)
    return 0


def main() -> int:
    argv = sys.argv[1:]
    child_argv: list[str] = []
    if "--" in argv:
        idx = argv.index("--")
        child_argv = argv[idx + 1 :]
        argv = argv[:idx]

    parser = argparse.ArgumentParser()
    parser.add_argument("--launch", action="store_true")
    parser.add_argument("--supervise", action="store_true")
    parser.add_argument("--poll", action="store_true")
    parser.add_argument("--terminate", action="store_true")
    parser.add_argument("--cwd", default="")
    parser.add_argument("--out-file", default="")
    parser.add_argument("--pid-file", default="")
    parser.add_argument("--exit-file", default="")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--max-bytes", type=int, default=32768)
    parser.add_argument("--traj-dir", default="")
    parser.add_argument("--grace-seconds", type=float, default=2.0)
    args = parser.parse_args(argv)

    if args.launch:
        return _cmd_launch(args, child_argv)
    if args.supervise:
        return _cmd_supervise(args, child_argv)
    if args.poll:
        return _cmd_poll(args)
    if args.terminate:
        return _cmd_terminate(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _parse_marker_json(stdout: str, marker: str) -> Optional[dict[str, Any]]:
    for line in (stdout or "").splitlines():
        pos = line.find(marker)
        if pos >= 0:
            raw = line[pos + len(marker) :].strip()
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    return None


def _resolve_detached_poll_interval(stage_params: Optional[Mapping[str, Any]]) -> float:
    raw = (stage_params or {}).get("poll_interval_seconds")
    if raw in (None, ""):
        raw = os.environ.get("CHAIN_DETACHED_POLL_INTERVAL_SECONDS")
    try:
        val = float(raw) if raw not in (None, "") else DEFAULT_DETACHED_POLL_INTERVAL_SECONDS
    except (TypeError, ValueError):
        val = DEFAULT_DETACHED_POLL_INTERVAL_SECONDS
    return max(0.05, min(60.0, val))


async def _harvest_remote_dir_files(
    client: ClusterSandboxClient,
    remote_dir: str,
    local_dir: Path,
    *,
    max_files: int = 200,
    max_file_bytes: int = 32 * 1024 * 1024,
) -> list[str]:
    """Discover and download files under ``remote_dir`` into ``local_dir`` (best-effort)."""
    list_py = (
        "import json,os; "
        f"root={remote_dir!r}; "
        "out=[]; "
        "\nfor dp,_,fns in (os.walk(root) if os.path.isdir(root) else []):\n"
        "  for fn in sorted(fns):\n"
        "    p=os.path.join(dp,fn)\n"
        "    rel=os.path.relpath(p,root).replace(os.sep,'/')\n"
        f"    if os.path.getsize(p)<={int(max_file_bytes)}: out.append(rel)\n"
        f"print('__CHAIN_STAGE_FILES__'+json.dumps(sorted(out)[:{int(max_files)}]))"
    )
    downloaded: list[str] = []
    try:
        list_res = await client.exec_command(["python3", "-c", list_py], timeout=30)
    except Exception:
        return downloaded
    if list_res.exit_code != 0 or "__CHAIN_STAGE_FILES__" not in (list_res.stdout or ""):
        return downloaded
    discovered: list[str] = []
    for ln in (list_res.stdout or "").splitlines():
        pos = ln.find("__CHAIN_STAGE_FILES__")
        if pos >= 0:
            try:
                parsed = json.loads(ln[pos + len("__CHAIN_STAGE_FILES__") :].strip())
                if isinstance(parsed, list):
                    for item in parsed:
                        rel_item = str(item or "").strip().lstrip("/")
                        if rel_item and ".." not in rel_item.split("/") and rel_item not in discovered:
                            discovered.append(rel_item)
            except ValueError:
                pass
    for rel in discovered:
        try:
            if await client.download_file(f"{remote_dir}/{rel}", local_dir / rel):
                downloaded.append(rel)
        except Exception:
            continue
    return downloaded


async def _run_detached_stage_and_poll(
    client: ClusterSandboxClient,
    *,
    remote_launcher: str,
    remote_ws: str,
    remote_batch_dir: str,
    remote_spec_path: str,
    remote_stage_dir: str,
    local_stage_dir: Path,
    run_env: Mapping[str, str],
    timeout_sec: int,
    poll_interval: float,
    log_lines: list[str],
    emit_live_progress: Callable[[str], None],
) -> tuple[SandboxExecOutcome, str]:
    """Launch ``chain_stage_runner.py`` detached inside sandbox and poll status + incremental logs (TEAM-294)."""
    remote_out = f"{remote_ws}/runner.out"
    remote_pid = f"{remote_ws}/runner.pid"
    remote_exit = f"{remote_ws}/runner.exit"
    remote_traj_dir = f"{remote_batch_dir}/logs/trajectories"

    launch_cmd = [
        "python3",
        remote_launcher,
        "--launch",
        "--cwd", remote_batch_dir,
        "--out-file", remote_out,
        "--pid-file", remote_pid,
        "--exit-file", remote_exit,
        "--",
        "python3",
        "-u",
        f"{remote_batch_dir}/chain_stage_runner.py",
        "--stage-spec",
        remote_spec_path,
    ]
    launch_res = await client.exec_command(
        launch_cmd,
        timeout=45,
        cwd=remote_batch_dir,
        env=run_env,
    )
    if launch_res.exit_code != 0:
        raise HiveSandboxError(
            f"沙箱内脱离启动阶段进程失败 (exit={launch_res.exit_code}): "
            f"{redact_obs_text((launch_res.stderr or launch_res.stdout)[:400])}",
            error_code="SANDBOX_LAUNCH_FAILED",
        )
    launch_meta = _parse_marker_json(launch_res.stdout, _DETACHED_LAUNCH_MARKER) or {}
    log_lines.append(
        f"[hive-sandbox] DETACHED_STARTED wrapper_pid={launch_meta.get('wrapper_pid') or '?'} "
        f"timeout={timeout_sec}s poll_interval={poll_interval:.2f}s"
    )
    emit_live_progress("")

    started_mono = time.monotonic()
    deadline = started_mono + float(timeout_sec)
    log_offset = 0
    live_chunks: list[str] = []
    live_bytes_kept = 0
    max_live_keep = 65536
    consecutive_poll_errors = 0
    dead_grace_polls = 0
    poll_step = 0
    last_traj_files = -1

    def _append_live_chunk(raw_bytes: bytes) -> None:
        nonlocal live_bytes_kept
        if not raw_bytes:
            return
        decoded = redact_obs_text(sanitize_key_gen_text(raw_bytes.decode("utf-8", errors="replace")))
        if not decoded:
            return
        live_chunks.append(decoded)
        live_bytes_kept += len(decoded)
        while live_bytes_kept > max_live_keep and len(live_chunks) > 1:
            removed = live_chunks.pop(0)
            live_bytes_kept -= len(removed)
        emit_live_progress("".join(live_chunks))

    async def _poll_once(max_bytes: int = _DETACHED_MAX_POLL_CHUNK_BYTES) -> dict[str, Any]:
        poll_cmd = [
            "python3",
            remote_launcher,
            "--poll",
            "--out-file", remote_out,
            "--pid-file", remote_pid,
            "--exit-file", remote_exit,
            "--offset", str(log_offset),
            "--max-bytes", str(max_bytes),
            "--traj-dir", remote_traj_dir,
        ]
        try:
            res = await client.exec_command(poll_cmd, timeout=30, idempotent=True)
        except TypeError:
            res = await client.exec_command(poll_cmd, timeout=30)
        if res.exit_code != 0:
            raise HiveSandboxError(
                f"轮询脚本返回非零 (exit={res.exit_code}): {(res.stderr or res.stdout)[:240]}",
                error_code="DATAPLANE_POLL_FAILED",
            )
        parsed = _parse_marker_json(res.stdout, _DETACHED_POLL_MARKER)
        if parsed is None:
            raise HiveSandboxError(
                f"轮询脚本输出缺少状态标记: {(res.stdout or res.stderr)[:240]}",
                error_code="DATAPLANE_POLL_FAILED",
            )
        return parsed

    async def _drain_remaining_output(max_loops: int = 8) -> None:
        nonlocal log_offset
        for _ in range(max_loops):
            try:
                st = await _poll_once(max_bytes=65536)
            except Exception:
                break
            b64 = str(st.get("chunk_b64") or "")
            if b64:
                try:
                    _append_live_chunk(base64.b64decode(b64))
                except Exception:
                    pass
            new_off = int(st.get("offset") or log_offset)
            total_sz = int(st.get("total_size") or new_off)
            log_offset = max(log_offset, new_off)
            if log_offset >= total_sz or not b64:
                break

    async def _terminate_remote() -> None:
        try:
            await client.exec_command(
                [
                    "python3",
                    remote_launcher,
                    "--terminate",
                    "--pid-file", remote_pid,
                    "--grace-seconds", "2.0",
                ],
                timeout=20,
            )
        except Exception:
            pass

    try:
        while True:
            # Fast initial ramp (0.15s -> 0.3s -> 0.6s -> 1.5s -> 3s -> poll_interval) so quick runs
            # and tests finish immediately while multi-hour runs poll gently at poll_interval (10s).
            ramp_schedule = (0.15, 0.3, 0.6, 1.5, 3.0, 5.0)
            if poll_step < len(ramp_schedule):
                sleep_sec = min(poll_interval, ramp_schedule[poll_step])
            else:
                sleep_sec = poll_interval
            poll_step += 1

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # REAL STAGE TIMEOUT: harvest live logs + partial artifacts FIRST, then kill process!
                await _drain_remaining_output()
                live_text = "".join(live_chunks)
                try:
                    if live_text:
                        (local_stage_dir / "runner.out").write_text(live_text, encoding="utf-8")
                    else:
                        await client.download_file(remote_out, local_stage_dir / "runner.out")
                except Exception:
                    pass
                harvested_stage = await _harvest_remote_dir_files(client, remote_stage_dir, local_stage_dir)
                harvested_trajs = await _harvest_remote_dir_files(
                    client, remote_traj_dir, local_stage_dir / "partial_trajectories"
                )
                elapsed_s = int(round(time.monotonic() - started_mono))
                log_lines.append(
                    f"[hive-sandbox] TIMEOUT elapsed={elapsed_s}s limit={timeout_sec}s "
                    f"harvested_stage_files={len(harvested_stage)} harvested_partial_trajs={len(harvested_trajs)}"
                )
                if live_text:
                    log_lines.append("[sandbox:live_runner_out_tail]\n" + live_text[-8000:])
                emit_live_progress(live_text)
                await _terminate_remote()
                raise HiveSandboxError(
                    f"阶段执行达到超时上限 ({timeout_sec}s，已运行 {elapsed_s}s)，已优先回收现场实时日志"
                    f"（stage_files={len(harvested_stage)}, partial_trajs={len(harvested_trajs)}）后终止沙箱进程（未重复执行）",
                    error_code="STAGE_EXEC_TIMEOUT",
                )

            if sleep_sec >= 1.0:
                sleep_sec *= random.uniform(0.85, 1.15)
            await asyncio.sleep(min(sleep_sec, max(0.05, remaining)))

            try:
                state = await _poll_once()
                consecutive_poll_errors = 0
            except Exception as poll_exc:
                consecutive_poll_errors += 1
                log_lines.append(
                    f"[hive-sandbox] POLL_WARN attempt={consecutive_poll_errors}/6: {redact_obs_text(str(poll_exc))}"
                )
                emit_live_progress("".join(live_chunks))
                if consecutive_poll_errors >= 6:
                    await _terminate_remote()
                    raise HiveSandboxError(
                        f"脱离执行轮询连续失败 6 次（绝不重复启动阶段）: {redact_obs_text(str(poll_exc))}",
                        error_code="DATAPLANE_POLL_FAILED",
                    ) from poll_exc
                continue

            b64 = str(state.get("chunk_b64") or "")
            if b64:
                try:
                    _append_live_chunk(base64.b64decode(b64))
                except Exception:
                    pass
            log_offset = max(log_offset, int(state.get("offset") or log_offset))

            traj_cnt = int(state.get("traj_files") or 0)
            if traj_cnt > 0 and traj_cnt != last_traj_files:
                last_traj_files = traj_cnt
                elapsed_s = int(round(time.monotonic() - started_mono))
                log_lines.append(
                    f"[hive-sandbox] PROGRESS elapsed={elapsed_s}s child_pid={state.get('child_pid') or '?'} "
                    f"alive={state.get('alive')} log_bytes={state.get('total_size') or log_offset} traj_files={traj_cnt}"
                )
                emit_live_progress("".join(live_chunks))

            if state.get("exited"):
                await _drain_remaining_output()
                exit_info = state.get("exit_info") if isinstance(state.get("exit_info"), Mapping) else {}
                rc = int(exit_info.get("exit_code", -1))
                live_text = "".join(live_chunks)
                log_lines.append(
                    f"[hive-sandbox] DETACHED_EXITED exit_code={rc} "
                    f"elapsed={exit_info.get('elapsed_seconds', round(time.monotonic() - started_mono, 2))}s "
                    f"log_bytes={log_offset}"
                )
                return SandboxExecOutcome(exit_code=rc, stdout=live_text, stderr=""), live_text

            if not state.get("alive"):
                dead_grace_polls += 1
                if dead_grace_polls >= 2:
                    await _drain_remaining_output()
                    live_text = "".join(live_chunks)
                    log_lines.append(
                        f"[hive-sandbox] DETACHED_PROCESS_LOST child_pid={state.get('child_pid')} "
                        f"wrapper_pid={state.get('wrapper_pid')} log_bytes={log_offset}"
                    )
                    return SandboxExecOutcome(exit_code=-9, stdout=live_text, stderr="detached process exited without exit receipt"), live_text
            else:
                dead_grace_polls = 0
    except asyncio.CancelledError:
        await _terminate_remote()
        raise


async def _start_openclaw_gateway_in_sandbox(
    client: ClusterSandboxClient,
    *,
    bundle: ResolvedSandboxBundle,
    remote_ws: str,
    log_lines: list[str],
    poll_interval_override: Optional[float] = None,
) -> str:
    """Start OpenClaw gateway inside sandbox and poll until ready (aligned with ``hive.py:L1395-1475``, TEAM-298)."""
    port = int(bundle.openclaw_gateway_port or DEFAULT_OPENCLAW_GATEWAY_PORT)
    max_wait = max(3.0, float(bundle.openclaw_gateway_timeout or DEFAULT_OPENCLAW_GATEWAY_TIMEOUT_SECONDS))
    oc_bash = str(bundle.openclaw_bash or DEFAULT_OPENCLAW_BASH).strip() or DEFAULT_OPENCLAW_BASH
    logs_dir = f"{remote_ws}/logs"
    gateway_log = f"{logs_dir}/gateway.log"
    gateway_pid = f"{logs_dir}/gateway.pid"

    cleanup_cmd = [
        "/bin/bash",
        "-c",
        (
            f"if [ -f {shlex.quote(gateway_pid)} ]; then "
            f"old_pid=$(cat {shlex.quote(gateway_pid)} 2>/dev/null || true); "
            "if [ -n \"$old_pid\" ]; then kill -TERM -- -\"$old_pid\" \"$old_pid\" 2>/dev/null || true; fi; "
            "fi; "
            "pkill -f '[o]penclaw gateway' 2>/dev/null || true; sleep 0.2; echo CLEANED"
        ),
    ]
    # Note: keep `nohup setsid ... &` as a standalone simple command (NOT chained after `&&`),
    # otherwise bash backgrounds the whole `&&` subshell which keeps stdout/stderr pipes open!
    launch_script = (
        f"OC_BIN={shlex.quote(oc_bash)}; "
        "if [ ! -x \"$OC_BIN\" ]; then OC_BIN=$(command -v openclaw 2>/dev/null || true); fi; "
        "if [ -z \"$OC_BIN\" ]; then echo '__OC_BIN_MISSING__' >&2; exit 127; fi; "
        f"mkdir -p {shlex.quote(logs_dir)} || exit 1; "
        f"rm -f {shlex.quote(gateway_log)} {shlex.quote(gateway_pid)}; "
        f"nohup setsid \"$OC_BIN\" gateway --port {port} </dev/null >{shlex.quote(gateway_log)} 2>&1 & "
        f"echo $! > {shlex.quote(gateway_pid)}; echo LAUNCHED:$OC_BIN"
    )
    launch_cmd = ["/bin/bash", "-c", launch_script]
    check_script = (
        f"pid=$(cat {shlex.quote(gateway_pid)} 2>/dev/null || true); "
        "alive=0; "
        "if [ -n \"$pid\" ] && kill -0 \"$pid\" 2>/dev/null; then "
        "st=$(sed -n 's/.*) //p' \"/proc/$pid/stat\" 2>/dev/null | cut -d' ' -f1); "
        "if [ \"$st\" != \"Z\" ] && [ \"$st\" != \"X\" ]; then alive=1; fi; "
        "fi; "
        "echo \"__OC_GW_ALIVE__=$alive\"; "
        f"tail -n 60 {shlex.quote(gateway_log)} 2>/dev/null || true"
    )
    check_cmd = ["/bin/bash", "-c", check_script]

    start_mono = time.monotonic()
    launched = False
    poll_step = 0
    dead_polls = 0
    relaunch_count = 0
    last_tail = ""
    ramp_schedule = (0.2, 0.4, 0.8, 1.5, 3.0)

    while True:
        elapsed = time.monotonic() - start_mono
        if elapsed > max_wait:
            tail_excerpt = redact_obs_text(sanitize_key_gen_text(last_tail))[-600:]
            raise HiveSandboxError(
                f"OpenClaw Gateway 在端口 {port} 就绪超时 ({int(max_wait)}s) | gateway.log 尾部: {tail_excerpt}",
                error_code="OPENCLAW_GATEWAY_TIMEOUT",
            )

        if not launched:
            try:
                await client.exec_command(cleanup_cmd, timeout=20)
            except Exception as exc:
                log_lines.append(f"[hive-sandbox] OPENCLAW_GW_CLEANUP_WARN: {redact_obs_text(str(exc))[:200]}")

            l_res = await client.exec_command(launch_cmd, timeout=30)
            if l_res.exit_code != 0:
                err_txt = redact_obs_text(sanitize_key_gen_text((l_res.stderr or l_res.stdout or "")[:400]))
                raise HiveSandboxError(
                    f"OpenClaw Gateway 启动失败 (port={port}, exit={l_res.exit_code}): {err_txt}",
                    error_code="OPENCLAW_GATEWAY_START_FAILED",
                )
            launched = True
            dead_polls = 0
            log_lines.append(
                f"[hive-sandbox] OPENCLAW_GW_LAUNCHED port={port} bin={oc_bash} timeout={int(max_wait)}s"
            )
            init_wait = (
                float(poll_interval_override)
                if poll_interval_override is not None
                else min(float(bundle.openclaw_start_timeout or 2), 1.0)
            )
            await asyncio.sleep(max(0.05, init_wait))
            continue

        c_res = await client.exec_command(check_cmd, timeout=20)
        raw_out = c_res.stdout or ""
        alive = False
        log_body_lines: list[str] = []
        for ln in raw_out.splitlines():
            if ln.startswith("__OC_GW_ALIVE__="):
                alive = ln.split("=", 1)[1].strip() == "1"
            else:
                log_body_lines.append(ln)
        last_tail = "\n".join(log_body_lines)
        low_tail = last_tail.lower()

        if "http server listening" in low_tail or f"listening on 127.0.0.1:{port}" in low_tail or f"listening on :{port}" in low_tail:
            log_lines.append(
                f"[hive-sandbox] OPENCLAW_GW_READY port={port} elapsed={round(time.monotonic() - start_mono, 2)}s"
            )
            return gateway_log

        if f"port {port} is already in use" in low_tail or "eaddrinuse" in low_tail:
            relaunch_count += 1
            if relaunch_count <= 2:
                log_lines.append(f"[hive-sandbox] OPENCLAW_GW_PORT_OCCUPIED port={port}, killing stale & relaunching ({relaunch_count}/2)")
                launched = False
                await asyncio.sleep(0.5)
                continue
            raise HiveSandboxError(
                f"OpenClaw Gateway 端口 {port} 持续被占用 ({relaunch_count} 次重拉失败): {redact_obs_text(last_tail)[-400:]}",
                error_code="OPENCLAW_GATEWAY_START_FAILED",
            )

        if not alive:
            dead_polls += 1
            if dead_polls >= 2:
                tail_excerpt = redact_obs_text(sanitize_key_gen_text(last_tail))[-600:]
                raise HiveSandboxError(
                    f"OpenClaw Gateway 进程在就绪前提前退出 (port={port}): {tail_excerpt or '<empty gateway.log>'}",
                    error_code="OPENCLAW_GATEWAY_START_FAILED",
                )
        else:
            dead_polls = 0

        if poll_interval_override is not None:
            sleep_s = max(0.05, float(poll_interval_override))
        elif poll_step < len(ramp_schedule):
            sleep_s = ramp_schedule[poll_step]
        else:
            sleep_s = 5.0
        poll_step += 1
        await asyncio.sleep(min(sleep_s, max(0.05, max_wait - (time.monotonic() - start_mono))))


async def _start_jiuwenswarm_gateway_in_sandbox(
    client: ClusterSandboxClient,
    *,
    bundle: ResolvedSandboxBundle,
    remote_home: str,
    remote_ws: str,
    log_lines: list[str],
    poll_interval_override: Optional[float] = None,
) -> tuple[str, str]:
    """Start JiuwenSwarm gateway inside sandbox and poll until ready (aligned with ``hive.py:L1568-1658``, TEAM-340)."""
    jw_bin = f"{remote_home.rstrip('/')}/.local/bin/jiuwenswarm-start"
    max_wait = max(3.0, float(bundle.openclaw_gateway_timeout or DEFAULT_OPENCLAW_GATEWAY_TIMEOUT_SECONDS))
    logs_dir = f"{remote_ws}/logs"
    gateway_log = f"{logs_dir}/jiuwenswarm-gateway.log"
    gateway_pid = f"{logs_dir}/jiuwenswarm-gateway.pid"

    launch_script = (
        f"JW_BIN={shlex.quote(jw_bin)}; "
        "if [ ! -x \"$JW_BIN\" ]; then JW_BIN=$(command -v jiuwenswarm-start 2>/dev/null || true); fi; "
        "if [ -z \"$JW_BIN\" ]; then echo '__JW_BIN_MISSING__' >&2; exit 127; fi; "
        f"mkdir -p {shlex.quote(logs_dir)} || exit 1; "
        f"rm -f {shlex.quote(gateway_log)} {shlex.quote(gateway_pid)}; "
        "if command -v setsid >/dev/null 2>&1; then "
        f"nohup setsid \"$JW_BIN\" </dev/null >{shlex.quote(gateway_log)} 2>&1 & "
        "else "
        f"nohup \"$JW_BIN\" </dev/null >{shlex.quote(gateway_log)} 2>&1 & "
        "fi; "
        f"echo $! > {shlex.quote(gateway_pid)}; echo LAUNCHED:$JW_BIN"
    )
    l_res = await client.exec_command(["/bin/bash", "-c", launch_script], timeout=30)
    if l_res.exit_code != 0:
        err_txt = redact_obs_text(sanitize_key_gen_text((l_res.stderr or l_res.stdout or "")[:400]))
        raise HiveSandboxError(
            f"JiuwenSwarm Gateway 启动失败 (exit={l_res.exit_code}): {err_txt}",
            error_code="JIUWENSWARM_GATEWAY_START_FAILED",
        )
    log_lines.append(f"[hive-sandbox] JIUWENSWARM_GW_LAUNCHED bin={jw_bin} timeout={int(max_wait)}s")

    check_script = (
        f"pid=$(cat {shlex.quote(gateway_pid)} 2>/dev/null || true); "
        "alive=0; "
        "if [ -n \"$pid\" ] && kill -0 \"$pid\" 2>/dev/null; then alive=1; fi; "
        "echo \"__JW_GW_ALIVE__=$alive\"; "
        f"tail -n 60 {shlex.quote(gateway_log)} 2>/dev/null || true"
    )
    start_mono = time.monotonic()
    dead_polls = 0
    last_tail = ""
    while True:
        elapsed = time.monotonic() - start_mono
        if elapsed > max_wait:
            tail_excerpt = redact_obs_text(sanitize_key_gen_text(last_tail))[-600:]
            raise HiveSandboxError(
                f"JiuwenSwarm Gateway 就绪超时 ({int(max_wait)}s) | gateway.log 尾部: {tail_excerpt}",
                error_code="JIUWENSWARM_GATEWAY_TIMEOUT",
            )
        c_res = await client.exec_command(["/bin/bash", "-c", check_script], timeout=20)
        raw_out = c_res.stdout or ""
        alive = False
        body_lines: list[str] = []
        for ln in raw_out.splitlines():
            if ln.startswith("__JW_GW_ALIVE__="):
                alive = ln.split("=", 1)[1].strip() == "1"
            else:
                body_lines.append(ln)
        last_tail = "\n".join(body_lines)
        if "Gateway server started" in last_tail or "服务已启动" in last_tail:
            log_lines.append(
                f"[hive-sandbox] JIUWENSWARM_GW_READY elapsed={round(time.monotonic() - start_mono, 2)}s"
            )
            return gateway_log, gateway_pid
        if not alive:
            dead_polls += 1
            if dead_polls >= 2:
                tail_excerpt = redact_obs_text(sanitize_key_gen_text(last_tail))[-600:]
                raise HiveSandboxError(
                    f"JiuwenSwarm Gateway 进程在就绪前提前退出: {tail_excerpt or '<empty gateway.log>'}",
                    error_code="JIUWENSWARM_GATEWAY_START_FAILED",
                )
        else:
            dead_polls = 0
        sleep_s = float(poll_interval_override) if poll_interval_override is not None else 2.0
        await asyncio.sleep(min(max(0.05, sleep_s), max(0.05, max_wait - (time.monotonic() - start_mono))))


async def _stop_jiuwenswarm_gateway_in_sandbox(
    client: ClusterSandboxClient,
    *,
    gateway_pid_path: str,
    log_lines: list[str],
) -> None:
    if not gateway_pid_path:
        return
    stop_script = (
        f"if [ -f {shlex.quote(gateway_pid_path)} ]; then "
        f"pid=$(cat {shlex.quote(gateway_pid_path)} 2>/dev/null || true); "
        "if [ -n \"$pid\" ]; then kill -TERM -- -\"$pid\" \"$pid\" 2>/dev/null || true; sleep 0.5; "
        "kill -KILL -- -\"$pid\" \"$pid\" 2>/dev/null || true; fi; fi"
    )
    try:
        await client.exec_command(["/bin/bash", "-c", stop_script], timeout=15)
        log_lines.append("[hive-sandbox] JIUWENSWARM_GW_STOPPED")
    except Exception as exc:
        log_lines.append(f"[hive-sandbox] JIUWENSWARM_GW_STOP_WARN: {redact_obs_text(str(exc))[:200]}")


async def run_stage_in_hive_sandbox(
    ctx: Any,
    *,
    mirror_root: Path,
    prepare_dual_code_sources_fn: Callable[[Any, Path], Awaitable[dict[str, Any]]],
    openclaw_task_dir: Path,
    on_progress: Optional[Callable[[Mapping[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Execute one per-case stage in a real HIVE / Omni-Env cluster sandbox and always release it."""
    proposed_sandbox_id = _build_sandbox_id(ctx.batch_id, ctx.case_id, ctx.stage_index, ctx.attempt)
    sandbox_suffix = proposed_sandbox_id.rsplit("-", 1)[-1]
    bundle = resolve_stage_sandbox_bundle(ctx, sandbox_suffix=sandbox_suffix)
    timeout_sec, eff_max_ttl = resolve_stage_timeout_seconds(
        ctx.stage_params, max_ttl_seconds=bundle.max_ttl_seconds
    )
    bundle.max_ttl_seconds = eff_max_ttl
    poll_interval = _resolve_detached_poll_interval(ctx.stage_params)
    progress_cb = on_progress or getattr(ctx, "progress_callback", None)
    attempt_dir = format_attempt_dir(ctx.attempt)
    local_stage_dir = mirror_root / "tasks" / ctx.case_id / ctx.node_id / attempt_dir
    local_stage_dir.mkdir(parents=True, exist_ok=True)
    local_case_index = mirror_root / "tasks" / ctx.case_id / "case_index.json"

    tmp_host_dir = Path(tempfile.mkdtemp(prefix=f"hive_chain_cluster_{proposed_sandbox_id}_"))
    os.chmod(tmp_host_dir, 0o700)
    log_lines: list[str] = [
        f"[hive-sandbox] START batch={ctx.batch_id} case={ctx.case_id} stage={ctx.stage_index}:{ctx.node_id} "
        f"attempt={ctx.attempt} harness={bundle.harness_type} preset={bundle.scheme_preset} "
        f"ns={bundle.sandbox_namespace} image={bundle.image} timeout={timeout_sec}s "
        f"max_ttl={bundle.max_ttl_seconds}s cp={bundle.controlplane_base_url}"
    ]

    client: Optional[ClusterSandboxClient] = None
    actual_sandbox_id = proposed_sandbox_id
    code_provenance: dict[str, Any] = {}
    receipt: dict[str, Any] = {}
    obs_upload_report: Optional[ObsUploadReport] = None
    failure_code = ""
    failure_msg = ""
    live_runner_text = ""
    remote_gateway_log = ""
    remote_mock_pid_path = ""

    last_live_emit_mono = 0.0

    def _emit_live_progress(runner_tail: str = "", *, force: bool = False) -> None:
        nonlocal last_live_emit_mono
        if not callable(progress_cb):
            return
        now_m = time.monotonic()
        if not force and poll_interval >= 1.0 and runner_tail and (now_m - last_live_emit_mono) < 3.0:
            return
        last_live_emit_mono = now_m
        parts = [redact_obs_text(sanitize_key_gen_text(ln)) for ln in log_lines]
        if runner_tail:
            parts.append("[sandbox:live]\n" + redact_obs_text(sanitize_key_gen_text(runner_tail[-20000:])))
        try:
            progress_cb({
                "sandbox_id": actual_sandbox_id,
                "logs_text": "\n".join(parts)[-32000:],
            })
        except Exception:
            pass

    def _build_stage_overlay_map(batch_src_dir: Path) -> dict[str, Path]:
        overlay_glue: dict[str, Path] = {}
        if batch_src_dir.resolve() != openclaw_task_dir.resolve():
            for rel_glue in ("chain_stage_runner.py", "src/chain_stage_glue.py"):
                if not (batch_src_dir / rel_glue).is_file() and (openclaw_task_dir / rel_glue).is_file():
                    overlay_glue[rel_glue] = openclaw_task_dir / rel_glue
        # TEAM-296 / TEAM-298: Always overlay inline_qc & openclaw_segments runtime packages into remote batch_code
        # so single-case sandboxes can run the full :8090-aligned QC pipeline without mounting the full monorepo.
        _here_sb = Path(__file__).resolve()
        runtime_root_dir = (
            (_here_sb.parents[5] if len(_here_sb.parents) > 5 else _here_sb.parents[3])
            / "03-trajectory-qa"
            / "orchestration"
            / "runtime"
        )
        for pkg_name in ("inline_qc", "openclaw_segments"):
            pkg_src_dir = runtime_root_dir / pkg_name
            if pkg_src_dir.is_dir():
                for py_file in sorted(pkg_src_dir.glob("*.py")):
                    rel_pkg = f"{pkg_name}/{py_file.name}"
                    if not (batch_src_dir / rel_pkg).is_file():
                        overlay_glue[rel_pkg] = py_file
        return overlay_glue

    async def _prepare_stage_code_tars() -> tuple[Path, Optional[Path], dict[str, Any], list[str]]:
        bid = str(getattr(ctx, "batch_id", "") or "").strip()
        if not bid:
            code_prep_ws = tmp_host_dir / "code_prep"
            code_prep_ws.mkdir(parents=True, exist_ok=True)
            code_sync = await prepare_dual_code_sources_fn(ctx, code_prep_ws)
            prov = dict(code_sync.get("provenance") or {})
            batch_src_dir = Path(code_sync["batch_dir"]) if code_sync.get("batch_dir") else openclaw_task_dir
            overlay_glue = _build_stage_overlay_map(batch_src_dir)
            b_tar = tmp_host_dir / "batch_code.tar.gz"
            await asyncio.to_thread(
                _package_local_dir_to_tar,
                batch_src_dir,
                b_tar,
                top_name="openclaw-task",
                overlay_files=overlay_glue or None,
            )
            v_tar: Optional[Path] = None
            if code_sync.get("verifier_dir"):
                v_tar = tmp_host_dir / "verifier_code.tar.gz"
                await asyncio.to_thread(
                    _package_local_dir_to_tar,
                    Path(code_sync["verifier_dir"]),
                    v_tar,
                    top_name="verifier",
                )
            return b_tar, v_tar, prov, sorted(overlay_glue.keys())

        cache_key = (
            bid,
            int(getattr(ctx, "stage_index", 0) or 0),
            getattr(ctx, "code_repo_id", None),
            json.dumps(getattr(ctx, "batch_code_source", None) or {}, sort_keys=True, ensure_ascii=False),
            json.dumps(getattr(ctx, "verifier_code_source", None) or {}, sort_keys=True, ensure_ascii=False),
            str(openclaw_task_dir.resolve()),
            id(prepare_dual_code_sources_fn),
        )
        cached = _STAGE_CODE_BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            return cached["batch_tar"], cached["verifier_tar"], cached["provenance"], cached["overlay_keys"]

        async_lock = _STAGE_CODE_BUNDLE_CACHE.get_async_lock(cache_key)
        async with async_lock:
            cached_again = _STAGE_CODE_BUNDLE_CACHE.get(cache_key)
            if cached_again is not None:
                return (
                    cached_again["batch_tar"],
                    cached_again["verifier_tar"],
                    cached_again["provenance"],
                    cached_again["overlay_keys"],
                )

            cache_dir = Path(tempfile.mkdtemp(prefix=f"hive_chain_code_cache_{bid}_s{ctx.stage_index}_"))
            os.chmod(cache_dir, 0o700)
            prep_ws = cache_dir / "code_prep"
            prep_ws.mkdir(parents=True, exist_ok=True)
            try:
                code_sync = await prepare_dual_code_sources_fn(ctx, prep_ws)
                prov = dict(code_sync.get("provenance") or {})
                batch_src_dir = Path(code_sync["batch_dir"]) if code_sync.get("batch_dir") else openclaw_task_dir
                overlay_glue = _build_stage_overlay_map(batch_src_dir)
                b_tar_tmp = cache_dir / "batch_code.tar.gz.tmp"
                b_tar = cache_dir / "batch_code.tar.gz"
                await asyncio.to_thread(
                    _package_local_dir_to_tar,
                    batch_src_dir,
                    b_tar_tmp,
                    top_name="openclaw-task",
                    overlay_files=overlay_glue or None,
                )
                os.replace(b_tar_tmp, b_tar)

                v_tar: Optional[Path] = None
                if code_sync.get("verifier_dir"):
                    v_tar_tmp = cache_dir / "verifier_code.tar.gz.tmp"
                    v_tar = cache_dir / "verifier_code.tar.gz"
                    await asyncio.to_thread(
                        _package_local_dir_to_tar,
                        Path(code_sync["verifier_dir"]),
                        v_tar_tmp,
                        top_name="verifier",
                    )
                    os.replace(v_tar_tmp, v_tar)
            except Exception:
                shutil.rmtree(cache_dir, ignore_errors=True)
                raise
            finally:
                shutil.rmtree(prep_ws, ignore_errors=True)

            entry = {
                "cache_dir": cache_dir,
                "batch_tar": b_tar,
                "verifier_tar": v_tar,
                "provenance": copy.deepcopy(prov),
                "overlay_keys": sorted(overlay_glue.keys()),
            }
            _STAGE_CODE_BUNDLE_CACHE.put(cache_key, entry)
            return b_tar, v_tar, copy.deepcopy(prov), list(entry["overlay_keys"])

    remote_home = "/home/ma-user"
    remote_ws = f"{remote_home}/workspace"
    remote_batch_dir = f"{remote_ws}/code/batch"
    remote_verifier_dir = f"{remote_ws}/code/verifier"
    remote_mirror_root = f"{remote_ws}/obs_mirror"
    remote_stage_dir = f"{remote_mirror_root}/tasks/{ctx.case_id}/{ctx.node_id}/{attempt_dir}"
    remote_case_index = f"{remote_mirror_root}/tasks/{ctx.case_id}/case_index.json"
    remote_obs_cfg = f"{remote_ws}/.chain_obsutilconfig"
    remote_launcher = f"{remote_ws}/_chain_detached_run.py"

    try:
        # 0) Dynamically mint / reuse batch-scoped real API keys via settings/key_gen.yaml (TEAM-287)
        bundle = await resolve_stage_sandbox_bundle_async(ctx, sandbox_suffix=sandbox_suffix)
        timeout_sec, eff_max_ttl = resolve_stage_timeout_seconds(
            ctx.stage_params, max_ttl_seconds=bundle.max_ttl_seconds
        )
        bundle.max_ttl_seconds = eff_max_ttl
        bsum = bundle.sanitized_summary()
        log_lines.append(
            f"[hive-sandbox] MODEL_KEYS harness={bundle.harness_type} main_source={bsum.get('main_api_key_source')} "
            f"main_has_key={bsum.get('main_api_key_configured')} "
            f"sim_source={bsum.get('simulator_api_key_source')} "
            f"sim_has_key={bsum.get('simulator_api_key_configured')} "
            f"qc_source={bsum.get('qc_api_key_source')} "
            f"qc_has_key={bsum.get('qc_api_key_configured')} "
            f"cc_cfg={bsum.get('cc_settings_configured')} "
            f"agent_cfg={bsum.get('agent_config_configured')} "
            f"agent_path={bsum.get('agent_config_sandbox_path') or '-'} "
            f"suffix_api_keys={bsum.get('suffix_api_keys')}"
        )

        # 1) Prepare dual Git code sources & tarballs on host (batch+stage single-flight cached; Fail-Closed)
        batch_tar, verifier_tar, code_provenance, overlay_keys = await _prepare_stage_code_tars()
        if overlay_keys:
            log_lines.append(
                f"[hive-sandbox] overlaid chain/inline_qc runtime onto batch_code_source: {overlay_keys}"
            )

        # 2) Provision real Omni-Env cluster sandbox (smoothed create burst, steady-state concurrency untouched)
        client = create_cluster_sandbox_client(bundle)
        create_sem = _get_burst_semaphore("CHAIN_SANDBOX_CREATE_CONCURRENCY", DEFAULT_SANDBOX_CREATE_CONCURRENCY)
        if create_sem is not None:
            async with create_sem:
                actual_sandbox_id = await client.create_and_wait_ready(bundle, sandbox_id=proposed_sandbox_id)
        else:
            actual_sandbox_id = await client.create_and_wait_ready(bundle, sandbox_id=proposed_sandbox_id)
        log_lines.append(
            f"[hive-sandbox] READY sandbox_id={actual_sandbox_id} ingress={client.cluster_ingress_addr or 'sdk'}"
        )
        _emit_live_progress("", force=True)

        # 3) Ensure base directories and upload/unpack isolated batch code + optional verifier code
        mkdir_targets = [remote_ws, f"{remote_home}/.dsh", f"{remote_ws}/config"]
        if bundle.harness_type == "claude-code" or bundle.cc_settings:
            mkdir_targets.append(f"{remote_home}/.claude")
        if bundle.harness_type == "openclaw" or bundle.openclaw_settings:
            mkdir_targets.extend([f"{remote_home}/.openclaw", f"{remote_home}/.openclaw/agents", f"{remote_home}/.openclaw/workspace"])
        for rel_dir in bundle.agent_config_dirs:
            full_dir = f"{remote_home}/{rel_dir.lstrip('/')}"
            if full_dir not in mkdir_targets:
                mkdir_targets.append(full_dir)
        await client.exec_command(["mkdir", "-p", *mkdir_targets], timeout=30)

        upload_sem = _get_burst_semaphore("CHAIN_SANDBOX_UPLOAD_CONCURRENCY", DEFAULT_SANDBOX_UPLOAD_CONCURRENCY)
        if upload_sem is not None:
            async with upload_sem:
                await client.upload_file(batch_tar, f"{remote_ws}/batch_code.tar.gz")
                if verifier_tar is not None:
                    await client.upload_file(verifier_tar, f"{remote_ws}/verifier_code.tar.gz")
        else:
            await client.upload_file(batch_tar, f"{remote_ws}/batch_code.tar.gz")
            if verifier_tar is not None:
                await client.upload_file(verifier_tar, f"{remote_ws}/verifier_code.tar.gz")

        ex_batch = await client.exec_command(
            ["/bin/bash", "-c", _build_remote_extract_script(f"{remote_ws}/batch_code.tar.gz", remote_batch_dir)],
            timeout=120,
        )
        if ex_batch.exit_code != 0:
            raise HiveSandboxError(
                f"沙箱内解压 batch 代码包失败 (exit={ex_batch.exit_code}): {ex_batch.stderr[:400]}",
                error_code="SANDBOX_CODE_EXTRACT_FAILED",
            )

        has_remote_verifier = False
        if verifier_tar is not None:
            ex_ver = await client.exec_command(
                ["/bin/bash", "-c", _build_remote_extract_script(f"{remote_ws}/verifier_code.tar.gz", remote_verifier_dir)],
                timeout=120,
            )
            if ex_ver.exit_code != 0:
                raise HiveSandboxError(
                    f"沙箱内解压 verifier 代码包失败 (exit={ex_ver.exit_code}): {ex_ver.stderr[:400]}",
                    error_code="SANDBOX_VERIFIER_EXTRACT_FAILED",
                )
            has_remote_verifier = True

        # 4) Write & upload ephemeral harness agent configs & user_proxy_model.json (0600)
        cfg_dirs = [f"{remote_home}/.dsh", f"{remote_batch_dir}/configs"]
        if bundle.harness_type == "claude-code" or bundle.cc_settings:
            cfg_dirs.append(f"{remote_home}/.claude")
        if bundle.harness_type == "openclaw" or bundle.openclaw_settings:
            cfg_dirs.append(f"{remote_home}/.openclaw")
        for rel_p in bundle.agent_config_files:
            parent_rel = str(PurePosixPath(rel_p).parent)
            if parent_rel and parent_rel != ".":
                full_pdir = f"{remote_home}/{parent_rel.lstrip('/')}"
                if full_pdir not in cfg_dirs:
                    cfg_dirs.append(full_pdir)
        await client.exec_command(["mkdir", "-p", *cfg_dirs], timeout=30)
        local_dsh_cfg = tmp_host_dir / "dsh_settings.yaml"
        fd_dsh = os.open(local_dsh_cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd_dsh, "w", encoding="utf-8") as fp:
            yaml.safe_dump(bundle.dsh_settings, fp, allow_unicode=True, sort_keys=False)
        await client.upload_file(local_dsh_cfg, f"{remote_home}/.dsh/settings.yaml")

        if bundle.harness_type == "claude-code" or bundle.cc_settings:
            local_cc_cfg = tmp_host_dir / "cc_settings.json"
            fd_cc = os.open(local_cc_cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd_cc, "w", encoding="utf-8") as fp:
                json.dump(bundle.cc_settings, fp, ensure_ascii=False, indent=2)
            await client.upload_file(local_cc_cfg, f"{remote_home}/.claude/settings.json")
            log_lines.append(
                f"[hive-sandbox] uploaded ~/.claude/settings.json model={bsum.get('cc_model') or '?'} "
                f"base_url={bsum.get('cc_base_url') or '?'}"
            )

        async def _upload_openclaw_json(oc_payload: Mapping[str, Any], *, note: str = "") -> None:
            local_oc_cfg = tmp_host_dir / "openclaw.json"
            fd_oc = os.open(local_oc_cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd_oc, "w", encoding="utf-8") as fp:
                json.dump(dict(oc_payload), fp, ensure_ascii=False, indent=2)
            await client.upload_file(local_oc_cfg, f"{remote_home}/.openclaw/openclaw.json")
            await client.exec_command(["chmod", "600", f"{remote_home}/.openclaw/openclaw.json"], timeout=15)
            log_lines.append(
                f"[hive-sandbox] uploaded ~/.openclaw/openclaw.json{note} model={bsum.get('openclaw_model') or '?'} "
                f"base_url={bsum.get('openclaw_base_url') or '?'} port={bundle.openclaw_gateway_port}"
            )

        if bundle.harness_type == "openclaw" or bundle.openclaw_settings:
            await _upload_openclaw_json(bundle.openclaw_settings)

        async def _upload_rendered_agent_files(files_map: Mapping[str, str], *, note: str = "") -> None:
            if not files_map:
                return
            chmod_targets: list[str] = []
            for idx_af, (rel_dest, content_text) in enumerate(files_map.items()):
                clean_rel = str(rel_dest).lstrip("/")
                remote_dest = f"{remote_home}/{clean_rel}"
                local_tmp = tmp_host_dir / f"agent_cfg_{idx_af}_{PurePosixPath(clean_rel).name}"
                fd_af = os.open(local_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd_af, "w", encoding="utf-8") as fp:
                    fp.write(content_text)
                await client.upload_file(local_tmp, remote_dest)
                chmod_targets.append(remote_dest)
            if chmod_targets:
                await client.exec_command(["chmod", "600", *chmod_targets], timeout=15)
            log_lines.append(
                f"[hive-sandbox] uploaded {bundle.harness_type} agent config{note}: "
                f"{', '.join(chmod_targets)} model={bsum.get('agent_config_model') or '?'} "
                f"base_url={bsum.get('agent_config_base_url') or '?'}"
            )

        if bundle.agent_config_files:
            await _upload_rendered_agent_files(bundle.agent_config_files)

        local_proxy_cfg = tmp_host_dir / "user_proxy_model.json"
        fd_prx = os.open(local_proxy_cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd_prx, "w", encoding="utf-8") as fp:
            json.dump(bundle.user_proxy_model, fp, ensure_ascii=False, indent=2)
        await client.upload_file(local_proxy_cfg, f"{remote_batch_dir}/configs/user_proxy_model.json")

        # 4b) Optional in-sandbox loopback cc_mock_server.mjs bootstrap (aligns with hive.py :18555 mock)
        loopback_mock_port = _detect_in_sandbox_loopback_mock_port(bundle, ctx.stage_params)
        if loopback_mock_port:
            _here_m = Path(__file__).resolve()
            host_mock_script = (_here_m.parents[4] if len(_here_m.parents) > 4 else _here_m.parents[3]) / "llm_mock_server" / "cc_mock_server.mjs"
            if host_mock_script.is_file():
                remote_mock_script = f"{remote_ws}/_chain_cc_mock_server.mjs"
                remote_mock_log = f"{remote_ws}/_chain_cc_mock.log"
                remote_mock_pid_path = f"{remote_ws}/_chain_cc_mock.pid"
                await client.upload_file(host_mock_script, remote_mock_script)
                mock_boot_py = (
                    "import os, shutil, subprocess, sys, time, urllib.request\n"
                    f"port = {int(loopback_mock_port)}\n"
                    f"script = {remote_mock_script!r}\n"
                    f"log_p = {remote_mock_log!r}\n"
                    f"pid_p = {remote_mock_pid_path!r}\n"
                    "url = f'http://127.0.0.1:{port}/healthz'\n"
                    "def healthy():\n"
                    "    try:\n"
                    "        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
                    "        with opener.open(url, timeout=1.0) as r:\n"
                    "            return r.status == 200\n"
                    "    except Exception:\n"
                    "        return False\n"
                    "if healthy():\n"
                    "    print('MOCK_ALREADY_READY', port)\n"
                    "    sys.exit(0)\n"
                    "node_bin = shutil.which('node') or '/usr/local/node24/bin/node'\n"
                    "with open(log_p, 'wb') as lf:\n"
                    "    p = subprocess.Popen([node_bin, script, '--host', '127.0.0.1', '--port', str(port)], "
                    "stdin=subprocess.DEVNULL, stdout=lf, stderr=lf, start_new_session=True)\n"
                    "with open(pid_p, 'w', encoding='utf-8') as pf:\n"
                    "    pf.write(str(p.pid))\n"
                    "for _ in range(40):\n"
                    "    if healthy():\n"
                    "        print('MOCK_STARTED_READY', port, 'pid=' + str(p.pid))\n"
                    "        sys.exit(0)\n"
                    "    time.sleep(0.15)\n"
                    "print('MOCK_BOOT_TIMEOUT', port, file=sys.stderr)\n"
                    "sys.exit(1)\n"
                )
                boot_out = await client.exec_command(["python3", "-c", mock_boot_py], timeout=30)
                if boot_out.exit_code != 0:
                    raise HiveSandboxError(
                        f"沙箱内 cc_mock_server.mjs 启动失败 (port={loopback_mock_port}): {(boot_out.stderr or boot_out.stdout)[:400]}",
                        error_code="SANDBOX_MOCK_BOOT_FAILED",
                    )
                log_lines.append(
                    f"[hive-sandbox] in-sandbox cc_mock_server ready on http://127.0.0.1:{loopback_mock_port} "
                    f"({(boot_out.stdout or '').strip()})"
                )
                _emit_live_progress("")

        # 5) Optionally upload ephemeral 0600 obsutil config inside sandbox (NEVER -k in argv!)
        obs_creds = resolve_obs_runtime_credentials()
        has_remote_obs_cfg = False
        if obs_creds.has_inline_ak_sk:
            local_obs_cfg = tmp_host_dir / "obsutilconfig"
            fd_obs = os.open(local_obs_cfg, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd_obs, "w", encoding="utf-8") as fp:
                if obs_creds.endpoint:
                    fp.write(f"endpoint={obs_creds.endpoint}\n")
                fp.write(f"ak={obs_creds.ak}\n")
                fp.write(f"sk={obs_creds.sk}\n")
            await client.upload_file(local_obs_cfg, remote_obs_cfg)
            await client.exec_command(["chmod", "600", remote_obs_cfg], timeout=15)
            has_remote_obs_cfg = True

        # 6) Stage TEAM-279 four-path OBS inputs inside sandbox (per-case scoped for environments & skills)
        input_spec = copy.deepcopy(dict(ctx.input_spec or {}))
        batch_obs_inputs = _extract_batch_obs_inputs_from_db(ctx.batch_id)
        obs_inputs = {**batch_obs_inputs, **(input_spec.get("obs_inputs") or {})}
        task_cfg_doc: dict[str, Any] = {}
        if obs_inputs:
            input_spec["obs_inputs"] = obs_inputs
            obs_bin = bundle.s3_download_script or "/home/ma-user/obsutil/obsutil"
            cfg_flag = f" -config={shlex.quote(remote_obs_cfg)}" if has_remote_obs_cfg else ""

            task_cfg_obs = str(obs_inputs.get("task_config_obs") or input_spec.get("task_config_path") or "").strip()
            if task_cfg_obs.startswith("obs://"):
                staged_cfg_path = f"{remote_ws}/config/{ctx.case_id}.json"
                dl_cfg_res = await client.exec_command(
                    [
                        "/bin/bash",
                        "-c",
                        f"set -euo pipefail; mkdir -p {shlex.quote(remote_ws + '/config')} && "
                        f"{shlex.quote(obs_bin)} cp {shlex.quote(task_cfg_obs)} {shlex.quote(staged_cfg_path)} -f{cfg_flag}",
                    ],
                    timeout=180,
                )
                if dl_cfg_res.exit_code != 0:
                    raise HiveSandboxError(
                        f"沙箱内拉取 OBS 任务配置失败 (exit={dl_cfg_res.exit_code}): {(dl_cfg_res.stderr or dl_cfg_res.stdout)[:400]}",
                        error_code="SANDBOX_OBS_STAGE_FAILED",
                    )
                input_spec["task_config_path"] = staged_cfg_path
                # Download a local copy to inspect per-case environments & skills (avoids downloading 10k+ tasks!)
                local_staged_cfg = tmp_host_dir / "staged_task_config.json"
                if await client.download_file(staged_cfg_path, local_staged_cfg):
                    try:
                        parsed_cfg = json.loads(local_staged_cfg.read_text(encoding="utf-8"))
                        if isinstance(parsed_cfg, dict):
                            task_cfg_doc = parsed_cfg
                    except (OSError, ValueError):
                        task_cfg_doc = {}

            stage_cmds: list[str] = []

            # 6.1) agents_obs -> remote_batch_dir/<agent_dir_rel> (handles both .../agents and .../agents3 parent paths)
            agents_uri = str(obs_inputs.get("agents_obs") or "").strip()
            if agents_uri.startswith("obs://"):
                agent_dir_rel = str((task_cfg_doc.get("input_dir") or {}).get("agent_dir") or "agents").strip("/") or "agents"
                agents_uri_norm = agents_uri.rstrip("/")
                agents_leaf = agents_uri_norm.rsplit("/", 1)[-1]
                agent_dir_leaf = PurePosixPath(agent_dir_rel).name
                target_agent_dir = f"{remote_batch_dir}/{agent_dir_rel}"
                target_agent_parent = str(PurePosixPath(remote_batch_dir) / PurePosixPath(agent_dir_rel).parent)
                if agents_leaf == agent_dir_leaf:
                    stage_cmds.append(
                        f"mkdir -p {shlex.quote(target_agent_dir)} && "
                        f"{shlex.quote(obs_bin)} cp {shlex.quote(agents_uri_norm + '/')} {shlex.quote(target_agent_parent + '/')} -r -f{cfg_flag}"
                    )
                else:
                    agents_tmp = f"{remote_ws}/_staged_agents"
                    stage_cmds.append(
                        f"rm -rf {shlex.quote(agents_tmp)} && mkdir -p {shlex.quote(agents_tmp)} {shlex.quote(target_agent_dir)} && "
                        f"{shlex.quote(obs_bin)} cp {shlex.quote(agents_uri_norm + '/')} {shlex.quote(agents_tmp + '/')} -r -f{cfg_flag} && "
                        f"if [ -d {shlex.quote(agents_tmp + '/' + agents_leaf + '/' + agent_dir_leaf)} ]; then "
                        f"cp -af {shlex.quote(agents_tmp + '/' + agents_leaf + '/' + agent_dir_leaf)}/. {shlex.quote(target_agent_dir)}/; "
                        f"elif [ -d {shlex.quote(agents_tmp + '/' + agents_leaf)} ]; then "
                        f"cp -af {shlex.quote(agents_tmp + '/' + agents_leaf)}/. {shlex.quote(target_agent_dir)}/; "
                        f"else cp -af {shlex.quote(agents_tmp)}/. {shlex.quote(target_agent_dir)}/; fi && "
                        f"rm -rf {shlex.quote(agents_tmp)}"
                    )

            # 6.2) environments_obs -> per-case user_dir.path if declared in task config (matches hive.py)
            env_uri = str(obs_inputs.get("environments_obs") or "").strip()
            user_dir_cfg = (task_cfg_doc.get("input_dir") or {}).get("user_dir")
            user_rel_path = (
                str(user_dir_cfg.get("path") or "").strip()
                if isinstance(user_dir_cfg, Mapping)
                else str(user_dir_cfg or "").strip()
            ).strip("/")
            inferred_env_uri = ""
            if not env_uri and user_rel_path and ".." not in user_rel_path.split("/"):
                inferred_env_uri = infer_sibling_obs_dir_for_user_dir(
                    obs_inputs,
                    task_cfg_obs=task_cfg_obs,
                    user_rel_path=user_rel_path,
                )
                if inferred_env_uri:
                    env_uri = inferred_env_uri
                    log_lines.append(
                        f"[hive-sandbox] inferred sibling environments_obs from task_configs_obs: {env_uri}"
                    )
            if env_uri.startswith("obs://"):
                if user_rel_path and ".." not in user_rel_path.split("/"):
                    env_uri_norm = env_uri.rstrip("/")
                    sub_rel = user_rel_path
                    env_leaf = env_uri_norm.rsplit("/", 1)[-1]
                    if env_leaf and sub_rel.startswith(env_leaf + "/"):
                        sub_rel = sub_rel[len(env_leaf) + 1:]
                    target_parent = str(PurePosixPath(remote_batch_dir) / PurePosixPath(user_rel_path).parent)
                    stage_cmds.append(
                        f"mkdir -p {shlex.quote(target_parent)} && "
                        f"{shlex.quote(obs_bin)} cp {shlex.quote(env_uri_norm + '/' + sub_rel + '/')} {shlex.quote(target_parent + '/')} -r -f{cfg_flag}"
                    )
                else:
                    stage_cmds.append(
                        f"mkdir -p {shlex.quote(remote_batch_dir + '/environments')} && "
                        f"{shlex.quote(obs_bin)} cp {shlex.quote(env_uri.rstrip('/') + '/')} {shlex.quote(remote_batch_dir + '/')} -r -f{cfg_flag}"
                    )

            # 6.3) skills_obs -> per-case agents[*].skills if declared in task config (matches hive.py)
            skills_uri = str(obs_inputs.get("skills_obs") or "").strip()
            if skills_uri.startswith("obs://"):
                skill_dir_rel = str((task_cfg_doc.get("input_dir") or {}).get("skill_dir") or "skills").strip("/") or "skills"
                skills_dst = f"{remote_batch_dir}/{skill_dir_rel}"
                req_skills: list[str] = []
                for ag in task_cfg_doc.get("agents") or []:
                    if isinstance(ag, Mapping):
                        for sk in ag.get("skills") or []:
                            s = str(sk or "").strip().strip("/")
                            if s and ".." not in s.split("/") and s not in req_skills:
                                req_skills.append(s)
                if req_skills:
                    stage_cmds.append(f"mkdir -p {shlex.quote(skills_dst)}")
                    skills_base = skills_uri.rstrip("/")
                    for sk in req_skills:
                        sk_parent = str(PurePosixPath(skills_dst) / PurePosixPath(sk).parent)
                        stage_cmds.append(
                            f"mkdir -p {shlex.quote(sk_parent)} && "
                            f"{shlex.quote(obs_bin)} cp {shlex.quote(skills_base + '/' + sk + '/')} {shlex.quote(sk_parent + '/')} -r -f -u{cfg_flag}"
                        )
                else:
                    stage_cmds.append(
                        f"mkdir -p {shlex.quote(skills_dst)} && "
                        f"{shlex.quote(obs_bin)} cp {shlex.quote(skills_uri.rstrip('/') + '/')} {shlex.quote(remote_batch_dir + '/')} -r -f{cfg_flag}"
                    )

            if stage_cmds:
                st_res = await client.exec_command(
                    ["/bin/bash", "-c", "set -euo pipefail; " + " && ".join(stage_cmds)],
                    timeout=600,
                )
                if st_res.exit_code != 0:
                    inferred_hint = (
                        f"（批次未显式配置 environments_obs，已自动尝试从 task_configs_obs 同级目录拉取 "
                        f"{inferred_env_uri}；若 environments 位于其他 OBS 路径，请在新建链式任务时显式填写 environments_obs）"
                        if inferred_env_uri
                        else ""
                    )
                    raise HiveSandboxError(
                        f"沙箱内拉取 OBS 任务输入失败 (exit={st_res.exit_code}){inferred_hint}: {(st_res.stderr or st_res.stdout)[:400]}",
                        error_code="SANDBOX_OBS_STAGE_FAILED",
                    )
                log_lines.append("[hive-sandbox] OBS inputs staged in sandbox")

        # 6b) Stage upstream artifacts for heterogeneous cross-sandbox verify_only / multi-stage runs
        upstream_info = (ctx.upstream_context or {}).get("upstream")
        if isinstance(upstream_info, Mapping):
            up_node = str(upstream_info.get("node_id") or "").strip()
            up_att = upstream_info.get("attempt")
            if up_node and isinstance(up_att, int) and up_att >= 1:
                up_att_dir = format_attempt_dir(up_att)
                local_up_dir = mirror_root / "tasks" / ctx.case_id / up_node / up_att_dir
                remote_up_dir = f"{remote_mirror_root}/tasks/{ctx.case_id}/{up_node}/{up_att_dir}"
                if local_up_dir.is_dir():
                    for rel_f in sorted(local_up_dir.rglob("*")):
                        if rel_f.is_file():
                            rel_posix = rel_f.relative_to(local_up_dir).as_posix()
                            await client.upload_file(rel_f, f"{remote_up_dir}/{rel_posix}")
                    log_lines.append(f"[hive-sandbox] staged upstream local artifacts: {up_node}/{up_att_dir}")
                elif str(upstream_info.get("obs_uri") or "").startswith("obs://"):
                    obs_bin = bundle.s3_download_script or "/home/ma-user/obsutil/obsutil"
                    cfg_flag = f" -config={shlex.quote(remote_obs_cfg)}" if has_remote_obs_cfg else ""
                    up_parent = f"{remote_mirror_root}/tasks/{ctx.case_id}/{up_node}"
                    up_obs = str(upstream_info["obs_uri"]).rstrip("/") + "/"
                    up_cmd = (
                        f"mkdir -p {shlex.quote(up_parent)} && "
                        f"{shlex.quote(obs_bin)} cp {shlex.quote(up_obs)} {shlex.quote(up_parent + '/')} -r -f{cfg_flag}"
                    )
                    up_res = await client.exec_command(["/bin/bash", "-c", up_cmd], timeout=300)
                    if up_res.exit_code == 0:
                        log_lines.append(f"[hive-sandbox] staged upstream OBS artifacts: {up_obs}")

        # 7) Build sanitized stage_spec.json (ZERO plaintext secrets) and run detached + live polling (TEAM-294)
        eff_stage_params = copy.deepcopy(dict(ctx.stage_params or {}))
        eff_stage_params["execution_backend"] = "hive_sandbox"
        eff_stage_params.setdefault("scheme_preset", bundle.scheme_preset)
        eff_stage_params["timeout_seconds"] = timeout_sec
        eff_stage_params.setdefault(
            "query_timeout_seconds",
            max(15, bundle.max_ttl_seconds - QUERY_TIMEOUT_MARGIN_SECONDS)
            if bundle.max_ttl_seconds > QUERY_TIMEOUT_MARGIN_SECONDS
            else max(15, timeout_sec),
        )
        if not eff_stage_params.get("produce_driver") and str(input_spec.get("task_config_path") or "").strip():
            eff_stage_params["produce_driver"] = "harness_automation"

        # 6c) Finalize OpenClaw agent pre-registration from staged task_cfg_doc & start OpenClaw Gateway (TEAM-298)
        if bundle.harness_type == "openclaw":
            discovered_oc_agents: list[str] = []
            for ag in task_cfg_doc.get("agents") or []:
                if isinstance(ag, Mapping):
                    aname = str(ag.get("name") or "").strip()
                    if aname and aname not in discovered_oc_agents:
                        discovered_oc_agents.append(aname)
            task_gw_port = _extract_gateway_port_from_ws_url(
                task_cfg_doc.get("gateway_ws_url"),
                default_port=bundle.openclaw_gateway_port,
            )
            if discovered_oc_agents or task_gw_port != bundle.openclaw_gateway_port:
                bundle.openclaw_gateway_port = task_gw_port
                bundle.openclaw_settings = _build_openclaw_settings_overlay(
                    base_openclaw_settings=bundle.openclaw_settings,
                    user_proxy_model=bundle.user_proxy_model,
                    model_slots=dict(getattr(ctx, "model_slots", None) or {}),
                    gateway_port=task_gw_port,
                    oc_agent_names=discovered_oc_agents,
                    home=remote_home,
                )
                await _upload_openclaw_json(bundle.openclaw_settings, note=f" (agents={discovered_oc_agents})")

            _pdriver = str(eff_stage_params.get("produce_driver") or "auto").strip().lower()
            _has_task_cfg = bool(
                str(
                    eff_stage_params.get("task_config_path")
                    or input_spec.get("task_config_path")
                    or obs_inputs.get("task_config_obs")
                    or ""
                ).strip()
            )
            should_start_oc_gateway = (
                ctx.execution_mode in ("produce_and_verify", "produce_only")
                and not bool(eff_stage_params.get("skip_openclaw_gateway"))
                and (
                    bool(eff_stage_params.get("start_openclaw_gateway"))
                    or (
                        not eff_stage_params.get("produce_command")
                        and (
                            _pdriver in ("harness_automation", "openclaw")
                            or (_pdriver == "auto" and _has_task_cfg)
                        )
                    )
                )
            )
            if should_start_oc_gateway:
                gw_poll_ov = eff_stage_params.get("openclaw_gateway_poll_interval")
                remote_gateway_log = await _start_openclaw_gateway_in_sandbox(
                    client,
                    bundle=bundle,
                    remote_ws=remote_ws,
                    log_lines=log_lines,
                    poll_interval_override=float(gw_poll_ov) if gw_poll_ov not in (None, "") else None,
                )
                _emit_live_progress("")

        # 6d) Post-task-config overlay for opencode (per-agent prompts), openclaw-tui (agent pre-registration,
        # NO gateway), and JiuwenSwarm gateway lifecycle (TEAM-340)
        remote_jw_gateway_pid = ""
        if bundle.harness_type == "opencode" and task_cfg_doc:
            re_rendered = _render_harness_agent_configs(
                harness_type="opencode",
                base_agent_cfg=bundle.base_agent_config,
                user_proxy_model=bundle.user_proxy_model,
                model_slots=dict(getattr(ctx, "model_slots", None) or {}),
                task_cfg_doc=task_cfg_doc,
                home=remote_home,
            )
            if re_rendered is not None:
                bundle.agent_config_files = re_rendered.all_files()
                await _upload_rendered_agent_files(bundle.agent_config_files, note=" (with task prompts)")
        elif bundle.harness_type == "openclaw-tui" and task_cfg_doc:
            discovered_tui_agents: list[str] = []
            for ag in task_cfg_doc.get("agents") or []:
                if isinstance(ag, Mapping):
                    aname = str(ag.get("name") or "").strip()
                    if aname and aname not in discovered_tui_agents:
                        discovered_tui_agents.append(aname)
            if discovered_tui_agents:
                re_rendered = _render_harness_agent_configs(
                    harness_type="openclaw-tui",
                    base_agent_cfg=bundle.base_agent_config,
                    user_proxy_model=bundle.user_proxy_model,
                    model_slots=dict(getattr(ctx, "model_slots", None) or {}),
                    home=remote_home,
                    openclaw_overlay_fn=_build_openclaw_settings_overlay,
                    openclaw_gateway_port=bundle.openclaw_gateway_port,
                    oc_agent_names=discovered_tui_agents,
                )
                if re_rendered is not None:
                    bundle.agent_config_files = re_rendered.all_files()
                    await _upload_rendered_agent_files(
                        bundle.agent_config_files, note=f" (tui agents={discovered_tui_agents})"
                    )
        elif bundle.harness_type in JIUWENSWARM_HARNESSES:
            _jw_pdriver = str(eff_stage_params.get("produce_driver") or "auto").strip().lower()
            _jw_has_task_cfg = bool(
                str(
                    eff_stage_params.get("task_config_path")
                    or input_spec.get("task_config_path")
                    or obs_inputs.get("task_config_obs")
                    or ""
                ).strip()
            )
            should_start_jw_gateway = (
                ctx.execution_mode in ("produce_and_verify", "produce_only")
                and not bool(eff_stage_params.get("skip_jiuwenswarm_gateway"))
                and (
                    bool(eff_stage_params.get("start_jiuwenswarm_gateway"))
                    or (
                        not eff_stage_params.get("produce_command")
                        and (
                            _jw_pdriver in ("harness_automation", *JIUWENSWARM_HARNESSES)
                            or (_jw_pdriver == "auto" and _jw_has_task_cfg)
                        )
                    )
                )
            )
            if should_start_jw_gateway:
                jw_poll_ov = eff_stage_params.get("jiuwenswarm_gateway_poll_interval")
                remote_gateway_log, remote_jw_gateway_pid = await _start_jiuwenswarm_gateway_in_sandbox(
                    client,
                    bundle=bundle,
                    remote_home=remote_home,
                    remote_ws=remote_ws,
                    log_lines=log_lines,
                    poll_interval_override=float(jw_poll_ov) if jw_poll_ov not in (None, "") else None,
                )
                _emit_live_progress("")

        eff_verifier_cfg = copy.deepcopy(dict(ctx.verifier_config or {}))
        if has_remote_verifier:
            eff_verifier_cfg["verifier_dir"] = remote_verifier_dir

        remote_spec_payload = {
            "batch_id": ctx.batch_id,
            "case_id": ctx.case_id,
            "stage_index": ctx.stage_index,
            "node_id": ctx.node_id,
            "attempt": ctx.attempt,
            "execution_mode": ctx.execution_mode,
            "harness_type": ctx.harness_type,
            "specialty": ctx.specialty,
            "image_name": bundle.image,
            "sandbox_type": bundle.sandbox_type,
            "queue_id": ctx.queue_id,
            "sandbox_id": actual_sandbox_id,
            "obs_root": ctx.obs_root,
            "stage_obs_uri": ctx.stage_obs_uri.rstrip("/"),
            "traj_uuid": ctx.traj_uuid,
            "local_artifact_root": remote_mirror_root,
            "sandbox_workspace": f"{remote_ws}/run",
            "batch_code_source": ctx.batch_code_source,
            "verifier_code_source": ctx.verifier_code_source,
            "resolved_batch_code_dir": remote_batch_dir,
            "resolved_verifier_code_dir": remote_verifier_dir if has_remote_verifier else "",
            "code_sources_provenance": code_provenance,
            "model_slots": ctx.model_slots,
            "verifier_config": eff_verifier_cfg,
            "stage_params": eff_stage_params,
            "input_spec": input_spec,
            "upstream_context": ctx.upstream_context,
        }
        local_spec_file = tmp_host_dir / "stage_spec.json"
        local_spec_file.write_text(json.dumps(remote_spec_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        remote_spec_path = f"{remote_ws}/stage_spec.json"
        await client.upload_file(local_spec_file, remote_spec_path)

        local_launcher = tmp_host_dir / "_chain_detached_run.py"
        local_launcher.write_text(_DETACHED_RUNNER_SCRIPT, encoding="utf-8")
        await client.upload_file(local_launcher, remote_launcher)

        run_env: dict[str, str] = {
            "BATCH_CODE_DIR": remote_batch_dir,
            "INLINE_QC_RUNTIME_DIR": remote_batch_dir,
            "INLINE_QC_MODEL_ROUTES": f"{remote_batch_dir}/configs/user_proxy_model.json",
            "HIVE_CHAIN_SANDBOX_ID": actual_sandbox_id,
            "HIVE_CHAIN_BATCH_ID": ctx.batch_id,
            "HIVE_CHAIN_CASE_ID": ctx.case_id,
            "HIVE_CHAIN_NODE_ID": ctx.node_id,
            "HIVE_CHAIN_STAGE_INDEX": str(ctx.stage_index),
            "HIVE_CHAIN_ATTEMPT": str(ctx.attempt),
            "PYTHONUNBUFFERED": "1",
        }
        if has_remote_verifier:
            run_env["VERIFIER_CODE_DIR"] = remote_verifier_dir
        if has_remote_obs_cfg:
            run_env["CHAIN_OBSUTIL_CONFIG_PATH"] = remote_obs_cfg
        if bundle.harness_type == "openclaw":
            run_env["CHAIN_OPENCLAW_GATEWAY_PORT"] = str(int(bundle.openclaw_gateway_port or DEFAULT_OPENCLAW_GATEWAY_PORT))
            if remote_gateway_log:
                run_env["CHAIN_OPENCLAW_GATEWAY_LOG"] = remote_gateway_log

        try:
            exec_res, live_runner_text = await _run_detached_stage_and_poll(
                client,
                remote_launcher=remote_launcher,
                remote_ws=remote_ws,
                remote_batch_dir=remote_batch_dir,
                remote_spec_path=remote_spec_path,
                remote_stage_dir=remote_stage_dir,
                local_stage_dir=local_stage_dir,
                run_env=run_env,
                timeout_sec=timeout_sec,
                poll_interval=poll_interval,
                log_lines=log_lines,
                emit_live_progress=_emit_live_progress,
            )
        finally:
            if remote_jw_gateway_pid:
                await _stop_jiuwenswarm_gateway_in_sandbox(
                    client, gateway_pid_path=remote_jw_gateway_pid, log_lines=log_lines
                )
            if has_remote_obs_cfg:
                try:
                    await client.exec_command(["rm", "-f", remote_obs_cfg], timeout=15)
                except Exception:
                    pass

        if exec_res.stdout:
            log_lines.append("[sandbox:stdout]\n" + redact_obs_text(exec_res.stdout[-4000:]))
        if exec_res.stderr:
            log_lines.append("[sandbox:stderr]\n" + redact_obs_text(exec_res.stderr[-4000:]))

        # 8) Pull ALL cross-cut stage artifacts back to host obs_mirror BEFORE closing sandbox
        pull_files = [
            "result.json",
            "node_meta.json",
            "stage_context.json",
            "stage.log",
            "checkpoint-rollout.json",
            "qc_report.json",
            "rollout/trajectory.json",
            "rollout/verified_trajectory.jsonl",
        ]
        # Dynamically discover rollout/workspace/* and verifier_work/* outputs inside remote_stage_dir
        list_py = (
            "import json,os; "
            f"root={remote_stage_dir!r}; "
            "out=[]; "
            "\nfor dp,_,fns in (os.walk(root) if os.path.isdir(root) else []):\n"
            "  for fn in sorted(fns):\n"
            "    p=os.path.join(dp,fn)\n"
            "    rel=os.path.relpath(p,root).replace(os.sep,'/')\n"
            "    if os.path.getsize(p)<=32*1024*1024: out.append(rel)\n"
            "print('__CHAIN_STAGE_FILES__'+json.dumps(sorted(out)[:200]))"
        )
        list_res = await client.exec_command(["python3", "-c", list_py], timeout=30)
        if list_res.exit_code == 0 and "__CHAIN_STAGE_FILES__" in (list_res.stdout or ""):
            for ln in (list_res.stdout or "").splitlines():
                pos = ln.find("__CHAIN_STAGE_FILES__")
                if pos >= 0:
                    try:
                        discovered = json.loads(ln[pos + len("__CHAIN_STAGE_FILES__") :].strip())
                        if isinstance(discovered, list):
                            for item in discovered:
                                rel_item = str(item or "").strip().lstrip("/")
                                if rel_item and ".." not in rel_item.split("/") and rel_item not in pull_files:
                                    pull_files.append(rel_item)
                    except ValueError:
                        pass

        for rel in pull_files:
            await client.download_file(f"{remote_stage_dir}/{rel}", local_stage_dir / rel)
        if remote_gateway_log:
            try:
                await client.download_file(remote_gateway_log, local_stage_dir / "logs" / "gateway.log")
            except Exception:
                pass
        await client.download_file(remote_case_index, local_case_index)

        receipt_file = local_stage_dir / "result.json"
        if receipt_file.is_file():
            try:
                receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                receipt = {}
        if receipt:
            sanitized_bundle = bundle.sanitized_summary()
            receipt["sandbox_bundle"] = sanitized_bundle
            if client.cluster_ingress_addr:
                receipt["cluster_ingress_addr"] = client.cluster_ingress_addr
            if code_provenance and not receipt.get("code_sources_provenance"):
                receipt["code_sources_provenance"] = code_provenance
            stage_log_body = ""
            stage_log_fp = local_stage_dir / "stage.log"
            if stage_log_fp.is_file():
                try:
                    stage_log_body = stage_log_fp.read_text(encoding="utf-8", errors="replace")[-16000:]
                except OSError:
                    stage_log_body = ""
            combined_stage_logs = "\n".join(
                p for p in (stage_log_body, exec_res.stdout[-4000:] if exec_res.stdout else "", exec_res.stderr[-4000:] if exec_res.stderr else "") if p
            )
            if str(receipt.get("decision") or "").strip().lower() == "error" and (receipt.get("error_message") or combined_stage_logs):
                enriched_code, enriched_msg = enrich_sandbox_stage_error(
                    str(receipt.get("error") or ""),
                    str(receipt.get("error_message") or ""),
                    image_name=bundle.image,
                    logs_text=combined_stage_logs,
                    model_base_url=str(sanitized_bundle.get("model_base_url") or ""),
                )
                if enriched_code != str(receipt.get("error") or "") or enriched_msg != str(receipt.get("error_message") or ""):
                    receipt["error"] = enriched_code
                    receipt["error_message"] = enriched_msg
                    if isinstance(receipt.get("stages"), dict) and isinstance(receipt["stages"].get("produce"), dict):
                        receipt["stages"]["produce"]["error_code"] = enriched_code
                        receipt["stages"]["produce"]["error"] = enriched_msg
            receipt_file.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        elif exec_res.exit_code != 0:
            raise HiveSandboxError(
                f"沙箱内阶段运行失败 (exit={exec_res.exit_code}): {(exec_res.stderr or exec_res.stdout)[:400]}",
                error_code="SANDBOX_RUNNER_NONZERO_EXIT",
            )
        else:
            raise HiveSandboxError(
                "沙箱执行结束但未回收到 result.json 收据",
                error_code="SANDBOX_RECEIPT_MISSING",
            )

        # 9) Upload real artifacts to OBS (enabled by default in hive_sandbox unless explicitly disabled)
        upload_mode = resolve_obs_upload_mode(
            effective_runner_mode="hive_sandbox",
            stage_params=ctx.stage_params,
        )
        case_index_obs_uri = f"{ctx.obs_root.rstrip('/')}/tasks/{ctx.case_id}/case_index.json"
        obs_upload_report = await upload_stage_artifacts_to_obs(
            stage_artifact_dir=local_stage_dir,
            stage_obs_uri=ctx.stage_obs_uri,
            case_index_local_path=local_case_index if local_case_index.is_file() else None,
            case_index_obs_uri=case_index_obs_uri,
            upload_mode=upload_mode,
        )
        receipt["obs_upload"] = obs_upload_report.to_dict()
        receipt_file.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if upload_mode == "required" and obs_upload_report.status != "succeeded":
            failure_code = obs_upload_report.error_code or "OBS_UPLOAD_FAILED"
            failure_msg = obs_upload_report.error or "阶段产物上传 OBS 失败"

    except HiveSandboxError as exc:
        failure_code = exc.error_code
        failure_msg = str(exc)
    except Exception as exc:
        failure_code = getattr(exc, "error_code", "") or "HIVE_SANDBOX_EXCEPTION"
        failure_msg = redact_obs_text(f"{type(exc).__name__}: {exc}")
    finally:
        # HARD GUARANTEE: release cluster sandbox AND wipe all host temp secrets unconditionally!
        if client is not None:
            if remote_mock_pid_path:
                try:
                    await client.exec_command(
                        [
                            "/bin/bash",
                            "-c",
                            f"if [ -f {shlex.quote(remote_mock_pid_path)} ]; then "
                            f"p=$(cat {shlex.quote(remote_mock_pid_path)} 2>/dev/null || true); "
                            "if [ -n \"$p\" ]; then kill -TERM -- -\"$p\" \"$p\" 2>/dev/null || true; fi; "
                            f"rm -f {shlex.quote(remote_mock_pid_path)}; fi",
                        ],
                        timeout=10,
                    )
                except Exception:
                    pass
            if remote_gateway_log:
                try:
                    gw_pid_path = f"{remote_ws}/logs/gateway.pid"
                    if not (local_stage_dir / "logs" / "gateway.log").is_file():
                        await client.download_file(remote_gateway_log, local_stage_dir / "logs" / "gateway.log")
                    await client.exec_command(
                        [
                            "/bin/bash",
                            "-c",
                            f"if [ -f {shlex.quote(gw_pid_path)} ]; then "
                            f"p=$(cat {shlex.quote(gw_pid_path)} 2>/dev/null || true); "
                            "if [ -n \"$p\" ]; then kill -TERM -- -\"$p\" \"$p\" 2>/dev/null || true; fi; fi",
                        ],
                        timeout=10,
                    )
                except Exception:
                    pass
            try:
                await client.close()
                log_lines.append(f"[hive-sandbox] RELEASED sandbox_id={actual_sandbox_id}")
            except Exception as close_exc:
                log_lines.append(f"[hive-sandbox] CLOSE_WARN sandbox_id={actual_sandbox_id}: {close_exc}")
        released_at = _utc_now_iso()
        shutil.rmtree(tmp_host_dir, ignore_errors=True)

    if failure_code and not receipt:
        receipt, fail_log_path = _persist_cluster_failure_artifacts(
            mirror_root=mirror_root,
            ctx=ctx,
            sandbox_id=actual_sandbox_id,
            bundle=bundle,
            error_code=failure_code,
            error_message=failure_msg,
            log_lines=log_lines,
        )
        # Preserve harvested timeout / failure evidence in OBS when upload is enabled
        try:
            fail_upload_mode = resolve_obs_upload_mode(
                effective_runner_mode="hive_sandbox",
                stage_params=ctx.stage_params,
            )
            if fail_upload_mode != "disabled" and local_stage_dir.is_dir():
                fail_case_index_obs = f"{ctx.obs_root.rstrip('/')}/tasks/{ctx.case_id}/case_index.json"
                fail_upload = await upload_stage_artifacts_to_obs(
                    stage_artifact_dir=local_stage_dir,
                    stage_obs_uri=ctx.stage_obs_uri,
                    case_index_local_path=local_case_index if local_case_index.is_file() else None,
                    case_index_obs_uri=fail_case_index_obs,
                    upload_mode="best_effort",
                )
                receipt["obs_upload"] = fail_upload.to_dict()
                (local_stage_dir / "result.json").write_text(
                    json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
        except Exception:
            pass
        return {
            "sandbox_id": actual_sandbox_id,
            "sandbox_released": True,
            "sandbox_released_at": released_at,
            "verdict": "error",
            "receipt": receipt,
            "logs_text": Path(fail_log_path).read_text(encoding="utf-8", errors="replace"),
            "log_file_path": fail_log_path,
            "error_code": failure_code,
            "error_message": failure_msg,
        }

    log_file = local_stage_dir / "stage.log"
    logs_text = ""
    if log_file.is_file():
        logs_text = redact_obs_text(log_file.read_text(encoding="utf-8", errors="replace")[-16000:])
    if log_lines:
        prefix = "\n".join(redact_obs_text(ln) for ln in log_lines)
        logs_text = (prefix + "\n" + logs_text).strip()[-16000:]

    if failure_code:
        # Artifact receipt existed but required OBS upload failed -> Fail-Closed
        receipt["status"] = "failed"
        receipt["decision"] = "error"
        receipt["error"] = failure_code
        receipt["error_message"] = failure_msg
        (local_stage_dir / "result.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        verdict = "error"
        error_code = failure_code
        error_message = failure_msg
    else:
        raw_dec = str(receipt.get("decision") or "error").strip().lower()
        verdict = raw_dec if raw_dec in ("pass", "reject", "error") else "error"
        error_code = str(receipt.get("error") or "")
        error_message = str(receipt.get("error_message") or "")
        if verdict == "error" and (error_message or logs_text):
            enriched_code, enriched_msg = enrich_sandbox_stage_error(
                error_code,
                error_message,
                image_name=bundle.image,
                logs_text=logs_text,
                model_base_url=str(bundle.sanitized_summary().get("model_base_url") or ""),
            )
            if enriched_code != error_code or enriched_msg != error_message:
                error_code, error_message = enriched_code, enriched_msg
                receipt["error"] = error_code
                receipt["error_message"] = error_message
                if isinstance(receipt.get("stages"), dict) and isinstance(receipt["stages"].get("produce"), dict):
                    receipt["stages"]["produce"]["error_code"] = error_code
                    receipt["stages"]["produce"]["error"] = error_message
                (local_stage_dir / "result.json").write_text(
                    json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )

    return {
        "sandbox_id": actual_sandbox_id,
        "sandbox_released": True,
        "sandbox_released_at": released_at,
        "verdict": verdict,
        "receipt": receipt,
        "logs_text": logs_text,
        "log_file_path": str(log_file) if log_file.is_file() else "",
        "error_code": error_code,
        "error_message": error_message,
    }
