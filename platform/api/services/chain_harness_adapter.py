"""Unified runtime Harness config adapter for HIVE native streaming chains (TEAM-340).

Aligns 1:1 with ``reference-hive:8087`` (``platform/settings/harness_config.json``,
``platform/settings/field_mappings.json``, ``platform/api/routers/instances.py``,
and ``openclaw-hive/prepare_config.py``) so ALL 13 listable Harnesses plus legacy
``jiuwenswarm`` receive properly rendered, dynamically credentialed, 0600-uploaded
agent configuration files inside Omni-Env sandboxes:

1. ``openclaw``            -> ``~/.openclaw/openclaw.json`` (with OpenClaw gateway)
2. ``openclaw-tui``        -> ``~/.openclaw/openclaw.json`` (no gateway)
3. ``hermes``              -> ``~/.hermes/config.yaml``
4. ``claude-code``         -> ``~/.claude/settings.json``
5. ``jiuwenswarm-dev``     -> ``~/.jiuwenswarm/config/config.yaml`` (with JiuwenSwarm gateway)
6. ``jiuwenswarm-xiaoyi``  -> ``~/.jiuwenswarm/config/config.yaml`` (with JiuwenSwarm gateway)
7. ``openjiuwen``          -> ``~/.openjiuwen/openjiuwen.json``
8. ``opencode``            -> ``~/.config/opencode/opencode.json`` (with per-agent prompt)
9. ``codex``               -> ``~/.codex/config.toml``
10. ``pi``                 -> ``~/.pi/agent/models.json``
11. ``grok``               -> ``~/.grok/config.toml``
12. ``dsh``                -> ``~/.dsh/settings.yaml``
13. ``taichu``             -> ``~/taichu/configs/.taichu.json`` + ``.taichu.<agent>.json``
(legacy) ``jiuwenswarm``   -> ``~/.jiuwenswarm/config/config.yaml`` (with JiuwenSwarm gateway)
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any, Callable, Mapping, Optional

import yaml

try:  # Python 3.11+
    import tomllib as _toml_reader  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - Python 3.9/3.10 fallback
    try:
        import tomli as _toml_reader  # type: ignore[import-not-found]
    except ImportError:
        _toml_reader = None  # type: ignore[assignment]

try:
    import tomli_w as _toml_writer  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - minimal test env fallback
    _toml_writer = None  # type: ignore[assignment]


ALL_LISTABLE_HARNESSES: tuple[str, ...] = (
    "openclaw",
    "openclaw-tui",
    "hermes",
    "claude-code",
    "jiuwenswarm-dev",
    "jiuwenswarm-xiaoyi",
    "openjiuwen",
    "opencode",
    "codex",
    "pi",
    "grok",
    "dsh",
    "taichu",
)

JIUWENSWARM_HARNESSES: frozenset[str] = frozenset({
    "jiuwenswarm",
    "jiuwenswarm-dev",
    "jiuwenswarm-xiaoyi",
})

SANDBOX_HARNESS_ALIASES: dict[str, str] = {
    "lego": "dsh",
    "ds": "dsh",
    "deepseek": "dsh",
    "deepseek-harness": "dsh",
    "cc": "claude-code",
    "claudecode": "claude-code",
    "claude_code": "claude-code",
    "claude-code": "claude-code",
    "oc": "openclaw",
    "openclaw": "openclaw",
    "openclaw_tui": "openclaw-tui",
    "openclaw-tui": "openclaw-tui",
    "jiuwen": "openjiuwen",
    "openjiuwen": "openjiuwen",
    "jiuwenswarm_dev": "jiuwenswarm-dev",
    "jiuwenswarm-dev": "jiuwenswarm-dev",
    "jiuwenswarm_xiaoyi": "jiuwenswarm-xiaoyi",
    "jiuwenswarm-xiaoyi": "jiuwenswarm-xiaoyi",
    "jiuwenswarm": "jiuwenswarm",
    "tai-chu": "taichu",
    "taichu": "taichu",
}

_PLACEHOLDER_KEY_VALUES = frozenset({
    "",
    "dummy",
    "placeholder",
    "changeme",
    "keys",
    "key",
    "sk-key",
    "sk-xxx",
    "sk-xxxxx",
    "sk-xxxxxx",
    "sk-xxxxxxxx",
    "sk-test",
    "sk-placeholder",
    "sk-dummy",
    "your-api-key",
    "your_api_key",
    "your-token",
    "replace-with-api-key",
    "replace_me",
    "xxxx",
    "xxx",
    "todo",
    "test",
    "none",
    "null",
})


@dataclass(frozen=True)
class HarnessRuntimeSpec:
    harness_type: str
    agent_config: str
    fmt: str  # "json" | "yaml" | "toml"
    sandbox_rel_path: str
    mkdir_rel_dirs: tuple[str, ...]
    needs_gateway: str = ""  # "" | "openclaw" | "jiuwenswarm"


HARNESS_RUNTIME_SPECS: dict[str, HarnessRuntimeSpec] = {
    "openclaw": HarnessRuntimeSpec(
        harness_type="openclaw",
        agent_config="openclaw.json",
        fmt="json",
        sandbox_rel_path=".openclaw/openclaw.json",
        mkdir_rel_dirs=(".openclaw", ".openclaw/agents", ".openclaw/workspace"),
        needs_gateway="openclaw",
    ),
    "openclaw-tui": HarnessRuntimeSpec(
        harness_type="openclaw-tui",
        agent_config="openclaw_tui.json",
        fmt="json",
        sandbox_rel_path=".openclaw/openclaw.json",
        mkdir_rel_dirs=(".openclaw", ".openclaw/agents", ".openclaw/workspace"),
        needs_gateway="",
    ),
    "hermes": HarnessRuntimeSpec(
        harness_type="hermes",
        agent_config="hermes_config.yaml",
        fmt="yaml",
        sandbox_rel_path=".hermes/config.yaml",
        mkdir_rel_dirs=(".hermes",),
        needs_gateway="",
    ),
    "claude-code": HarnessRuntimeSpec(
        harness_type="claude-code",
        agent_config="cc_settings.json",
        fmt="json",
        sandbox_rel_path=".claude/settings.json",
        mkdir_rel_dirs=(".claude",),
        needs_gateway="",
    ),
    "jiuwenswarm-dev": HarnessRuntimeSpec(
        harness_type="jiuwenswarm-dev",
        agent_config="jw_dev_config.yaml",
        fmt="yaml",
        sandbox_rel_path=".jiuwenswarm/config/config.yaml",
        mkdir_rel_dirs=(
            ".jiuwenswarm/config",
            ".jiuwenswarm/service_default/agent_default/agent/jiuwenclaw_workspace",
        ),
        needs_gateway="jiuwenswarm",
    ),
    "jiuwenswarm-xiaoyi": HarnessRuntimeSpec(
        harness_type="jiuwenswarm-xiaoyi",
        agent_config="jw_xiaoyi_config.yaml",
        fmt="yaml",
        sandbox_rel_path=".jiuwenswarm/config/config.yaml",
        mkdir_rel_dirs=(".jiuwenswarm/config", ".jiuwenswarm/agent/workspace"),
        needs_gateway="jiuwenswarm",
    ),
    "jiuwenswarm": HarnessRuntimeSpec(
        harness_type="jiuwenswarm",
        agent_config="jw_config.yaml",
        fmt="yaml",
        sandbox_rel_path=".jiuwenswarm/config/config.yaml",
        mkdir_rel_dirs=(".jiuwenswarm/config", ".jiuwenswarm/agent/jiuwenclaw_workspace"),
        needs_gateway="jiuwenswarm",
    ),
    "openjiuwen": HarnessRuntimeSpec(
        harness_type="openjiuwen",
        agent_config="openjiuwen.json",
        fmt="json",
        sandbox_rel_path=".openjiuwen/openjiuwen.json",
        mkdir_rel_dirs=(".openjiuwen", ".openjiuwen/workspace"),
        needs_gateway="",
    ),
    "opencode": HarnessRuntimeSpec(
        harness_type="opencode",
        agent_config="opencode.json",
        fmt="json",
        sandbox_rel_path=".config/opencode/opencode.json",
        mkdir_rel_dirs=(".config/opencode", ".config/opencode/workspace"),
        needs_gateway="",
    ),
    "codex": HarnessRuntimeSpec(
        harness_type="codex",
        agent_config="config.toml",
        fmt="toml",
        sandbox_rel_path=".codex/config.toml",
        mkdir_rel_dirs=(".codex", ".codex/workspace"),
        needs_gateway="",
    ),
    "pi": HarnessRuntimeSpec(
        harness_type="pi",
        agent_config="models.json",
        fmt="json",
        sandbox_rel_path=".pi/agent/models.json",
        mkdir_rel_dirs=(".pi/agent", ".pi/workspace"),
        needs_gateway="",
    ),
    "grok": HarnessRuntimeSpec(
        harness_type="grok",
        agent_config="grok_config.toml",
        fmt="toml",
        sandbox_rel_path=".grok/config.toml",
        mkdir_rel_dirs=(".grok", ".grok/workspace"),
        needs_gateway="",
    ),
    "dsh": HarnessRuntimeSpec(
        harness_type="dsh",
        agent_config="dsh_settings.yaml",
        fmt="yaml",
        sandbox_rel_path=".dsh/settings.yaml",
        mkdir_rel_dirs=(".dsh", ".dsh/workspace"),
        needs_gateway="",
    ),
    "taichu": HarnessRuntimeSpec(
        harness_type="taichu",
        agent_config=".taichu.json",
        fmt="json",
        sandbox_rel_path="taichu/configs/.taichu.json",
        mkdir_rel_dirs=("taichu/configs", "taichu/user/agent_instances"),
        needs_gateway="",
    ),
}


@dataclass
class RenderedHarnessFiles:
    """Serialized, 0600-ready agent config files for a single sandbox stage."""

    harness_type: str
    primary_filename: str = ""
    sandbox_rel_path: str = ""
    primary_content: str = ""
    extra_files: dict[str, str] = field(default_factory=dict)  # sandbox_rel_path -> content
    mkdir_rel_dirs: tuple[str, ...] = ()
    summary: dict[str, Any] = field(default_factory=dict)

    def all_files(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if self.sandbox_rel_path and self.primary_content:
            out[self.sandbox_rel_path] = self.primary_content
        for rel_p, body in self.extra_files.items():
            if rel_p and body:
                out[rel_p] = body
        return out


def canonical_harness_type(harness_type: Any) -> str:
    raw = str(harness_type or "").strip().lower()
    if not raw:
        return "dsh"
    return SANDBOX_HARNESS_ALIASES.get(raw, raw)


def get_harness_runtime_spec(harness_type: Any) -> Optional[HarnessRuntimeSpec]:
    return HARNESS_RUNTIME_SPECS.get(canonical_harness_type(harness_type))


def _is_usable_key(val: Any) -> bool:
    s = str(val or "").strip()
    if not s:
        return False
    if s.startswith("${") and s.endswith("}"):
        return False
    return s.lower() not in _PLACEHOLDER_KEY_VALUES


def _ensure_v1(url: str) -> str:
    cleaned = str(url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    return cleaned if cleaned.endswith("/v1") else f"{cleaned}/v1"


def _strip_v1(url: str) -> str:
    cleaned = str(url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    return cleaned[:-3].rstrip("/") if cleaned.endswith("/v1") else cleaned


def _normalize_url_by_api(url: str, api_type: str = "openai-completions") -> str:
    api = str(api_type or "openai-completions").strip().lower()
    if api == "anthropic-messages":
        return _strip_v1(url)
    if api == "openai-completions":
        return _ensure_v1(url)
    return str(url or "").strip()


# ---------------------------------------------------------------------------
# TOML read/write with pure-Python fallbacks (Python 3.9..3.12+ safe)
# ---------------------------------------------------------------------------

def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_str: Optional[str] = None
    escaped = False
    depth = 0
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_str:
            buf.append(ch)
            if ch == "\\" and in_str == '"':
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
            buf.append(ch)
        elif ch in ("[", "{"):
            depth += 1
            buf.append(ch)
        elif ch in ("]", "}"):
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


def _strip_toml_comment(line: str) -> str:
    in_str: Optional[str] = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_str:
            if ch == "\\" and in_str == '"':
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == "#":
            return line[:idx]
    return line


def _parse_toml_value(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if val == "true":
        return True
    if val == "false":
        return False
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        if val.startswith('"'):
            try:
                return json.loads(val)
            except ValueError:
                return val[1:-1]
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_toml_value(item) for item in _split_top_level(inner) if item.strip()]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        out: dict[str, Any] = {}
        if not inner:
            return out
        for pair in _split_top_level(inner):
            if "=" not in pair:
                continue
            k, v = pair.split("=", 1)
            out[k.strip().strip('"').strip("'")] = _parse_toml_value(v)
        return out
    if re.fullmatch(r"[+-]?\d+", val):
        return int(val)
    if re.fullmatch(r"[+-]?\d+\.\d+(?:[eE][+-]?\d+)?", val):
        return float(val)
    return val


def loads_toml(text: str) -> dict[str, Any]:
    """Parse TOML text via stdlib ``tomllib`` / ``tomli`` or a pure-Python fallback."""
    if _toml_reader is not None:
        parsed = _toml_reader.loads(text)
        return parsed if isinstance(parsed, dict) else {}

    root: dict[str, Any] = {}
    current = root
    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]") and not line.startswith("[["):
            sec_path = [seg.strip().strip('"').strip("'") for seg in line[1:-1].split(".") if seg.strip()]
            node = root
            for seg in sec_path:
                nxt = node.get(seg)
                if not isinstance(nxt, dict):
                    nxt = {}
                    node[seg] = nxt
                node = nxt
            current = node
            continue
        if "=" in line:
            k_raw, v_raw = line.split("=", 1)
            key = k_raw.strip().strip('"').strip("'")
            if key:
                current[key] = _parse_toml_value(v_raw)
    return root


def _format_toml_key(key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _format_toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, (list, tuple)):
        return "[" + ", ".join(_format_toml_value(v) for v in val) + "]"
    if isinstance(val, Mapping):
        items = [f"{_format_toml_key(str(k))} = {_format_toml_value(v)}" for k, v in val.items() if v is not None]
        return "{ " + ", ".join(items) + " }"
    return json.dumps(str(val), ensure_ascii=False)


def dumps_toml(data: Mapping[str, Any]) -> str:
    """Serialize a TOML mapping via ``tomli_w`` or a deterministic pure-Python serializer."""
    if _toml_writer is not None:
        return _toml_writer.dumps(dict(data))

    lines: list[str] = []

    def _emit_table(mapping: Mapping[str, Any], prefix: tuple[str, ...]) -> None:
        scalars: list[tuple[str, Any]] = []
        subtables: list[tuple[str, Mapping[str, Any]]] = []
        for k, v in mapping.items():
            if v is None:
                continue
            if isinstance(v, Mapping):
                subtables.append((str(k), v))
            else:
                scalars.append((str(k), v))
        if prefix and (scalars or not subtables):
            header = ".".join(_format_toml_key(p) for p in prefix)
            if lines:
                lines.append("")
            lines.append(f"[{header}]")
        for k, v in scalars:
            lines.append(f"{_format_toml_key(k)} = {_format_toml_value(v)}")
        for k, sub in subtables:
            _emit_table(sub, (*prefix, k))

    _emit_table(data, ())
    return "\n".join(lines).rstrip() + "\n"


def _safe_load_yaml(text: str) -> dict[str, Any]:
    try:
        parsed = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        parsed = yaml.safe_load(text.replace("\t", "  ")) or {}
    return parsed if isinstance(parsed, dict) else {}


def parse_agent_config_text(text: str, fmt: str) -> dict[str, Any]:
    if fmt == "json":
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    if fmt == "toml":
        return loads_toml(text)
    return _safe_load_yaml(text)


def load_agent_config_from_dirs(
    harness_type: str,
    candidate_dirs: list[tuple[Path, bool]],
) -> tuple[Optional[dict[str, Any]], str]:
    """Load a harness's ``agent_config`` template from ordered ``(dir_path, allow_example)`` pairs."""
    spec = get_harness_runtime_spec(harness_type)
    if spec is None or not spec.agent_config:
        return None, ""
    fname = spec.agent_config
    for base_dir, allow_example in candidate_dirs:
        if not base_dir or not base_dir.is_dir():
            continue
        names = [fname, f"{fname}.example"] if allow_example else [fname]
        for cand_name in names:
            fpath = base_dir / cand_name
            if not fpath.is_file():
                continue
            try:
                text = fpath.read_text(encoding="utf-8")
                parsed = parse_agent_config_text(text, spec.fmt)
                if isinstance(parsed, dict):
                    return parsed, str(fpath)
            except Exception:
                continue
    return None, ""


