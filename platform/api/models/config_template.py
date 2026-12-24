"""HIVE config_templates Pydantic models, normalization & validation (TEAM-277).

Extends HIVE per-owner ``config_templates`` with 5 structured configuration domains
while preserving 100% backward compatibility with legacy flat columns:
1. ``pipeline_config``: ordered single-case streaming pipeline nodes (image, code, entrypoint, optional per-node qc_override)
2. ``qc_config``: template-level default QC entry (Git repo + tag + optional entrypoint override)
3. ``tags``: default tags list backfilled in task submit form
4. ``model_config`` (Python attribute ``models_config`` with alias ``model_config``):
   structured ``main`` / ``evaluator`` / ``user`` slots (``model_name``, ``url``, ``invite_code``)
5. ``harness_config``: template-level harness configuration (``harness_type`` and parameters)
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from ..services.chain_contracts import (
    ChainValidationError,
    VALID_EXECUTION_MODES,
    VALID_MODEL_SLOTS,
    VALID_RUNNER_MODES,
    assert_no_plaintext_secrets,
    sanitize_path_segment,
)
from ..services.code_repo_sync import ReleaseTagAdmissionError, validate_release_tag_format

DEFAULT_PRESET_TAGS: tuple[str, ...] = ("前端", "搜索", "代码", "金融", "通用", "多模态", "工具调用")
MAX_PIPELINE_NODES = 32
MAX_TEMPLATE_TAGS = 30
MAX_TAG_LENGTH = 64
VALID_PRODUCE_DRIVERS: tuple[str, ...] = (
    "auto",
    "harness_automation",
    "openclaw",
    "openclaw-tui",
    "hermes",
    "claude-code",
    "jiuwenswarm-dev",
    "jiuwenswarm-xiaoyi",
    "jiuwenswarm",
    "openjiuwen",
    "opencode",
    "codex",
    "pi",
    "grok",
    "dsh",
    "taichu",
    "lego",
    "placeholder",
)
VALID_OBS_UPLOAD_MODES: tuple[str, ...] = ("auto", "required", "best_effort", "disabled")
VALID_SANDBOX_TYPES: tuple[str, ...] = ("linux", "windows")

# Built-in default config template anchored to team/general-agent (TEAM-277)
DEFAULT_GENERAL_AGENT_TEMPLATE_NAME = "默认配置模板（general-agent）"
DEFAULT_GENERAL_AGENT_TEMPLATE_DESCRIPTION = (
    "基于 team/general-agent（release-20261217）的默认配置模板，涵盖单阶段生产+质检 Pipeline、"
    "Git+Tag 默认质检、默认标签、三角色模型槽位与 Harness 参数（不含任何明文密钥，可按需复制或微调）。"
)
DEFAULT_GENERAL_AGENT_REPO_URL = "https://git.example.com/team/general-agent.git"
DEFAULT_GENERAL_AGENT_RELEASE_TAG = "release-20261217"
DEFAULT_GENERAL_AGENT_BATCH_SUBDIR = "modules/02-batch-run/openclaw-task"
DEFAULT_GENERAL_AGENT_BATCH_ENTRYPOINT = "harness_automation.py"
DEFAULT_GENERAL_AGENT_QC_SUBDIR = "modules/03-trajectory-qa/qc_scripts"
DEFAULT_GENERAL_AGENT_IMAGE = "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.19-pi-vendor"
DEFAULT_GENERAL_AGENT_HARNESS = "dsh"
DEFAULT_GENERAL_AGENT_MODEL_API_TYPE = "openai-completions"
DEFAULT_GENERAL_AGENT_MAIN_MODEL = "deepseek-v4.1-flash-1017"
DEFAULT_GENERAL_AGENT_MAIN_URL = "http://llm-gateway.example.internal:8082/v1"
DEFAULT_GENERAL_AGENT_EVALUATOR_MODEL = "deepseek-v4.1-flash"
DEFAULT_GENERAL_AGENT_EVALUATOR_URL = "http://llm-gateway.example.internal:8082/"
DEFAULT_GENERAL_AGENT_USER_MODEL = "gemini-3.5-flash"
DEFAULT_GENERAL_AGENT_USER_URL = "http://llm-gateway.example.internal:8082/v1"
DEFAULT_GENERAL_AGENT_INVITE_CODE = "self_host"
DEFAULT_GENERAL_AGENT_TAGS: tuple[str, ...] = ("通用",)
DEFAULT_GENERAL_AGENT_CONCURRENCY = 4

_USER_AGENT_NAMES = frozenset({"user_simulator", "user", "user_proxy"})
_HARNESS_ALIASES: dict[str, str] = {
    "oc": "openclaw",
    "openclaw_tui": "openclaw-tui",
    "cc": "claude-code",
    "claudecode": "claude-code",
    "claude_code": "claude-code",
    "lego": "dsh",
    "ds": "dsh",
    "deepseek": "dsh",
    "deepseek-harness": "dsh",
    "jiuwen": "openjiuwen",
    "jiuwenswarm_dev": "jiuwenswarm-dev",
    "jiuwenswarm_xiaoyi": "jiuwenswarm-xiaoyi",
    "tai-chu": "taichu",
}
_SAFE_NODE_ID_CLEAN_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


class ConfigTemplateValidationError(ValueError):
    """Raised when structured config template fields violate safety or schema contracts."""


def canonical_template_harness(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    return _HARNESS_ALIASES.get(raw, raw)


def _json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, type(default)):
        return raw
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except (ValueError, TypeError):
        return default


def _clean_rel_path(raw: Any, *, label: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text) or "\\" in text:
        raise ConfigTemplateValidationError(f"{label} 包含非法字符: {raw!r}")
    if text.startswith("/"):
        raise ConfigTemplateValidationError(f"{label} 必须为相对路径: {raw!r}")
    parts = [p for p in text.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ConfigTemplateValidationError(f"{label} 不允许包含 '.' 或 '..' 路径穿越段: {raw!r}")
    return "/".join(parts)


def _clean_entrypoint(raw: Any, *, label: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ConfigTemplateValidationError(f"{label} 包含非法控制字符")
    if ".." in text.replace("\\", "/").split("/"):
        raise ConfigTemplateValidationError(f"{label} 不允许包含 '..' 路径穿越: {raw!r}")
    return text


def normalize_tags(raw_tags: Any) -> list[str]:
    """Normalize tag list: support list or comma-separated string, strip, dedupe preserving order."""
    if raw_tags is None:
        return []
    if isinstance(raw_tags, str):
        stripped = raw_tags.strip()
        if not stripped:
            return []
        if stripped.startswith("["):
            parsed = _json_loads(stripped, [])
            items = parsed if isinstance(parsed, list) else []
        else:
            items = re.split(r"[,，;\n]+", stripped)
    elif isinstance(raw_tags, (list, tuple, set)):
        items = list(raw_tags)
    else:
        raise ConfigTemplateValidationError("tags 必须为字符串列表")

    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        if len(text) > MAX_TAG_LENGTH:
            raise ConfigTemplateValidationError(f"标签长度不能超过 {MAX_TAG_LENGTH} 个字符: {text[:24]!r}")
        if text not in seen:
            seen.add(text)
            out.append(text)
    if len(out) > MAX_TEMPLATE_TAGS:
        raise ConfigTemplateValidationError(f"标签数量不能超过 {MAX_TEMPLATE_TAGS} 个")
    return out


def normalize_qc_config(raw: Any, *, label: str = "qc_config") -> dict[str, Any]:
    """Normalize template-level or per-node QC config (Git repo + tag + optional entrypoint)."""
    if raw is None or raw == {} or raw == "":
        return {}
    if isinstance(raw, str):
        raw = _json_loads(raw, {})
    if not isinstance(raw, Mapping):
        raise ConfigTemplateValidationError(f"{label} 必须为对象")

    try:
        assert_no_plaintext_secrets(dict(raw), label)
    except ChainValidationError as exc:
        raise ConfigTemplateValidationError(str(exc)) from exc

    repo_url = str(raw.get("repo_url") or raw.get("git_repo") or raw.get("repo") or "").strip()
    tag = str(raw.get("tag") or raw.get("release_tag") or raw.get("ref") or "").strip()
    subdir = _clean_rel_path(raw.get("subdir"), label=f"{label}.subdir")
    entrypoint = _clean_entrypoint(
        raw.get("entrypoint") or raw.get("verifier_script_ref") or raw.get("script") or "",
        label=f"{label}.entrypoint",
    )
    require_release_tag = bool(raw.get("require_release_tag", False))

    explicit_enabled = raw.get("enabled")
    qc_pipeline = str(raw.get("qc_pipeline") or raw.get("pipeline") or "").strip()
    has_toggles = any(
        bool(raw.get(k))
        for k in ("enable_rules", "enable_model_qc", "enable_step_mask", "enable_format_filter", "frontend")
    )
    has_source = bool(repo_url or tag or entrypoint or qc_pipeline or (explicit_enabled is True and has_toggles))
    if explicit_enabled is False:
        enabled = False
    elif explicit_enabled is True:
        enabled = True
    else:
        enabled = has_source

    if not enabled and not has_source:
        return {}

    if enabled and (repo_url or tag):
        if repo_url and not tag:
            raise ConfigTemplateValidationError(f"{label} 已配置 Git 仓库但缺少 tag 点")
        if tag and not repo_url:
            raise ConfigTemplateValidationError(f"{label} 已配置 tag 点但缺少 Git 仓库地址 (repo_url)")

    if enabled and require_release_tag and tag:
        try:
            validate_release_tag_format({"repo_url": repo_url, "release_tag": tag, "require_release_tag": True})
        except ReleaseTagAdmissionError as exc:
            raise ConfigTemplateValidationError(f"{label}: {exc}") from exc

    out: dict[str, Any] = {
        "enabled": enabled,
        "repo_url": repo_url,
        "tag": tag,
        "subdir": subdir,
        "entrypoint": entrypoint,
        "require_release_tag": require_release_tag,
    }
    if qc_pipeline:
        out["qc_pipeline"] = qc_pipeline
    for bool_key in (
        "enable_rules",
        "enable_model_qc",
        "enable_step_mask",
        "enable_format_filter",
        "enable_normalize_pgml2",
        "frontend",
        "year_drift",
        "allow_long_reasoning",
    ):
        if bool_key in raw and raw[bool_key] is not None:
            out[bool_key] = bool(raw[bool_key])
    for str_key in ("model_qc_checks", "checks", "step_mask_version", "domain"):
        if isinstance(raw.get(str_key), str) and raw[str_key].strip():
            out[str_key] = raw[str_key].strip()
    if raw.get("workers") not in (None, ""):
        try:
            w = int(raw["workers"])
            if 1 <= w <= 64:
                out["workers"] = w
        except (TypeError, ValueError):
            pass
    if raw.get("min_turns") not in (None, ""):
        try:
            mt = int(raw["min_turns"])
            if 1 <= mt <= 1000:
                out["min_turns"] = mt
        except (TypeError, ValueError):
            pass
    if raw.get("qc_model") is not None and raw.get("qc_model") != {}:
        out["qc_model"] = _normalize_model_role(raw.get("qc_model"), label=f"{label}.qc_model")
    return out


def normalize_archive_config(raw: Any, *, label: str = "archive_config") -> dict[str, Any]:
    """Normalize template-level default archive policy (TEAM-286), backward-compatible with legacy rows."""
    from ..services.chain_archive import default_archive_config, validate_and_normalize_archive_config

    if raw is None or raw == "" or raw == {}:
        return default_archive_config()
    if isinstance(raw, str):
        raw = _json_loads(raw, {})
    if not isinstance(raw, Mapping):
        raise ConfigTemplateValidationError(f"{label} 必须为对象")
    if not raw:
        return default_archive_config()
    try:
        return validate_and_normalize_archive_config(raw)
    except ChainValidationError as exc:
        raise ConfigTemplateValidationError(f"{label}: {exc}") from exc


def _normalize_node_code(raw: Any, *, label: str) -> dict[str, Any]:
    if raw is None or raw == {} or raw == "":
        return {}
    if isinstance(raw, str):
        raw = _json_loads(raw, {})
    if not isinstance(raw, Mapping):
        raise ConfigTemplateValidationError(f"{label} 必须为对象")

    try:
        assert_no_plaintext_secrets(dict(raw), label)
    except ChainValidationError as exc:
        raise ConfigTemplateValidationError(str(exc)) from exc

    repo_url = str(raw.get("repo_url") or raw.get("git_repo") or "").strip()
    tag = str(raw.get("tag") or raw.get("release_tag") or "").strip()
    branch = str(raw.get("branch") or "").strip()
    ref = str(raw.get("ref") or "").strip()
    subdir = _clean_rel_path(raw.get("subdir"), label=f"{label}.subdir")
    obs_path = str(raw.get("obs_path") or "").strip()
    raw_repo_id = raw.get("code_repo_id")
    code_repo_id: Optional[int] = None
    if raw_repo_id not in (None, "", 0, "0"):
        try:
            code_repo_id = int(raw_repo_id)
        except (TypeError, ValueError) as exc:
            raise ConfigTemplateValidationError(f"{label}.code_repo_id 必须为整数") from exc

    require_release_tag = bool(raw.get("require_release_tag", False))
    source_type = str(raw.get("source_type") or ("obs" if (obs_path and not repo_url) else "git")).strip().lower()
    if source_type not in ("git", "obs"):
        raise ConfigTemplateValidationError(f"{label}.source_type 仅支持 git 或 obs")

    if not any((repo_url, tag, branch, ref, subdir, obs_path, code_repo_id, require_release_tag)):
        return {}

    if require_release_tag:
        if source_type != "git":
            raise ConfigTemplateValidationError(f"{label}: 仅 Git 代码源支持 require_release_tag")
        eff_tag = tag or ref
        try:
            validate_release_tag_format({"repo_url": repo_url, "release_tag": eff_tag, "require_release_tag": True})
        except ReleaseTagAdmissionError as exc:
            raise ConfigTemplateValidationError(f"{label}: {exc}") from exc

    out: dict[str, Any] = {
        "source_type": source_type,
        "require_release_tag": require_release_tag,
    }
    if code_repo_id is not None:
        out["code_repo_id"] = code_repo_id
    if repo_url:
        out["repo_url"] = repo_url
    if tag:
        out["tag"] = tag
        out["release_tag"] = tag
    if branch:
        out["branch"] = branch
    if ref:
        out["ref"] = ref
    if subdir:
        out["subdir"] = subdir
    if obs_path:
        out["obs_path"] = obs_path
    return out


def normalize_pipeline_config(raw: Any, *, label: str = "pipeline_config") -> dict[str, Any]:
    """Normalize ordered single-case streaming pipeline nodes configuration."""
    if raw is None or raw == {} or raw == "":
        return {"enabled": False, "topology": "linear", "runner_mode": "auto", "specialty": "", "nodes": []}
    if isinstance(raw, str):
        raw = _json_loads(raw, {})
    if not isinstance(raw, Mapping):
        raise ConfigTemplateValidationError(f"{label} 必须为对象")

    try:
        assert_no_plaintext_secrets(dict(raw), label)
    except ChainValidationError as exc:
        raise ConfigTemplateValidationError(str(exc)) from exc

    topology = str(raw.get("topology") or "linear").strip().lower()
    if topology != "linear":
        raise ConfigTemplateValidationError(f"{label}.topology 当前仅支持 linear，收到 {topology!r}")

    runner_mode = str(raw.get("runner_mode") or "auto").strip().lower()
    if runner_mode not in VALID_RUNNER_MODES:
        raise ConfigTemplateValidationError(
            f"{label}.runner_mode 非法: {runner_mode!r}，允许值: {list(VALID_RUNNER_MODES)}"
        )

    specialty = str(raw.get("specialty") or "").strip().lower()
    raw_nodes = raw.get("nodes")
    if raw_nodes is None:
        raw_nodes = raw.get("stages") or []
    if not isinstance(raw_nodes, list):
        raise ConfigTemplateValidationError(f"{label}.nodes 必须为数组")
    if len(raw_nodes) > MAX_PIPELINE_NODES:
        raise ConfigTemplateValidationError(f"{label}.nodes 最多支持 {MAX_PIPELINE_NODES} 个节点")

    # Sort by explicit order only if caller supplied non-uniform order values; otherwise preserve list order.
    indexed_nodes = list(enumerate(raw_nodes))
    nodes_out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, node_raw in indexed_nodes:
        if not isinstance(node_raw, Mapping):
            raise ConfigTemplateValidationError(f"{label}.nodes[{idx}] 必须为对象")
        raw_nid = str(node_raw.get("node_id") or "").strip()
        if not raw_nid:
            raw_nid = f"stage-{idx + 1}"
        try:
            node_id = sanitize_path_segment(raw_nid, label=f"{label}.nodes[{idx}].node_id", allow_sanitize=False)
        except Exception as exc:
            raise ConfigTemplateValidationError(str(exc)) from exc
        if node_id in seen_ids:
            raise ConfigTemplateValidationError(f"{label}.nodes 中存在重复 node_id: {node_id!r}")
        seen_ids.add(node_id)

        exec_mode = str(node_raw.get("execution_mode") or "").strip().lower()
        if exec_mode and exec_mode not in VALID_EXECUTION_MODES:
            raise ConfigTemplateValidationError(
                f"{label}.nodes[{idx}].execution_mode 非法: {exec_mode!r}，允许值: {list(VALID_EXECUTION_MODES)}"
            )

        image = str(node_raw.get("image") or node_raw.get("image_name") or "").strip()
        entrypoint = _clean_entrypoint(node_raw.get("entrypoint"), label=f"{label}.nodes[{idx}].entrypoint")
        code_raw = node_raw.get("code") if node_raw.get("code") is not None else node_raw.get("batch_code_source")
        code = _normalize_node_code(code_raw, label=f"{label}.nodes[{idx}].code")

        raw_qc_ov = node_raw.get("qc_override")
        if raw_qc_ov is None and isinstance(node_raw.get("verifier_code_source"), Mapping) and node_raw.get("verifier_code_source"):
            v_src = node_raw["verifier_code_source"]
            raw_qc_ov = {
                "enabled": True,
                "repo_url": v_src.get("repo_url", ""),
                "tag": v_src.get("tag") or v_src.get("release_tag") or "",
                "subdir": v_src.get("subdir", ""),
                "entrypoint": (node_raw.get("verifier_config") or {}).get("verifier_script_ref", ""),
                "require_release_tag": bool(v_src.get("require_release_tag", False)),
            }
        qc_override = normalize_qc_config(raw_qc_ov, label=f"{label}.nodes[{idx}].qc_override")
        if not qc_override:
            qc_override = None

        raw_conc = node_raw.get("max_concurrency")
        try:
            max_conc = int(raw_conc) if raw_conc not in (None, "") else 4
        except (TypeError, ValueError) as exc:
            raise ConfigTemplateValidationError(f"{label}.nodes[{idx}].max_concurrency 必须为整数") from exc
        if max_conc < 1 or max_conc > 10000:
            raise ConfigTemplateValidationError(f"{label}.nodes[{idx}].max_concurrency 必须在 1..10000 之间")

        raw_sbx = node_raw.get("sandbox_config_id")
        sandbox_config_id: Optional[int] = None
        if raw_sbx not in (None, "", 0, "0"):
            try:
                sandbox_config_id = int(raw_sbx)
            except (TypeError, ValueError) as exc:
                raise ConfigTemplateValidationError(f"{label}.nodes[{idx}].sandbox_config_id 必须为整数") from exc

        raw_timeout = node_raw.get("timeout_seconds")
        timeout_seconds: Optional[int] = None
        if raw_timeout not in (None, "", 0, "0"):
            try:
                timeout_seconds = int(raw_timeout)
            except (TypeError, ValueError) as exc:
                raise ConfigTemplateValidationError(f"{label}.nodes[{idx}].timeout_seconds 必须为整数") from exc
            if timeout_seconds < 15 or timeout_seconds > 36000:
                raise ConfigTemplateValidationError(f"{label}.nodes[{idx}].timeout_seconds 必须在 15..36000 之间")

        raw_sbx_type = str(node_raw.get("sandbox_type") or "").strip().lower()
        if raw_sbx_type and raw_sbx_type not in VALID_SANDBOX_TYPES:
            raise ConfigTemplateValidationError(
                f"{label}.nodes[{idx}].sandbox_type 非法: {raw_sbx_type!r}，允许值: {list(VALID_SANDBOX_TYPES)}"
            )

        raw_driver = str(node_raw.get("produce_driver") or "").strip().lower()
        if raw_driver and raw_driver not in VALID_PRODUCE_DRIVERS:
            raise ConfigTemplateValidationError(
                f"{label}.nodes[{idx}].produce_driver 非法: {raw_driver!r}，允许值: {list(VALID_PRODUCE_DRIVERS)}"
            )

        raw_obs_up = str(node_raw.get("obs_upload_mode") or node_raw.get("obs_upload") or "").strip().lower()
        if raw_obs_up and raw_obs_up not in VALID_OBS_UPLOAD_MODES:
            raise ConfigTemplateValidationError(
                f"{label}.nodes[{idx}].obs_upload_mode 非法: {raw_obs_up!r}，允许值: {list(VALID_OBS_UPLOAD_MODES)}"
            )

        raw_hc_id = node_raw.get("harness_config_id")
        node_hc_id: Optional[int] = None
        if raw_hc_id not in (None, "", 0, "0"):
            try:
                node_hc_id = int(raw_hc_id)
            except (TypeError, ValueError) as exc:
                raise ConfigTemplateValidationError(f"{label}.nodes[{idx}].harness_config_id 必须为整数") from exc

        scheme_preset = str(node_raw.get("scheme_preset") or "").strip()

        raw_node_slots = node_raw.get("model_slots")
        norm_node_slots: dict[str, Any] = {}
        if isinstance(raw_node_slots, Mapping) and raw_node_slots:
            unknown_slots = set(raw_node_slots.keys()) - VALID_MODEL_SLOTS
            if unknown_slots:
                raise ConfigTemplateValidationError(
                    f"{label}.nodes[{idx}].model_slots 包含未知模型槽: {sorted(unknown_slots)}"
                )
            for slot_k, slot_v in raw_node_slots.items():
                if not isinstance(slot_v, Mapping):
                    continue
                role_norm = _normalize_model_role(slot_v, label=f"{label}.nodes[{idx}].model_slots.{slot_k}")
                slot_out: dict[str, Any] = {}
                if role_norm["model_name"]:
                    slot_out["id"] = role_norm["model_name"]
                if role_norm["url"]:
                    slot_out["base_url"] = role_norm["url"]
                if role_norm["invite_code"]:
                    slot_out["invite_code"] = role_norm["invite_code"]
                if role_norm.get("secret_ref"):
                    slot_out["secret_ref"] = role_norm["secret_ref"]
                if slot_v.get("route"):
                    slot_out["route"] = str(slot_v["route"]).strip()
                if slot_v.get("api_type"):
                    slot_out["api_type"] = str(slot_v["api_type"]).strip()
                if slot_out:
                    norm_node_slots[slot_k] = slot_out

        node_entry: dict[str, Any] = {
            "node_id": node_id,
            "name": str(node_raw.get("name") or "").strip() or node_id,
            "order": idx,
            "execution_mode": exec_mode,
            "harness_type": str(node_raw.get("harness_type") or "").strip(),
            "image": image,
            "code": code,
            "entrypoint": entrypoint,
            "queue_id": str(node_raw.get("queue_id") or "").strip(),
            "max_concurrency": max_conc,
            "sandbox_config_id": sandbox_config_id,
            "qc_override": qc_override,
        }
        if timeout_seconds is not None:
            node_entry["timeout_seconds"] = timeout_seconds
        if raw_sbx_type:
            node_entry["sandbox_type"] = raw_sbx_type
        if raw_driver:
            node_entry["produce_driver"] = raw_driver
        if raw_obs_up:
            node_entry["obs_upload_mode"] = raw_obs_up
        if node_hc_id is not None:
            node_entry["harness_config_id"] = node_hc_id
        if scheme_preset:
            node_entry["scheme_preset"] = scheme_preset
        if norm_node_slots:
            node_entry["model_slots"] = norm_node_slots
        nodes_out.append(node_entry)

    explicit_enabled = raw.get("enabled")
    if explicit_enabled is False:
        enabled = False
    elif explicit_enabled is True:
        enabled = len(nodes_out) > 0
    else:
        enabled = len(nodes_out) >= 2

    out_pipe: dict[str, Any] = {
        "enabled": enabled,
        "topology": topology,
        "runner_mode": runner_mode,
        "specialty": specialty,
        "nodes": nodes_out,
    }
    if raw.get("timeout_seconds") not in (None, "", 0, "0"):
        try:
            pt = int(raw["timeout_seconds"])
            if 15 <= pt <= 36000:
                out_pipe["timeout_seconds"] = pt
        except (TypeError, ValueError):
            pass
    if raw.get("max_ttl_seconds") not in (None, "", 0, "0"):
        try:
            pm = int(raw["max_ttl_seconds"])
            if 60 <= pm <= 36000:
                out_pipe["max_ttl_seconds"] = pm
        except (TypeError, ValueError):
            pass
    return out_pipe


def _normalize_model_role(raw: Any, *, label: str) -> dict[str, str]:
    if raw is None or raw == {} or raw == "":
        return {"model_name": "", "url": "", "invite_code": ""}
    if not isinstance(raw, Mapping):
        raise ConfigTemplateValidationError(f"{label} 必须为对象")
    try:
        assert_no_plaintext_secrets(dict(raw), label)
    except ChainValidationError as exc:
        raise ConfigTemplateValidationError(str(exc)) from exc
    out = {
        "model_name": str(raw.get("model_name") or raw.get("model_id") or raw.get("model") or "").strip(),
        "url": str(raw.get("url") or raw.get("base_url") or raw.get("model_base_url") or "").strip(),
        "invite_code": str(raw.get("invite_code") or "").strip(),
    }
    sref = str(raw.get("secret_ref") or "").strip()
    if sref:
        out["secret_ref"] = sref
    return out


def normalize_model_config(
    raw: Any,
    *,
    legacy_model_id: str = "",
    legacy_base_url: str = "",
    legacy_invite_code: str = "",
    legacy_agents_json: str = "[]",
) -> dict[str, dict[str, str]]:
    """Normalize structured ``{main, evaluator, user}`` model config with legacy hydration."""
    if isinstance(raw, str):
        raw = _json_loads(raw, {})
    if raw is not None and not isinstance(raw, Mapping):
        raise ConfigTemplateValidationError("model_config 必须为对象")
    raw_map = dict(raw or {})

    main = _normalize_model_role(raw_map.get("main"), label="model_config.main")
    evaluator = _normalize_model_role(raw_map.get("evaluator"), label="model_config.evaluator")
    user_role = _normalize_model_role(
        raw_map.get("user") if raw_map.get("user") is not None else raw_map.get("user_simulator"),
        label="model_config.user",
    )

    # Hydrate empty fields from legacy flat columns / agents_json for backward compatibility
    if not main["model_name"] and legacy_model_id:
        main["model_name"] = str(legacy_model_id).strip()
    if not main["url"] and legacy_base_url:
        main["url"] = str(legacy_base_url).strip()
    if not main["invite_code"] and legacy_invite_code:
        main["invite_code"] = str(legacy_invite_code).strip()

    agents = _json_loads(legacy_agents_json, [])
    if isinstance(agents, list):
        for ag in agents:
            if not isinstance(ag, Mapping):
                continue
            aname = str(ag.get("name") or "").strip().lower()
            if aname == "evaluator":
                if not evaluator["model_name"] and ag.get("model"):
                    evaluator["model_name"] = str(ag.get("model")).strip()
                if not evaluator["url"] and ag.get("base_url"):
                    evaluator["url"] = str(ag.get("base_url")).strip()
                if not evaluator["invite_code"] and ag.get("invite_code"):
                    evaluator["invite_code"] = str(ag.get("invite_code")).strip()
            elif aname in _USER_AGENT_NAMES:
                if not user_role["model_name"] and ag.get("model"):
                    user_role["model_name"] = str(ag.get("model")).strip()
                if not user_role["url"] and ag.get("base_url"):
                    user_role["url"] = str(ag.get("base_url")).strip()
                if not user_role["invite_code"] and ag.get("invite_code"):
                    user_role["invite_code"] = str(ag.get("invite_code")).strip()

    result: dict[str, dict[str, str]] = {
        "main": main,
        "evaluator": evaluator,
        "user": user_role,
    }
    if raw_map.get("qc") is not None and raw_map.get("qc") != {}:
        qc_role = _normalize_model_role(raw_map.get("qc"), label="model_config.qc")
        if any(qc_role.values()):
            result["qc"] = qc_role
    return result


def normalize_harness_config(
    raw: Any,
    *,
    legacy_harness_type: str = "",
    legacy_model_api_type: str = "",
) -> dict[str, Any]:
    """Normalize structured ``harness_config`` synced with top-level ``harness_type``."""
    if isinstance(raw, str):
        raw = _json_loads(raw, {})
    if raw is not None and not isinstance(raw, Mapping):
        raise ConfigTemplateValidationError("harness_config 必须为对象")
    raw_map = dict(raw or {})
    try:
        assert_no_plaintext_secrets(raw_map, "harness_config")
    except ChainValidationError as exc:
        raise ConfigTemplateValidationError(str(exc)) from exc

    ht = str(raw_map.get("harness_type") or legacy_harness_type or "openclaw").strip() or "openclaw"
    api_type = str(raw_map.get("model_api_type") or legacy_model_api_type or "").strip()

    def _opt_int(key: str) -> Optional[int]:
        val = raw_map.get(key)
        if val in (None, "", 0, "0"):
            return None
        try:
            num = int(val)
        except (TypeError, ValueError) as exc:
            raise ConfigTemplateValidationError(f"harness_config.{key} 必须为整数") from exc
        if num < 0:
            raise ConfigTemplateValidationError(f"harness_config.{key} 不能为负数")
        return num

    extra = raw_map.get("extra_params")
    if extra is None:
        extra = {}
    elif not isinstance(extra, Mapping):
        raise ConfigTemplateValidationError("harness_config.extra_params 必须为对象")
    else:
        extra = dict(extra)

    out_hc: dict[str, Any] = {
        "harness_type": ht,
        "harness_config_id": _opt_int("harness_config_id"),
        "harness_config_version_id": _opt_int("harness_config_version_id"),
        "model_api_type": api_type,
        "sandbox_config_id": _opt_int("sandbox_config_id"),
        "queue_id": str(raw_map.get("queue_id") or "").strip(),
        "concurrent_num": _opt_int("concurrent_num"),
        "extra_params": extra,
    }

    raw_driver = str(raw_map.get("produce_driver") or "").strip().lower()
    if raw_driver:
        if raw_driver not in VALID_PRODUCE_DRIVERS:
            raise ConfigTemplateValidationError(
                f"harness_config.produce_driver 非法: {raw_driver!r}，允许值: {list(VALID_PRODUCE_DRIVERS)}"
            )
        out_hc["produce_driver"] = raw_driver

    raw_obs_up = str(raw_map.get("obs_upload_mode") or raw_map.get("obs_upload") or "").strip().lower()
    if raw_obs_up:
        if raw_obs_up not in VALID_OBS_UPLOAD_MODES:
            raise ConfigTemplateValidationError(
                f"harness_config.obs_upload_mode 非法: {raw_obs_up!r}，允许值: {list(VALID_OBS_UPLOAD_MODES)}"
            )
        out_hc["obs_upload_mode"] = raw_obs_up

    raw_scheme = str(raw_map.get("scheme_preset") or "").strip()
    if raw_scheme:
        out_hc["scheme_preset"] = raw_scheme

    raw_timeout = raw_map.get("timeout_seconds")
    if raw_timeout not in (None, "", 0, "0"):
        try:
            t_sec = int(raw_timeout)
        except (TypeError, ValueError) as exc:
            raise ConfigTemplateValidationError("harness_config.timeout_seconds 必须为整数") from exc
        if t_sec < 15 or t_sec > 36000:
            raise ConfigTemplateValidationError("harness_config.timeout_seconds 必须在 15..36000 之间")
        out_hc["timeout_seconds"] = t_sec

    return out_hc


def serialize_template_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a raw SQLite ``config_templates`` row into an API-ready dictionary."""
    d = dict(row)
    harness_type = str(d.get("harness_type") or "openclaw").strip() or "openclaw"
    model_api_type = str(d.get("model_api_type") or "").strip()

    pipeline_raw = _json_loads(d.get("pipeline_config_json"), {})
    qc_raw = _json_loads(d.get("qc_config_json"), {})
    tags_raw = _json_loads(d.get("tags_json"), [])
    model_raw = _json_loads(d.get("model_config_json"), {})
    harness_raw = _json_loads(d.get("harness_config_json"), {})
    archive_raw = _json_loads(d.get("archive_config_json"), {})

    try:
        pipeline_cfg = normalize_pipeline_config(pipeline_raw)
    except ConfigTemplateValidationError:
        pipeline_cfg = {"enabled": False, "topology": "linear", "runner_mode": "auto", "specialty": "", "nodes": []}
    try:
        qc_cfg = normalize_qc_config(qc_raw)
    except ConfigTemplateValidationError:
        qc_cfg = {}
    try:
        tags = normalize_tags(tags_raw)
    except ConfigTemplateValidationError:
        tags = []
    try:
        models_cfg = normalize_model_config(
            model_raw,
            legacy_model_id=str(d.get("model_id") or ""),
            legacy_base_url=str(d.get("model_base_url") or ""),
            legacy_invite_code=str(d.get("invite_code") or ""),
            legacy_agents_json=str(d.get("agents_json") or "[]"),
        )
    except ConfigTemplateValidationError:
        models_cfg = {
            "main": {"model_name": str(d.get("model_id") or ""), "url": str(d.get("model_base_url") or ""), "invite_code": str(d.get("invite_code") or "")},
            "evaluator": {"model_name": "", "url": "", "invite_code": ""},
            "user": {"model_name": "", "url": "", "invite_code": ""},
        }
    try:
        harness_cfg = normalize_harness_config(
            harness_raw,
            legacy_harness_type=harness_type,
            legacy_model_api_type=model_api_type,
        )
    except ConfigTemplateValidationError:
        harness_cfg = {"harness_type": harness_type, "model_api_type": model_api_type, "extra_params": {}}
    try:
        archive_cfg = normalize_archive_config(archive_raw)
    except ConfigTemplateValidationError:
        archive_cfg = normalize_archive_config({})

    return {
        "id": int(d["id"]),
        "name": str(d.get("name") or "默认配置"),
        "description": str(d.get("description") or ""),
        "owner": str(d.get("owner") or ""),
        "is_default": int(d.get("is_default") or 0),
        "harness_type": harness_cfg.get("harness_type") or harness_type,
        "model_base_url": str(d.get("model_base_url") or models_cfg["main"]["url"] or ""),
        "invite_code": str(d.get("invite_code") or models_cfg["main"]["invite_code"] or "pangu"),
        "model_api_type": str(d.get("model_api_type") or harness_cfg.get("model_api_type") or ""),
        "model_id": str(d.get("model_id") or models_cfg["main"]["model_name"] or ""),
        "agents_json": str(d.get("agents_json") or "[]"),
        "image_name": str(d.get("image_name") or ""),
        "code_repo_id": d.get("code_repo_id"),
        "pipeline_config": pipeline_cfg,
        "qc_config": qc_cfg,
        "tags": tags,
        "models_config": models_cfg,
        "harness_config": harness_cfg,
        "archive_config": archive_cfg,
        "created_at": str(d.get("created_at") or ""),
        "updated_at": str(d.get("updated_at") or ""),
    }


class ConfigTemplateCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, protected_namespaces=())

    name: str = "默认配置"
    description: str = ""
    harness_type: str = "openclaw"
    model_base_url: str = ""
    invite_code: str = "pangu"
    model_api_type: str = ""
    model_id: str = ""
    agents_json: str = "[]"
    image_name: str = ""
    code_repo_id: Optional[int] = None
    # TEAM-277 / TEAM-286: structured config categories
    pipeline_config: Optional[dict[str, Any]] = None
    qc_config: Optional[dict[str, Any]] = None
    tags: Optional[list[str]] = None
    models_config: Optional[dict[str, Any]] = Field(
        default=None,
        validation_alias=AliasChoices("model_config", "models_config"),
        serialization_alias="model_config",
    )
    harness_config: Optional[dict[str, Any]] = None
    archive_config: Optional[dict[str, Any]] = None


class ConfigTemplateUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, protected_namespaces=())

    name: Optional[str] = None
    description: Optional[str] = None
    harness_type: Optional[str] = None
    model_base_url: Optional[str] = None
    invite_code: Optional[str] = None
    model_api_type: Optional[str] = None
    model_id: Optional[str] = None
    agents_json: Optional[str] = None
    image_name: Optional[str] = None
    code_repo_id: Optional[int] = None
    # TEAM-277 / TEAM-286: structured config categories
    pipeline_config: Optional[dict[str, Any]] = None
    qc_config: Optional[dict[str, Any]] = None
    tags: Optional[list[str]] = None
    models_config: Optional[dict[str, Any]] = Field(
        default=None,
        validation_alias=AliasChoices("model_config", "models_config"),
        serialization_alias="model_config",
    )
    harness_config: Optional[dict[str, Any]] = None
    archive_config: Optional[dict[str, Any]] = None


