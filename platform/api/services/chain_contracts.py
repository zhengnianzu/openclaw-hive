"""Shared contract & validation bridge for HIVE native chains (TEAM-273).

Reuses ``pipeline_contracts.artifacts`` (TEAM-244 / TEAM-250), ``code_repo_sync``
release-tag admission (TEAM-246), ``queue_scheduler.normalize_specialty`` (TEAM-245),
and ``modules/03-trajectory-qa/qc_scripts/manifest.json`` discovery (TEAM-255).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence
from urllib.parse import quote
import uuid

from ..core.config import settings
from ..services.code_repo_sync import (
    ReleaseTagAdmissionError,
    validate_isolated_mount_dirs,
    validate_release_tag_format,
)
from ..services.queue_scheduler import normalize_specialty

# Make monorepo shared pipeline_contracts importable without third-party dependencies.
_THIS_FILE = Path(__file__).resolve()
_REPO_ROOT = _THIS_FILE.parents[6] if len(_THIS_FILE.parents) > 6 else _THIS_FILE.parents[3]
_TRAJ_QA_ROOT = _REPO_ROOT / "modules" / "03-trajectory-qa"
if (_TRAJ_QA_ROOT / "pipeline_contracts" / "__init__.py").is_file():
    if str(_TRAJ_QA_ROOT) not in sys.path:
        sys.path.insert(0, str(_TRAJ_QA_ROOT))

try:
    from pipeline_contracts.artifacts import (
        build_case_index_obs_uri,
        build_case_node_obs_uri,
        build_case_root_obs_uri,
        format_attempt_dir,
        sanitize_path_segment,
        validate_obs_uri,
    )
    from pipeline_contracts.errors import ContractValidationError, ObsPathError
except Exception:  # pragma: no cover - defensive standalone fallback
    class ContractValidationError(ValueError):
        pass

    class ObsPathError(ValueError):
        pass

    _SAFE_SEG = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")

    def validate_obs_uri(uri: str, *, field: str = "obs_uri", allow_bucket_root: bool = True) -> str:
        raw = str(uri or "").strip()
        if not raw.startswith("obs://") or ".." in raw or "\\" in raw:
            raise ObsPathError(f"无效的 OBS 地址: {raw!r}")
        rest = raw[len("obs://"):].rstrip("/")
        if not rest or "@" in rest.split("/", 1)[0]:
            raise ObsPathError(f"无效的 OBS 地址（含非法桶名或凭据）: {raw!r}")
        if not allow_bucket_root and "/" not in rest:
            raise ObsPathError(f"{field} 必须包含桶内子路径: {raw!r}")
        return raw.rstrip("/")

    def sanitize_path_segment(value: str, *, label: str = "segment", allow_sanitize: bool = True) -> str:
        s = str(value or "").strip()
        if not s or "/" in s or "\\" in s or ".." in s or not _SAFE_SEG.fullmatch(s):
            raise ObsPathError(f"非法的 {label}: {value!r}")
        return s

    def format_attempt_dir(attempt: int) -> str:
        return f"attempt-{int(attempt):03d}"

    def build_case_root_obs_uri(batch_prefix: str, case_id: str, *, sanitize: bool = True) -> str:
        return f"{validate_obs_uri(batch_prefix)}/tasks/{sanitize_path_segment(case_id, label='case_id', allow_sanitize=sanitize)}/"

    def build_case_index_obs_uri(batch_prefix: str, case_id: str, *, filename: str = "case_index.json", sanitize: bool = True) -> str:
        return build_case_root_obs_uri(batch_prefix, case_id, sanitize=sanitize) + filename

    def build_case_node_obs_uri(
        batch_prefix: str,
        case_id: str,
        node_id: str,
        attempt: int = 1,
        *,
        subpath: str | None = None,
        sanitize: bool = True,
    ) -> str:
        base = (
            f"{validate_obs_uri(batch_prefix)}/tasks/"
            f"{sanitize_path_segment(case_id, label='case_id', allow_sanitize=sanitize)}/"
            f"{sanitize_path_segment(node_id, label='node_id', allow_sanitize=sanitize)}/"
            f"{format_attempt_dir(attempt)}"
        )
        return f"{base}/{subpath.strip('/')}" if subpath else f"{base}/"


# Identical namespace to TEAM-250 case_artifact_store.py so traj_uuid matches byte-for-byte.
_TRAJ_UUID_NAMESPACE = uuid.UUID("a6220250-5e77-4f8d-9b30-2c4d9f1b2500")

VALID_EXECUTION_MODES = ("produce_and_verify", "produce_only", "verify_only")
VALID_RUNNER_MODES = ("auto", "local_sandbox", "hive_sandbox")
VALID_TOPOLOGIES = ("linear",)
HARNESS_OPTIONS = (
    "dsh",
    "lego",
    "claude-code",
    "openclaw",
    "openclaw-tui",
    "hermes",
    "jiuwenswarm-dev",
    "jiuwenswarm-xiaoyi",
    "openjiuwen",
    "opencode",
    "codex",
    "pi",
    "grok",
    "taichu",
    "general",
)
VALID_MODEL_SLOTS = frozenset({"main", "qc", "simulator", "evaluator"})
MAX_CHAIN_STAGES = 32
DEFAULT_MAX_CHAIN_CASES = 100000
MAX_CHAIN_CASES = int(os.environ.get("CHAIN_MAX_CASES", str(DEFAULT_MAX_CHAIN_CASES)) or DEFAULT_MAX_CHAIN_CASES)


def get_max_chain_cases() -> int:
    """Return the configured maximum cases allowed per chain batch (default 100,000)."""
    raw = os.environ.get("CHAIN_MAX_CASES")
    if raw is not None and str(raw).strip():
        try:
            val = int(str(raw).strip())
            if val >= 1:
                return val
        except ValueError:
            pass
    return max(1, int(MAX_CHAIN_CASES))
_QC_SCRIPT_REF_RE = re.compile(r"^([^@/\s]+)(?:@([^@/\s]+))?(?:/(.+))?$")
_CODE_SOURCE_MEANINGFUL_KEYS = (
    "code_repo_id",
    "repo_url",
    "obs_path",
    "release_tag",
    "tag",
    "ref",
    "branch",
    "commit_sha",
    "subdir",
    "require_release_tag",
)

_FORBIDDEN_SECRET_KEYS = frozenset({
    "api_key", "apikey", "raw_api_key", "secret_key", "secretkey",
    "access_key", "access_key_secret", "private_key", "auth_token",
    "access_token", "bearer_token", "password", "passwd", "client_secret",
    "openai_api_key", "anthropic_api_key", "deepseek_api_key",
})
_PLAINTEXT_SECRET_RE = (
    re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])[pr]k_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}"),
    re.compile(r"(?i:\bbearer\s+[A-Za-z0-9._~+/=-]{12,})"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"https?://[^/\s:@]+:[^/\s@]+@"),
)
_COMBINED_PLAINTEXT_SECRET_RE = re.compile(
    "|".join(f"(?:{p.pattern})" for p in _PLAINTEXT_SECRET_RE)
)


class ChainValidationError(ValueError):
    """Raised when a chain batch or stage specification violates contract constraints."""


def sanitize_secret_text(text: str) -> str:
    out = str(text or "")
    for pat in _PLAINTEXT_SECRET_RE:
        out = pat.sub("[REDACTED]", out)
    return out


def _assert_no_plaintext_secrets_walk(
    value: Any,
    prefix: str,
    safe_str_cache: set[str],
) -> None:
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key)
            if key.strip().lower().replace("-", "_") in _FORBIDDEN_SECRET_KEYS:
                raise ChainValidationError(
                    f"禁止在 {prefix}.{key} 中传入明文密钥/凭据，请改为模型槽引用（secret_ref / route=template）"
                )
            _assert_no_plaintext_secrets_walk(item, f"{prefix}.{key}", safe_str_cache)
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_plaintext_secrets_walk(item, f"{prefix}[{idx}]", safe_str_cache)
    elif isinstance(value, str):
        if not value or value in safe_str_cache:
            return
        if _COMBINED_PLAINTEXT_SECRET_RE.search(value):
            raise ChainValidationError(f"检测到疑似明文凭据，禁止写入 {prefix}")
        if len(safe_str_cache) < 4096:
            safe_str_cache.add(value)


def assert_no_plaintext_secrets(value: Any, prefix: str = "config") -> None:
    """Fail-closed check blocking plaintext keys/tokens anywhere in chain definitions."""
    _assert_no_plaintext_secrets_walk(value, prefix, set())


def derive_traj_uuid(batch_id: str, case_id: str, node_id: str, attempt: int) -> str:
    safe_run = sanitize_path_segment(batch_id, label="batch_id", allow_sanitize=False)
    safe_case = sanitize_path_segment(case_id, label="case_id", allow_sanitize=False)
    safe_node = sanitize_path_segment(node_id, label="node_id", allow_sanitize=False)
    attempt_dir = format_attempt_dir(attempt)
    return str(uuid.uuid5(_TRAJ_UUID_NAMESPACE, f"{safe_run}:{safe_case}:{safe_node}:{attempt_dir}"))


def build_obs_browser_url(obs_uri: str | None, *, directory: bool = False) -> str | None:
    """Build direct read-only OBS browser link matching PipelineSandbox / obs.example.com."""
    base = (os.environ.get("EXTERNAL_OBS_URL") or getattr(settings, "EXTERNAL_OBS_URL", "") or "").strip().rstrip("/")
    if not base or not obs_uri:
        return None
    target = obs_uri.rstrip("/") + "/" if directory else obs_uri
    return f"{base}/#{quote(target, safe='')}"


def default_obs_root_for_batch(batch_id: str) -> str:
    bucket = (getattr(settings, "OBS_BUCKET", "") or "obs://rl-agentdata").strip().rstrip("/")
    if not bucket.startswith("obs://"):
        bucket = "obs://" + bucket.lstrip("/")
    return f"{bucket}/chains/{batch_id}"


def qc_scripts_root_dir() -> Path | None:
    """Locate repository ``modules/03-trajectory-qa/qc_scripts`` directory if present."""
    cand = _TRAJ_QA_ROOT / "qc_scripts"
    if (cand / "manifest.json").is_file():
        return cand
    return None


def list_qc_script_chains() -> list[dict[str, Any]]:
    """Read available verifier chains & versions from ``qc_scripts/manifest.json`` (TEAM-255)."""
    qc_dir = qc_scripts_root_dir()
    if qc_dir is None:
        return []
    manifest_path = qc_dir / "manifest.json"
    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    scripts = doc.get("scripts")
    if not isinstance(scripts, Mapping):
        return []
    out: list[dict[str, Any]] = []
    for chain_name, entry in scripts.items():
        if not isinstance(entry, Mapping):
            continue
        versions_raw = entry.get("versions") or {}
        versions: list[dict[str, Any]] = []
        if isinstance(versions_raw, Mapping):
            for ver_key, ver_meta in versions_raw.items():
                if not isinstance(ver_meta, Mapping):
                    continue
                versions.append({
                    "version": str(ver_key),
                    "entry": str(ver_meta.get("entry") or ""),
                    "path": str(ver_meta.get("path") or ""),
                    "ref": f"{chain_name}@{ver_key}" + (f"/{ver_meta['entry']}" if ver_meta.get("entry") else ""),
                })
        default_ver = str(entry.get("default") or "")
        out.append({
            "chain": str(chain_name),
            "category": str(entry.get("category") or ""),
            "description": str(entry.get("description") or ""),
            "default": default_ver,
            "default_ref": f"{chain_name}@{default_ver}" if default_ver else str(chain_name),
            "versions": versions,
        })
    return out


def is_configured_code_source(src: Mapping[str, Any] | None) -> bool:
    """Return True when a code source explicitly configures a remote/repo source (not default local mode)."""
    if not isinstance(src, Mapping) or not src:
        return False
    for key in _CODE_SOURCE_MEANINGFUL_KEYS:
        val = src.get(key)
        if isinstance(val, bool):
            if val:
                return True
        elif isinstance(val, str):
            if val.strip():
                return True
        elif val is not None:
            return True
    return False


def _validate_safe_rel_path(raw: str, *, label: str, allow_absolute: bool = False) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text) or "\\" in text:
        raise ChainValidationError(f"{label} 包含非法字符: {raw!r}")
    parts = [p for p in text.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise ChainValidationError(f"{label} 不允许包含 '.' 或 '..' 路径穿越段: {raw!r}")
    if not allow_absolute and text.startswith("/"):
        raise ChainValidationError(f"{label} 必须为相对路径: {raw!r}")
    return text if allow_absolute else "/".join(parts)


def validate_verifier_script_ref_syntax(script_ref: Any, *, label: str = "verifier_script_ref") -> str:
    """Validate ``<chain>[@<version>[/<subpath>]]`` syntax and block path traversal."""
    raw = str(script_ref or "").strip()
    if not raw:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw) or "\\" in raw:
        raise ChainValidationError(f"{label} 包含非法字符: {raw!r}")
    if raw.startswith("/") or ".." in Path(raw).parts:
        raise ChainValidationError(f"{label} 路径不允许越界: {raw!r}")
    m = _QC_SCRIPT_REF_RE.fullmatch(raw)
    if not m:
        raise ChainValidationError(
            f"{label} 格式无效（应为 <chain>@<version>[/<subpath>] 或 <chain>）: {raw!r}"
        )
    subpath = m.group(3)
    if subpath is not None:
        _validate_safe_rel_path(subpath, label=f"{label} 子路径", allow_absolute=False)
    return raw


def normalize_chain_code_source(
    raw_src: Mapping[str, Any] | None,
    *,
    label: str = "code_source",
) -> dict[str, Any]:
    """Normalize & validate a stage/profile ``batch_code_source`` or ``verifier_code_source``."""
    if not is_configured_code_source(raw_src):
        return {}
    src_obj = dict(raw_src or {})
    assert_no_plaintext_secrets(src_obj, label)

    obs_path = str(src_obj.get("obs_path") or "").strip()
    repo_url = str(src_obj.get("repo_url") or "").strip()
    raw_type = str(src_obj.get("source_type") or "").strip().lower()
    if not raw_type or raw_type == "repo_ref":
        src_type = "obs" if (obs_path and not repo_url) else "git"
    else:
        src_type = raw_type
    if src_type not in ("git", "obs"):
        raise ChainValidationError(f"{label}.source_type 仅支持 git 或 obs，收到 {raw_type!r}")

    code_repo_id = src_obj.get("code_repo_id")
    if code_repo_id in ("", None):
        code_repo_id = None
    else:
        try:
            code_repo_id = int(code_repo_id)
        except (TypeError, ValueError) as exc:
            raise ChainValidationError(f"{label}.code_repo_id 必须为整数") from exc

    release_tag = str(src_obj.get("release_tag") or "").strip()
    tag = str(src_obj.get("tag") or "").strip()
    if tag and not release_tag:
        release_tag = tag
    ref = str(src_obj.get("ref") or "").strip()
    commit_sha = str(src_obj.get("commit_sha") or "").strip()
    if commit_sha and not ref and not release_tag:
        ref = commit_sha
    branch = str(src_obj.get("branch") or "").strip()
    subdir = _validate_safe_rel_path(str(src_obj.get("subdir") or ""), label=f"{label}.subdir")
    mount_dir = _validate_safe_rel_path(
        str(src_obj.get("mount_dir") or ""),
        label=f"{label}.mount_dir",
        allow_absolute=True,
    )
    require_release_tag = bool(src_obj.get("require_release_tag", False))

    allowed_patterns = src_obj.get("allowed_tag_patterns")
    if allowed_patterns is not None:
        if not isinstance(allowed_patterns, (list, tuple)):
            raise ChainValidationError(f"{label}.allowed_tag_patterns 必须为正则字符串列表")
        allowed_patterns = [str(p).strip() for p in allowed_patterns if str(p).strip()]

    if src_type == "git" and not repo_url and code_repo_id is None:
        raise ChainValidationError(f"{label}: Git 代码源必须填写 repo_url 或 code_repo_id")
    if src_type == "obs" and not obs_path and code_repo_id is None:
        raise ChainValidationError(f"{label}: OBS 代码源必须填写 obs_path 或 code_repo_id")

    normalized: dict[str, Any] = {
        "source_type": src_type,
        "require_release_tag": require_release_tag,
    }
    if code_repo_id is not None:
        normalized["code_repo_id"] = code_repo_id
    if repo_url:
        normalized["repo_url"] = repo_url
    if obs_path:
        normalized["obs_path"] = obs_path
    if release_tag:
        normalized["release_tag"] = release_tag
        normalized["tag"] = release_tag
    if ref:
        normalized["ref"] = ref
    if branch:
        normalized["branch"] = branch
    if subdir:
        normalized["subdir"] = subdir
    if mount_dir:
        normalized["mount_dir"] = mount_dir
    if allowed_patterns:
        normalized["allowed_tag_patterns"] = allowed_patterns
    if src_obj.get("version"):
        normalized["version"] = str(src_obj["version"]).strip()
    if src_obj.get("main_python_file"):
        normalized["main_python_file"] = str(src_obj["main_python_file"]).strip()

    if require_release_tag:
        if src_type != "git":
            raise ChainValidationError(f"{label}: 仅 Git 代码源支持 require_release_tag 准入校验")
        try:
            validate_release_tag_format(normalized)
        except ReleaseTagAdmissionError as exc:
            raise ChainValidationError(f"{label}: {exc}") from exc

    return normalized


def validate_and_normalize_stages(
    stages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Validate linear stages, heterogenous configs, verifier refs, dual code sources, and secrets."""
    if not stages:
        raise ChainValidationError("至少需要配置 1 个执行阶段")
    if len(stages) > MAX_CHAIN_STAGES:
        raise ChainValidationError(f"单条线性链最多支持 {MAX_CHAIN_STAGES} 个阶段")

    assert_no_plaintext_secrets(list(stages), "stages")

    normalized_stages: list[dict[str, Any]] = []
    seen_nodes: set[str] = set()
    for idx, raw_stage in enumerate(stages):
        node_raw = str(raw_stage.get("node_id") or "").strip()
        try:
            node_id = sanitize_path_segment(node_raw, label=f"stages[{idx}].node_id", allow_sanitize=False)
        except ObsPathError as exc:
            raise ChainValidationError(str(exc)) from exc
        if node_id in seen_nodes:
            raise ChainValidationError(f"阶段 node_id 重复: {node_id!r}")
        seen_nodes.add(node_id)

        mode = str(raw_stage.get("execution_mode") or "produce_and_verify").strip().lower()
        if mode not in VALID_EXECUTION_MODES:
            raise ChainValidationError(
                f"stages[{idx}] ({node_id}) 的 execution_mode={mode!r} 非法，允许值: {list(VALID_EXECUTION_MODES)}"
            )

        max_conc = int(raw_stage.get("max_concurrency") or 4)
        if max_conc < 1 or max_conc > 10000:
            raise ChainValidationError(f"stages[{idx}] ({node_id}) 的 max_concurrency 必须在 1..10000 之间")

        model_slots = dict(raw_stage.get("model_slots") or {})
        unknown_slots = set(model_slots.keys()) - VALID_MODEL_SLOTS
        if unknown_slots:
            raise ChainValidationError(
                f"stages[{idx}] ({node_id}) 包含未知模型槽: {sorted(unknown_slots)}，允许值: {sorted(VALID_MODEL_SLOTS)}"
            )

        batch_src = normalize_chain_code_source(
            raw_stage.get("batch_code_source"), label=f"stages[{idx}].batch_code_source"
        )
        verifier_src = normalize_chain_code_source(
            raw_stage.get("verifier_code_source"), label=f"stages[{idx}].verifier_code_source"
        )
        if batch_src and verifier_src:
            try:
                validate_isolated_mount_dirs(
                    batch_src.get("mount_dir") or "",
                    verifier_src.get("mount_dir") or "",
                    sandbox_type=str(raw_stage.get("sandbox_type") or "linux").strip().lower() or "linux",
                )
            except ValueError as exc:
                raise ChainValidationError(f"stages[{idx}] ({node_id}): {exc}") from exc

        vcfg = dict(raw_stage.get("verifier_config") or {})
        if mode == "produce_only":
            vcfg["enabled"] = False
        else:
            vcfg.setdefault("enabled", True)
        if vcfg.get("verifier_script_ref"):
            vcfg["verifier_script_ref"] = validate_verifier_script_ref_syntax(
                vcfg["verifier_script_ref"],
                label=f"stages[{idx}].verifier_config.verifier_script_ref",
            )
        if vcfg.get("qc_script_ref"):
            vcfg["qc_script_ref"] = validate_verifier_script_ref_syntax(
                vcfg["qc_script_ref"],
                label=f"stages[{idx}].verifier_config.qc_script_ref",
            )

        stage_name = str(raw_stage.get("name") or "").strip() or node_id
        normalized_stages.append({
            "stage_index": idx,
            "node_id": node_id,
            "name": stage_name,
            "execution_mode": mode,
            "harness_type": str(raw_stage.get("harness_type") or "dsh").strip() or "dsh",
            "image_id": raw_stage.get("image_id"),
            "image_name": str(raw_stage.get("image_name") or "").strip(),
            "sandbox_config_id": raw_stage.get("sandbox_config_id"),
            "sandbox_type": str(raw_stage.get("sandbox_type") or "linux").strip().lower() or "linux",
            "code_repo_id": raw_stage.get("code_repo_id"),
            "batch_code_source": batch_src,
            "verifier_code_source": verifier_src,
            "model_slots": model_slots,
            "queue_id": str(raw_stage.get("queue_id") or "").strip(),
            "max_concurrency": max_conc,
            "verifier_config": vcfg,
            "stage_params": dict(raw_stage.get("stage_params") or {}),
        })

    return normalized_stages