# ---------------------------------------------------------------------------
# Extract existing DB credential / base_url from any harness agent config
# ---------------------------------------------------------------------------

def extract_agent_config_main_key(harness_type: str, base_cfg: Optional[Mapping[str, Any]]) -> str:
    """Extract a non-placeholder API key from any harness's DB ``agent_config`` dict."""
    if not isinstance(base_cfg, Mapping) or not base_cfg:
        return ""
    ht = canonical_harness_type(harness_type)
    cand: Any = ""
    if ht == "claude-code":
        env_b = base_cfg.get("env") if isinstance(base_cfg.get("env"), Mapping) else {}
        cand = env_b.get("ANTHROPIC_AUTH_TOKEN") or env_b.get("ANTHROPIC_API_KEY") or ""
    elif ht in ("openclaw", "openclaw-tui"):
        provs = ((base_cfg.get("models") or {}).get("providers") or {})
        local = provs.get("local") if isinstance(provs, Mapping) and isinstance(provs.get("local"), Mapping) else {}
        cand = local.get("apiKey") or ""
    elif ht == "opencode":
        provs = base_cfg.get("provider") if isinstance(base_cfg.get("provider"), Mapping) else {}
        lp = provs.get("local-provider") if isinstance(provs.get("local-provider"), Mapping) else {}
        opts = lp.get("options") if isinstance(lp.get("options"), Mapping) else {}
        cand = opts.get("apiKey") or ""
    elif ht == "codex":
        pkey = str(base_cfg.get("model_provider") or "custom").strip() or "custom"
        provs = base_cfg.get("model_providers") if isinstance(base_cfg.get("model_providers"), Mapping) else {}
        prov = provs.get(pkey) if isinstance(provs.get(pkey), Mapping) else {}
        cand = prov.get("experimental_bearer_token") or ""
    elif ht == "pi":
        provs = base_cfg.get("providers") if isinstance(base_cfg.get("providers"), Mapping) else {}
        prov = provs.get("custom") if isinstance(provs.get("custom"), Mapping) else {}
        cand = prov.get("apiKey") or ""
    elif ht == "grok":
        models_sec = base_cfg.get("models") if isinstance(base_cfg.get("models"), Mapping) else {}
        active = str(models_sec.get("default") or "default-model").strip() or "default-model"
        m_sec = base_cfg.get("model") if isinstance(base_cfg.get("model"), Mapping) else {}
        prov = m_sec.get(active) if isinstance(m_sec.get(active), Mapping) else {}
        cand = prov.get("api_key") or ""
    elif ht == "hermes":
        m_sec = base_cfg.get("model") if isinstance(base_cfg.get("model"), Mapping) else {}
        pkey = str(m_sec.get("provider") or "custom").strip() or "custom"
        provs = base_cfg.get("providers") if isinstance(base_cfg.get("providers"), Mapping) else {}
        prov = provs.get(pkey) if isinstance(provs.get(pkey), Mapping) else {}
        cand = prov.get("api_key") or ""
    elif ht == "openjiuwen":
        d_sec = base_cfg.get("default") if isinstance(base_cfg.get("default"), Mapping) else {}
        cand = d_sec.get("api_key") or ""
    elif ht in JIUWENSWARM_HARNESSES:
        defaults = ((base_cfg.get("models") or {}).get("defaults") or [])
        if isinstance(defaults, list):
            entry = next((e for e in defaults if isinstance(e, Mapping) and e.get("is_default")), None)
            if entry is None and defaults and isinstance(defaults[0], Mapping):
                entry = defaults[0]
            mcc = (entry or {}).get("model_client_config") if isinstance(entry, Mapping) else {}
            if isinstance(mcc, Mapping):
                cand = mcc.get("api_key") or ""
    elif ht == "taichu":
        provs = base_cfg.get("providers")
        main_name = str(base_cfg.get("default_provider") or "default").strip() or "default"
        if isinstance(provs, list):
            prov = next((p for p in provs if isinstance(p, Mapping) and p.get("name") == main_name), None)
            if prov is None and provs and isinstance(provs[0], Mapping):
                prov = provs[0]
            if isinstance(prov, Mapping):
                cand = prov.get("api_key") or ""
    elif ht == "dsh":
        creds = base_cfg.get("credentials") if isinstance(base_cfg.get("credentials"), Mapping) else {}
        cand = creds.get("CUSTOM_API_KEY") or ""

    return str(cand).strip() if _is_usable_key(cand) else ""