class ConfigTemplateInfo(BaseModel):
    model_config = ConfigDict(populate_by_name=True, protected_namespaces=())

    id: int
    name: str = "默认配置"
    description: str = ""
    owner: str
    is_default: int = 0
    harness_type: str = "openclaw"
    model_base_url: str = ""
    invite_code: str = "pangu"
    model_api_type: str = ""
    model_id: str = ""
    agents_json: str = "[]"
    image_name: str = ""
    code_repo_id: Optional[int] = None
    pipeline_config: dict[str, Any] = Field(default_factory=dict)
    qc_config: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    models_config: dict[str, Any] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("model_config", "models_config"),
        serialization_alias="model_config",
    )
    harness_config: dict[str, Any] = Field(default_factory=dict)
    archive_config: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""


class ConfigTemplateEnsureRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, protected_namespaces=())

    harness_type: Optional[str] = None
    release_tag: Optional[str] = None
    only_if_empty: bool = False


class ConfigTemplateEnsureResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, protected_namespaces=())

    created: bool
    template: ConfigTemplateInfo


def build_default_general_agent_template(
    *,
    name: str = DEFAULT_GENERAL_AGENT_TEMPLATE_NAME,
    description: str = DEFAULT_GENERAL_AGENT_TEMPLATE_DESCRIPTION,
    harness_type: str = DEFAULT_GENERAL_AGENT_HARNESS,
    image_name: str = DEFAULT_GENERAL_AGENT_IMAGE,
    code_repo_id: Optional[int] = None,
    repo_url: str = DEFAULT_GENERAL_AGENT_REPO_URL,
    release_tag: str = DEFAULT_GENERAL_AGENT_RELEASE_TAG,
    batch_subdir: str = DEFAULT_GENERAL_AGENT_BATCH_SUBDIR,
    batch_entrypoint: str = DEFAULT_GENERAL_AGENT_BATCH_ENTRYPOINT,
    qc_subdir: str = DEFAULT_GENERAL_AGENT_QC_SUBDIR,
    qc_entrypoint: str = "",
    require_release_tag: bool = False,
    queue_id: str = "",
    concurrent_num: int = DEFAULT_GENERAL_AGENT_CONCURRENCY,
    harness_config_id: Optional[int] = None,
    harness_config_version_id: Optional[int] = None,
    sandbox_config_id: Optional[int] = None,
    model_api_type: str = DEFAULT_GENERAL_AGENT_MODEL_API_TYPE,
    tags: Optional[list[str]] = None,
    main_model: str = DEFAULT_GENERAL_AGENT_MAIN_MODEL,
    main_url: str = DEFAULT_GENERAL_AGENT_MAIN_URL,
    main_invite_code: str = DEFAULT_GENERAL_AGENT_INVITE_CODE,
    evaluator_model: str = DEFAULT_GENERAL_AGENT_EVALUATOR_MODEL,
    evaluator_url: str = DEFAULT_GENERAL_AGENT_EVALUATOR_URL,
    evaluator_invite_code: str = DEFAULT_GENERAL_AGENT_INVITE_CODE,
    user_model: str = DEFAULT_GENERAL_AGENT_USER_MODEL,
    user_url: str = DEFAULT_GENERAL_AGENT_USER_URL,
    user_invite_code: str = DEFAULT_GENERAL_AGENT_INVITE_CODE,
    archive_config: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build a schema-validated, zero-secret default config template for ``team/general-agent``.

    Covers all 5 TEAM-277 structured configuration domains and stays compatible with both
    single-instance execution (TEAM-277) and single-stage/multi-stage ``/api/chains``
    auto-routing (TEAM-277 / TEAM-283).
    """
    eff_name = str(name or DEFAULT_GENERAL_AGENT_TEMPLATE_NAME).strip() or DEFAULT_GENERAL_AGENT_TEMPLATE_NAME
    eff_desc = str(description or "").strip()
    eff_harness = str(harness_type or DEFAULT_GENERAL_AGENT_HARNESS).strip() or DEFAULT_GENERAL_AGENT_HARNESS
    eff_image = str(image_name or DEFAULT_GENERAL_AGENT_IMAGE).strip() or DEFAULT_GENERAL_AGENT_IMAGE
    eff_repo_url = str(repo_url or DEFAULT_GENERAL_AGENT_REPO_URL).strip() or DEFAULT_GENERAL_AGENT_REPO_URL
    eff_tag = str(release_tag or DEFAULT_GENERAL_AGENT_RELEASE_TAG).strip() or DEFAULT_GENERAL_AGENT_RELEASE_TAG
    eff_batch_subdir = str(batch_subdir or DEFAULT_GENERAL_AGENT_BATCH_SUBDIR).strip()
    eff_batch_entry = str(batch_entrypoint or DEFAULT_GENERAL_AGENT_BATCH_ENTRYPOINT).strip()
    eff_qc_subdir = str(qc_subdir or DEFAULT_GENERAL_AGENT_QC_SUBDIR).strip()
    eff_qc_entry = str(qc_entrypoint or "").strip()
    eff_queue = str(queue_id or "").strip()
    eff_conc = max(1, int(concurrent_num or DEFAULT_GENERAL_AGENT_CONCURRENCY))
    eff_api_type = str(model_api_type or DEFAULT_GENERAL_AGENT_MODEL_API_TYPE).strip()

    pipeline_cfg = normalize_pipeline_config(
        {
            "enabled": True,
            "topology": "linear",
            "runner_mode": "auto",
            "specialty": "general",
            "nodes": [
                {
                    "node_id": "stage-1-produce",
                    "name": "阶段 1：批跑生产与质检",
                    "order": 0,
                    "execution_mode": "produce_and_verify",
                    "harness_type": eff_harness,
                    "image": eff_image,
                    "code": {
                        "source_type": "git",
                        "repo_url": eff_repo_url,
                        "tag": eff_tag,
                        "release_tag": eff_tag,
                        "subdir": eff_batch_subdir,
                        "require_release_tag": bool(require_release_tag),
                    },
                    "entrypoint": eff_batch_entry,
                    "queue_id": eff_queue,
                    "max_concurrency": eff_conc,
                    "sandbox_config_id": sandbox_config_id,
                    "qc_override": None,
                }
            ],
        }
    )

    qc_cfg = normalize_qc_config(
        {
            "enabled": True,
            "repo_url": eff_repo_url,
            "tag": eff_tag,
            "subdir": eff_qc_subdir,
            "entrypoint": eff_qc_entry,
            "require_release_tag": bool(require_release_tag),
        }
    )

    norm_tags = normalize_tags(list(DEFAULT_GENERAL_AGENT_TAGS) if tags is None else tags)

    models_cfg = normalize_model_config(
        {
            "main": {
                "model_name": str(main_model or "").strip(),
                "url": str(main_url or "").strip(),
                "invite_code": str(main_invite_code or DEFAULT_GENERAL_AGENT_INVITE_CODE).strip(),
            },
            "evaluator": {
                "model_name": str(evaluator_model or "").strip(),
                "url": str(evaluator_url or "").strip(),
                "invite_code": str(evaluator_invite_code or DEFAULT_GENERAL_AGENT_INVITE_CODE).strip(),
            },
            "user": {
                "model_name": str(user_model or "").strip(),
                "url": str(user_url or "").strip(),
                "invite_code": str(user_invite_code or DEFAULT_GENERAL_AGENT_INVITE_CODE).strip(),
            },
        }
    )

    harness_cfg = normalize_harness_config(
        {
            "harness_type": eff_harness,
            "harness_config_id": harness_config_id,
            "harness_config_version_id": harness_config_version_id,
            "model_api_type": eff_api_type,
            "sandbox_config_id": sandbox_config_id,
            "queue_id": eff_queue,
            "concurrent_num": eff_conc,
            "extra_params": {},
        }
    )

    legacy_agents = [
        {
            "name": "evaluator",
            "model": models_cfg["evaluator"]["model_name"],
            "provider": "local-evaluator",
            "base_url": models_cfg["evaluator"]["url"],
            "api": "anthropic-messages",
            "invite_code": models_cfg["evaluator"]["invite_code"],
        },
        {
            "name": "user_simulator",
            "model": models_cfg["user"]["model_name"],
            "provider": "user-simulator",
            "base_url": models_cfg["user"]["url"],
            "api": eff_api_type or DEFAULT_GENERAL_AGENT_MODEL_API_TYPE,
            "invite_code": models_cfg["user"]["invite_code"],
        },
    ]

    return {
        "name": eff_name,
        "description": eff_desc,
        "harness_type": harness_cfg["harness_type"],
        "model_base_url": models_cfg["main"]["url"],
        "invite_code": models_cfg["main"]["invite_code"] or DEFAULT_GENERAL_AGENT_INVITE_CODE,
        "model_api_type": harness_cfg["model_api_type"],
        "model_id": models_cfg["main"]["model_name"],
        "agents_json": json.dumps(legacy_agents, ensure_ascii=False),
        "image_name": eff_image,
        "code_repo_id": code_repo_id,
        "pipeline_config": pipeline_cfg,
        "qc_config": qc_cfg,
        "tags": norm_tags,
        "model_config": models_cfg,
        "harness_config": harness_cfg,
        "archive_config": normalize_archive_config(archive_config),
    }