def validate_and_normalize_chain_profile(
    *,
    name: str,
    description: str = "",
    specialty: str = "general",
    topology: str = "linear",
    obs_root: str = "",
    runner_mode: str = "auto",
    stages: Sequence[Mapping[str, Any]] = (),
    default_batch_code_source: Mapping[str, Any] | None = None,
    default_verifier_code_source: Mapping[str, Any] | None = None,
    run_config: Mapping[str, Any] | None = None,
    archive_config: Mapping[str, Any] | None = None,
    is_default: bool = False,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """Validate and normalize a reusable HIVE native chain profile (TEAM-255)."""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ChainValidationError("链式模板名称不能为空")
    if len(clean_name) > 120:
        raise ChainValidationError("链式模板名称长度不能超过 120 字符")

    clean_id = ""
    if profile_id is not None and str(profile_id).strip():
        try:
            clean_id = sanitize_path_segment(str(profile_id).strip(), label="profile.id", allow_sanitize=False)
        except ObsPathError as exc:
            raise ChainValidationError(str(exc)) from exc

    topo = str(topology or "linear").strip().lower()
    if topo != "linear":
        raise ChainValidationError(
            f"首版仅支持单题线性多阶段串联（topology='linear'），收到 {topology!r}；分叉汇聚（Fan-in）已预留二期"
        )

    rmode = str(runner_mode or "auto").strip().lower()
    if rmode not in VALID_RUNNER_MODES:
        raise ChainValidationError(f"不支持的 runner_mode={runner_mode!r}，允许值: {list(VALID_RUNNER_MODES)}")

    norm_specialty = normalize_specialty(specialty) or "general"

    clean_obs_root = ""
    raw_obs = str(obs_root or "").strip()
    if raw_obs:
        try:
            clean_obs_root = validate_obs_uri(raw_obs, field="obs_root", allow_bucket_root=False)
        except (ObsPathError, ContractValidationError) as exc:
            raise ChainValidationError(str(exc)) from exc

    def_batch_src = normalize_chain_code_source(
        default_batch_code_source, label="default_batch_code_source"
    )
    def_verifier_src = normalize_chain_code_source(
        default_verifier_code_source, label="default_verifier_code_source"
    )
    if def_batch_src and def_verifier_src:
        try:
            validate_isolated_mount_dirs(
                def_batch_src.get("mount_dir") or "",
                def_verifier_src.get("mount_dir") or "",
            )
        except ValueError as exc:
            raise ChainValidationError(str(exc)) from exc

    clean_run_config = dict(run_config or {})
    assert_no_plaintext_secrets(clean_run_config, "run_config")
    normalized_stages = validate_and_normalize_stages(stages)

    from .chain_archive import validate_and_normalize_archive_config
    normalized_archive_config = validate_and_normalize_archive_config(
        archive_config,
        batch_obs_root=clean_obs_root or None,
    )

    return {
        "id": clean_id,
        "name": clean_name,
        "description": str(description or "").strip(),
        "specialty": norm_specialty,
        "topology": topo,
        "obs_root": clean_obs_root,
        "runner_mode": rmode,
        "stages": normalized_stages,
        "default_batch_code_source": def_batch_src,
        "default_verifier_code_source": def_verifier_src,
        "run_config": clean_run_config,
        "archive_config": normalized_archive_config,
        "is_default": bool(is_default),
    }


def validate_and_normalize_chain_spec(
    *,
    name: str,
    topology: str,
    specialty: str,
    obs_root: str,
    runner_mode: str,
    stages: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    batch_id: str,
    archive_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate linear topology, stages, heterogenous configs, cases, OBS URIs, and secrets."""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ChainValidationError("链式批次名称不能为空")

    topo = str(topology or "linear").strip().lower()
    if topo != "linear":
        raise ChainValidationError(
            f"首版仅支持单题线性多阶段串联（topology='linear'），收到 {topology!r}；分叉汇聚（Fan-in）已预留二期"
        )

    rmode = str(runner_mode or "auto").strip().lower()
    if rmode not in VALID_RUNNER_MODES:
        raise ChainValidationError(f"不支持的 runner_mode={runner_mode!r}，允许值: {list(VALID_RUNNER_MODES)}")

    norm_specialty = normalize_specialty(specialty) or "general"

    raw_obs = str(obs_root or "").strip() or default_obs_root_for_batch(batch_id)
    try:
        clean_obs_root = validate_obs_uri(raw_obs, field="obs_root", allow_bucket_root=False)
    except (ObsPathError, ContractValidationError) as exc:
        raise ChainValidationError(str(exc)) from exc

    normalized_stages = validate_and_normalize_stages(stages)
    assert_no_plaintext_secrets(list(cases), "cases")

    max_cases = get_max_chain_cases()
    if not cases:
        raise ChainValidationError("至少需要提供 1 条待执行单题（OBS 四路径 / cases / case_ids / case_count）")
    if len(cases) > max_cases:
        raise ChainValidationError(f"单批次最多支持 {max_cases} 条任务（当前 {len(cases)} 条，可通过 CHAIN_MAX_CASES 调整上限）")

    normalized_cases: list[dict[str, Any]] = []
    seen_cases: set[str] = set()
    obs_tasks_prefix = f"{clean_obs_root}/tasks/"
    for idx, raw_case in enumerate(cases):
        raw_cid = str(raw_case.get("case_id") or "").strip()
        try:
            cid = sanitize_path_segment(raw_cid, label=f"cases[{idx}].case_id", allow_sanitize=False)
        except ObsPathError as exc:
            raise ChainValidationError(str(exc)) from exc
        if cid in seen_cases:
            raise ChainValidationError(f"单题 case_id 重复: {cid!r}")
        seen_cases.add(cid)

        case_root = f"{obs_tasks_prefix}{cid}/"
        case_idx_uri = f"{case_root}case_index.json"
        input_spec: dict[str, Any] = {
            "prompt": str(raw_case.get("prompt") or ""),
            "task_config_path": str(raw_case.get("task_config_path") or ""),
            "artifact_uri": str(raw_case.get("artifact_uri") or ""),
            "metadata": dict(raw_case.get("metadata") or {}),
            "simulate_by_stage": dict(raw_case.get("simulate_by_stage") or {}),
        }
        if isinstance(raw_case.get("obs_inputs"), Mapping) and raw_case.get("obs_inputs"):
            input_spec["obs_inputs"] = dict(raw_case["obs_inputs"])
        normalized_cases.append({
            "case_id": cid,
            "case_index": idx,
            "input_spec": input_spec,
            "case_obs_root": case_root,
            "case_index_obs_uri": case_idx_uri,
        })

    from .chain_archive import validate_and_normalize_archive_config
    normalized_archive_config = validate_and_normalize_archive_config(
        archive_config,
        batch_obs_root=clean_obs_root,
    )

    return {
        "name": clean_name,
        "topology": topo,
        "specialty": norm_specialty,
        "obs_root": clean_obs_root,
        "runner_mode": rmode,
        "stages": normalized_stages,
        "cases": normalized_cases,
        "archive_config": normalized_archive_config,
    }