def _extra_usable_agents(user_proxy_model: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return non-main, non-simulator, non-qc agents (e.g. ``evaluator``) that have model+base_url+api_key."""
    out: list[tuple[str, dict[str, Any]]] = []
    for name, cfg in user_proxy_model.items():
        if name in ("main", "user_simulator", "qc") or not isinstance(cfg, Mapping):
            continue
        model = str(cfg.get("model") or "").strip()
        base_url = str(cfg.get("base_url") or "").strip()
        api_key = str(cfg.get("api_key") or "").strip()
        if not (model and base_url and api_key):
            continue
        item = dict(cfg)
        item["provider"] = str(cfg.get("provider") or f"custom-{name}").strip()
        out.append((str(name), item))
    return out


def _extract_task_agent_prompts(task_cfg_doc: Optional[Mapping[str, Any]]) -> dict[str, str]:
    if not isinstance(task_cfg_doc, Mapping):
        return {}
    out: dict[str, str] = {}
    for ag in task_cfg_doc.get("agents") or []:
        if isinstance(ag, Mapping):
            name = str(ag.get("name") or "").strip()
            if name:
                out[name] = str(ag.get("system_prompt") or "")
    return out


def _build_team_style_agent_model(
    cfg: Mapping[str, Any],
    proto_mcc: Mapping[str, Any],
    proto_mcc_obj: Mapping[str, Any],
) -> dict[str, Any]:
    api_kind = str(cfg.get("api") or "openai-completions").strip()
    client_provider = "Anthropic" if "anthropic" in api_kind.lower() else "OpenAI"
    model_name = str(cfg["model"]).strip()
    return {
        "model_client_config": {
            "api_base": _ensure_v1(str(cfg["base_url"])),
            "api_key": str(cfg["api_key"]).strip(),
            "model_name": model_name,
            "client_provider": client_provider,
            "timeout": proto_mcc.get("timeout", 1800),
            "verify_ssl": proto_mcc.get("verify_ssl", True),
            "stream_first_chunk_timeout": proto_mcc.get("stream_first_chunk_timeout", 300),
            "stream_idle_timeout": proto_mcc.get("stream_idle_timeout", 120),
            "custom_headers": copy.deepcopy(proto_mcc.get("custom_headers", {})),
        },
        "model_request_config": {
            **copy.deepcopy(dict(proto_mcc_obj)),
            "model": model_name,
        },
    }


def _resolve_main_fields(
    user_proxy_model: Mapping[str, Any],
    model_slots: Mapping[str, Any],
) -> tuple[str, str, str, str, Optional[int]]:
    main_proxy = user_proxy_model.get("main") if isinstance(user_proxy_model.get("main"), Mapping) else {}
    main_slot = model_slots.get("main") if isinstance(model_slots.get("main"), Mapping) else {}
    model_id = str(main_proxy.get("model") or main_slot.get("id") or "").strip()
    base_url = str(
        main_proxy.get("base_url")
        or main_slot.get("base_url")
        or main_slot.get("url")
        or main_slot.get("route")
        or ""
    ).strip()
    api_key = str(main_proxy.get("api_key") or "").strip()
    api_type = str(main_slot.get("api_type") or main_proxy.get("api") or "").strip()
    max_tokens = main_proxy.get("max_tokens") or main_slot.get("max_tokens")
    max_tokens_int: Optional[int] = None
    if max_tokens not in (None, ""):
        try:
            mt = int(max_tokens)
            if mt > 0:
                max_tokens_int = mt
        except (TypeError, ValueError):
            pass
    return model_id, base_url, api_key, api_type, max_tokens_int


def _sanitize_url_for_summary(url: str) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        return ""
    return re.sub(r"(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[REDACTED]@", cleaned)


# ---------------------------------------------------------------------------
# Per-harness renderers (1:1 aligned with instances.py + prepare_config.py)
# ---------------------------------------------------------------------------

def render_harness_agent_configs(
    *,
    harness_type: str,
    base_agent_cfg: Optional[Mapping[str, Any]],
    user_proxy_model: Mapping[str, Any],
    model_slots: Mapping[str, Any],
    task_cfg_doc: Optional[Mapping[str, Any]] = None,
    home: str = "/home/ma-user",
    openclaw_overlay_fn: Optional[Callable[..., dict[str, Any]]] = None,
    openclaw_gateway_port: int = 18789,
    oc_agent_names: Optional[list[str]] = None,
) -> Optional[RenderedHarnessFiles]:
    """Render harness-specific agent config file(s) ready for 0600 sandbox upload.

    Returns ``None`` for ``dsh``, ``claude-code``, and ``openclaw`` because those three
    keep their dedicated first-class paths in ``chain_hive_sandbox.py``.
    """
    ht = canonical_harness_type(harness_type)
    if ht in ("dsh", "claude-code", "openclaw"):
        return None
    spec = HARNESS_RUNTIME_SPECS.get(ht)
    if spec is None:
        return None

    model_id, base_url, api_key, api_type, max_tokens = _resolve_main_fields(user_proxy_model, model_slots)
    base_copy: dict[str, Any] = copy.deepcopy(dict(base_agent_cfg)) if isinstance(base_agent_cfg, Mapping) else {}
    extra_agents = _extra_usable_agents(user_proxy_model)
    extra_files: dict[str, str] = {}
    eff_base_url = ""
    eff_model = model_id

    if ht == "opencode":
        cfg = base_copy or {
            "$schema": "https://opencode.ai/config.json",
            "provider": {},
            "agent": {"main": {"description": "main actor", "mode": "primary", "prompt": ""}},
        }
        providers = cfg.setdefault("provider", {})
        main_pkey = "local-provider"
        if api_type == "anthropic-messages":
            npm_pkg: Optional[str] = "@ai-sdk/anthropic"
        elif api_type == "openai-completions":
            npm_pkg = "@ai-sdk/openai-compatible"
        else:
            npm_pkg = None

        if main_pkey not in providers or not isinstance(providers[main_pkey], dict):
            providers[main_pkey] = {
                "name": main_pkey,
                "npm": npm_pkg or "@ai-sdk/openai-compatible",
                "options": {"baseURL": "", "apiKey": ""},
                "models": {},
            }
        elif npm_pkg:
            providers[main_pkey]["npm"] = npm_pkg

        main_opts = providers[main_pkey].setdefault("options", {})
        if base_url:
            main_opts["baseURL"] = _ensure_v1(base_url)
        if api_key:
            main_opts["apiKey"] = api_key
        eff_base_url = str(main_opts.get("baseURL") or "")

        agents_sec = cfg.setdefault("agent", {})
        main_agent = agents_sec.setdefault("main", {})
        if model_id:
            models_map = providers[main_pkey].setdefault("models", {})
            models_map[model_id] = {"name": model_id}
            main_agent["model"] = f"{main_pkey}/{model_id}"

        agent_prompts = _extract_task_agent_prompts(task_cfg_doc)
        if "main" in agent_prompts:
            main_agent["prompt"] = agent_prompts["main"]

        # Inject additional agents (e.g. evaluator) matching prepare_config._prepare_opencode
        for ag_name, ag_cfg in extra_agents:
            pkey = ag_cfg["provider"]
            ag_model = str(ag_cfg["model"]).strip()
            ag_api = str(ag_cfg.get("api") or "openai-completions").strip()
            ag_base = _ensure_v1(str(ag_cfg["base_url"]))
            if pkey not in providers or not isinstance(providers[pkey], dict):
                ag_npm = "@ai-sdk/openai-compatible" if "openai" in ag_api.lower() else "@ai-sdk/anthropic"
                providers[pkey] = {
                    "name": pkey,
                    "npm": ag_npm,
                    "options": {"baseURL": ag_base, "apiKey": str(ag_cfg["api_key"]).strip()},
                    "models": {ag_model: {"name": ag_model}},
                }
            else:
                providers[pkey].setdefault("models", {}).setdefault(ag_model, {"name": ag_model})
            model_ref = f"{pkey}/{ag_model}"
            if ag_name in agents_sec and isinstance(agents_sec[ag_name], dict):
                agents_sec[ag_name]["model"] = model_ref
                if ag_name in agent_prompts:
                    agents_sec[ag_name]["prompt"] = agent_prompts[ag_name]
            else:
                agents_sec[ag_name] = {
                    "model": model_ref,
                    "prompt": agent_prompts.get(ag_name, ""),
                }

        primary_content = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"

    elif ht == "codex":
        cfg = base_copy or {
            "model": model_id or "gpt-5.5",
            "model_provider": "custom",
            "model_reasoning_effort": "high",
            "disable_response_storage": True,
            "sandbox_mode": "workspace-write",
            "model_providers": {},
        }
        main_pkey = str(cfg.get("model_provider") or "custom").strip() or "custom"
        cfg["model_provider"] = main_pkey
        providers = cfg.setdefault("model_providers", {})
        if not isinstance(providers, dict):
            providers = {}
            cfg["model_providers"] = providers
        prov = providers.setdefault(
            main_pkey,
            {
                "name": main_pkey,
                "base_url": "",
                "experimental_bearer_token": "",
                "wire_api": "responses",
            },
        )
        if model_id:
            cfg["model"] = model_id
        if base_url:
            prov["base_url"] = _ensure_v1(base_url)
        if api_key:
            prov["experimental_bearer_token"] = api_key
        prov.setdefault("name", main_pkey)
        prov.setdefault("wire_api", "responses")
        eff_base_url = str(prov.get("base_url") or "")
        eff_model = str(cfg.get("model") or model_id)

        for _ag_name, ag_cfg in extra_agents:
            pkey = ag_cfg["provider"]
            if pkey not in providers:
                providers[pkey] = {
                    "name": pkey,
                    "base_url": _ensure_v1(str(ag_cfg["base_url"])),
                    "experimental_bearer_token": str(ag_cfg["api_key"]).strip(),
                    "wire_api": "responses",
                }

        primary_content = dumps_toml(cfg)

    elif ht == "pi":
        cfg = base_copy or {"providers": {}}
        providers = cfg.setdefault("providers", {})
        main_pkey = "custom"
        prov = providers.setdefault(
            main_pkey,
            {
                "baseUrl": "",
                "api": "openai-completions",
                "apiKey": "",
                "models": [],
            },
        )
        if api_key:
            prov["apiKey"] = api_key
        if api_type:
            prov["api"] = api_type
        eff_pi_api = str(prov.get("api") or "openai-completions").strip()
        if base_url:
            prov["baseUrl"] = _normalize_url_by_api(base_url, eff_pi_api)
        elif prov.get("baseUrl"):
            prov["baseUrl"] = _normalize_url_by_api(str(prov["baseUrl"]), eff_pi_api)
        eff_base_url = str(prov.get("baseUrl") or "")

        models_list = prov.get("models")
        if not isinstance(models_list, list):
            models_list = []
            prov["models"] = models_list
        if model_id:
            if models_list and isinstance(models_list[0], dict):
                models_list[0]["id"] = model_id
                models_list[0]["name"] = model_id
                if max_tokens:
                    models_list[0]["maxTokens"] = max_tokens
            else:
                models_list.append({
                    "id": model_id,
                    "name": model_id,
                    "reasoning": False,
                    "input": ["text"],
                    "contextWindow": 200000,
                    "maxTokens": max_tokens or 131072,
                    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                })

        # Inherit contextWindow / maxTokens for injected secondary agents (prepare_config._prepare_pi)
        first_m = models_list[0] if models_list and isinstance(models_list[0], Mapping) else {}
        ctx_win = int(first_m.get("contextWindow") or 200000)
        m_tok = int(first_m.get("maxTokens") or 131072)
        for _ag_name, ag_cfg in extra_agents:
            pkey = ag_cfg["provider"]
            ag_model = str(ag_cfg["model"]).strip()
            ag_api = str(ag_cfg.get("api") or "openai-completions").strip()
            ag_base = _normalize_url_by_api(str(ag_cfg["base_url"]), ag_api)
            if pkey not in providers:
                providers[pkey] = {
                    "baseUrl": ag_base,
                    "api": ag_api,
                    "apiKey": str(ag_cfg["api_key"]).strip(),
                    "models": [{
                        "id": ag_model,
                        "name": ag_model,
                        "reasoning": False,
                        "input": ["text"],
                        "contextWindow": ctx_win,
                        "maxTokens": m_tok,
                        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                    }],
                }
            else:
                ex_models = providers[pkey].setdefault("models", [])
                if not any(isinstance(m, Mapping) and m.get("id") == ag_model for m in ex_models):
                    ex_models.append({"id": ag_model, "name": ag_model})

        primary_content = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"

    elif ht == "openclaw-tui":
        if openclaw_overlay_fn is not None:
            oc_cfg = openclaw_overlay_fn(
                base_openclaw_settings=base_copy or None,
                user_proxy_model=user_proxy_model,
                model_slots=model_slots,
                gateway_port=openclaw_gateway_port,
                oc_agent_names=oc_agent_names or [],
                home=home,
            )
        else:
            oc_cfg = base_copy
        provs = ((oc_cfg.get("models") or {}).get("providers") or {})
        local = provs.get("local") if isinstance(provs, Mapping) and isinstance(provs.get("local"), Mapping) else {}
        eff_base_url = str(local.get("baseUrl") or base_url)
        primary_content = json.dumps(oc_cfg, indent=2, ensure_ascii=False) + "\n"

    elif ht == "hermes":
        cfg = base_copy or {"model": {"default": model_id, "provider": "custom"}, "providers": {}}
        model_sec = cfg.setdefault("model", {})
        if not isinstance(model_sec, dict):
            model_sec = {}
            cfg["model"] = model_sec
        pkey = str(model_sec.get("provider") or "custom").strip() or "custom"
        model_sec["provider"] = pkey
        providers = cfg.setdefault("providers", {})
        if not isinstance(providers, dict):
            providers = {}
            cfg["providers"] = providers
        prov = providers.setdefault(pkey, {})
        if model_id:
            model_sec["default"] = model_id
            prov["default_model"] = model_id
        if api_type == "anthropic-messages":
            prov["transport"] = "anthropic_messages"
        elif api_type == "openai-completions":
            prov["transport"] = "chat_completions"
        if base_url:
            prov["api"] = _ensure_v1(base_url)
        if api_key:
            prov["api_key"] = api_key
        eff_base_url = str(prov.get("api") or "")
        primary_content = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)

    elif ht == "openjiuwen":
        cfg = base_copy or {"default": {}, "agents": {}}
        d_sec = cfg.setdefault("default", {})
        if model_id:
            d_sec["model"] = model_id
        if base_url:
            d_sec["base_url"] = base_url
        if api_key:
            d_sec["api_key"] = api_key
        raw_prov = api_type or str(d_sec.get("provider") or "Anthropic")
        if "anthropic" in raw_prov.lower():
            d_sec["provider"] = "Anthropic"
        elif "openai" in raw_prov.lower():
            d_sec["provider"] = "OpenAI"
        else:
            d_sec["provider"] = raw_prov or "Anthropic"
        eff_base_url = str(d_sec.get("base_url") or "")
        primary_content = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"

    elif ht == "grok":
        cfg = base_copy or {"models": {"default": "default-model"}, "model": {"default-model": {}}}
        models_sec = cfg.setdefault("models", {})
        active_name = str(models_sec.get("default") or "default-model").strip() or "default-model"
        models_sec["default"] = active_name
        model_map = cfg.setdefault("model", {})
        active_sec = model_map.setdefault(active_name, {})
        if model_id:
            active_sec["model"] = model_id
            active_sec["name"] = model_id
        if api_type in ("anthropic-messages", "openai-completions"):
            active_sec["api_backend"] = (
                "messages" if api_type == "anthropic-messages" else "chat_completions"
            )
        if base_url:
            active_sec["base_url"] = _ensure_v1(base_url)
        if api_key:
            active_sec["api_key"] = api_key
        eff_base_url = str(active_sec.get("base_url") or "")

        for _ag_name, ag_cfg in extra_agents:
            pkey = ag_cfg["provider"]
            if pkey not in model_map:
                entry: dict[str, Any] = {
                    "model": str(ag_cfg["model"]).strip(),
                    "name": str(ag_cfg["model"]).strip(),
                    "base_url": _ensure_v1(str(ag_cfg["base_url"])),
                    "api_key": str(ag_cfg["api_key"]).strip(),
                }
                ag_api = str(ag_cfg.get("api") or "").strip()
                if ag_api == "anthropic-messages":
                    entry["api_backend"] = "messages"
                elif ag_api == "openai-completions":
                    entry["api_backend"] = "chat_completions"
                model_map[pkey] = entry

        primary_content = dumps_toml(cfg)

    elif ht in JIUWENSWARM_HARNESSES:
        cfg = base_copy or {"models": {"defaults": []}}
        models_sec = cfg.setdefault("models", {})
        defaults = models_sec.setdefault("defaults", [])
        if not isinstance(defaults, list):
            defaults = [defaults]
            models_sec["defaults"] = defaults
        default_entry = next(
            (e for e in defaults if isinstance(e, dict) and e.get("is_default")), None
        )
        if default_entry is None:
            default_entry = defaults[0] if defaults and isinstance(defaults[0], dict) else None
        if default_entry is None:
            default_entry = {"is_default": True, "model_client_config": {}, "model_config_obj": {}}
            defaults.insert(0, default_entry)

        mcc = default_entry.setdefault("model_client_config", {})
        if model_id:
            mcc["model_name"] = model_id
        if api_key:
            mcc["api_key"] = api_key
        if api_type:
            mcc["client_provider"] = "Anthropic" if "anthropic" in api_type.lower() else "OpenAI"
        elif not mcc.get("client_provider") or str(mcc.get("client_provider")).startswith("${"):
            mcc["client_provider"] = "OpenAI"
        if base_url:
            mcc["api_base"] = _ensure_v1(base_url)
        eff_base_url = str(mcc.get("api_base") or "")

        proto_mcc = dict(mcc)
        proto_mcc_obj = (
            dict(default_entry.get("model_config_obj"))
            if isinstance(default_entry.get("model_config_obj"), Mapping)
            else {}
        )
        taken_names = {
            n
            for e in defaults
            if isinstance(e, Mapping)
            for n in (
                str(e.get("alias") or "").strip(),
                str((e.get("model_client_config") or {}).get("model_name") or "").strip(),
            )
            if n
        }
        agents_sec = cfg.setdefault("agents", {})
        for ag_name, ag_cfg in extra_agents:
            if ag_name in taken_names:
                continue
            agent_model = _build_team_style_agent_model(ag_cfg, proto_mcc, proto_mcc_obj)
            defaults.append({
                **agent_model,
                "model_config_obj": copy.deepcopy(proto_mcc_obj),
                "is_default": False,
                "alias": ag_name,
            })
            existing = agents_sec.get(ag_name)
            if isinstance(existing, dict):
                existing.setdefault("model", agent_model)
            elif existing is None:
                agents_sec[ag_name] = {"model": agent_model}
            taken_names.add(ag_name)

        primary_content = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)

    elif ht == "taichu":
        cfg = base_copy or {
            "providers": [
                {
                    "name": "default",
                    "base_url": "",
                    "api_key": "",
                    "models": [
                        {
                            "id": model_id or "",
                            "wire_protocol": "chat-completions",
                            "supports_images": False,
                            "max_tokens": max_tokens or 16384,
                        }
                    ],
                }
            ],
            "default_provider": "default",
            "default_model": model_id or "",
            "default_thinking": "medium",
        }
        providers = cfg.setdefault("providers", [])
        if not isinstance(providers, list):
            providers = []
            cfg["providers"] = providers
        main_name = str(cfg.get("default_provider") or "default").strip() or "default"
        prov = next((p for p in providers if isinstance(p, dict) and p.get("name") == main_name), None)
        if prov is None:
            prov = {"name": main_name, "base_url": "", "api_key": "", "models": []}
            providers.insert(0, prov)
        cfg["default_provider"] = main_name

        if api_key:
            prov["api_key"] = api_key
        if base_url:
            prov["base_url"] = _ensure_v1(base_url)
        eff_base_url = str(prov.get("base_url") or "")
        if model_id:
            models_list = prov.setdefault("models", [])
            if models_list and isinstance(models_list[0], dict):
                models_list[0]["id"] = model_id
            elif models_list:
                models_list[0] = {"id": model_id}
            else:
                models_list.append({
                    "id": model_id,
                    "wire_protocol": "chat-completions",
                    "supports_images": False,
                    "max_tokens": max_tokens or 16384,
                })
            cfg["default_model"] = model_id
        for m in prov.get("models") or []:
            if isinstance(m, dict):
                m["wire_protocol"] = "chat-completions"

        primary_content = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"

        # Generate per-agent .taichu.<agent>.json files (matching prepare_config._prepare_taichu)
        cfg_parent = str(PurePosixPath(spec.sandbox_rel_path).parent)
        all_taichu_agents: list[tuple[str, Mapping[str, Any]]] = []
        main_proxy = user_proxy_model.get("main") if isinstance(user_proxy_model.get("main"), Mapping) else {}
        if main_proxy.get("model") and main_proxy.get("base_url") and main_proxy.get("api_key"):
            all_taichu_agents.append(("main", main_proxy))
        all_taichu_agents.extend(extra_agents)
        for ag_name, ag_cfg in all_taichu_agents:
            p_doc = copy.deepcopy(cfg)
            p_provs = p_doc.get("providers") or [{}]
            entry = copy.deepcopy(p_provs[0]) if isinstance(p_provs[0], dict) else {}
            entry["name"] = "default"
            entry["base_url"] = _ensure_v1(str(ag_cfg["base_url"]))
            entry["api_key"] = str(ag_cfg["api_key"]).strip()
            p_models = entry.get("models") or [{}]
            m_entry = copy.deepcopy(p_models[0]) if isinstance(p_models[0], dict) else {}
            m_entry["id"] = str(ag_cfg["model"]).strip()
            m_entry["wire_protocol"] = "chat-completions"
            m_entry.setdefault("supports_images", False)
            m_entry.setdefault("max_tokens", 16384)
            entry["models"] = [m_entry]
            p_doc["providers"] = [entry]
            p_doc["default_provider"] = "default"
            p_doc["default_model"] = m_entry["id"]
            extra_files[f"{cfg_parent}/.taichu.{ag_name}.json"] = (
                json.dumps(p_doc, indent=2, ensure_ascii=False) + "\n"
            )
    else:  # pragma: no cover
        return None

    return RenderedHarnessFiles(
        harness_type=ht,
        primary_filename=spec.agent_config,
        sandbox_rel_path=spec.sandbox_rel_path,
        primary_content=primary_content,
        extra_files=extra_files,
        mkdir_rel_dirs=spec.mkdir_rel_dirs,
        summary={
            "configured": bool(primary_content),
            "harness_type": ht,
            "filename": spec.agent_config,
            "sandbox_path": f"{home.rstrip('/')}/{spec.sandbox_rel_path}",
            "model": eff_model,
            "base_url": _sanitize_url_for_summary(eff_base_url),
            "extra_files_count": len(extra_files),
            "needs_gateway": spec.needs_gateway,
        },
    )
