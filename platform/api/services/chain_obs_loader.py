"""OBS four-path normalization & real ``task_configs/`` scanner for HIVE native chains (TEAM-279).

Responsibilities:
- Validate and normalize the four OBS directory paths used by HIVE/Lego/DSH runs:
  ``task_configs_obs``, ``skills_obs``, ``agents_obs``, ``environments_obs``.
- Resolve and merge four-path metadata from ``task_registrations`` (``/task-register``)
  without silently fabricating synthetic ``case-001..N`` entries.
- Invoke ``obsutil ls <task_configs_obs>/ -limit=0`` (via an injectable async runner so
  unit tests run 100% offline with fake/mock ``obsutil`` output) to enumerate real task
  config files (``.json`` / ``.jsonl`` / ``.yaml`` / ``.yml``), filtering directory
  placeholders, hidden/temp files, and non-config artifacts.
- Support optional deterministic sampling (``sample_limit``) and large-scale batches
  (``13,620+`` cases) with zero hardcoded OBS credentials.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import os
import re
import shutil
from typing import Any, Awaitable, Callable, Mapping, Optional, Sequence

from ..core.config import settings
from .chain_contracts import (
    ChainValidationError,
    ContractValidationError,
    ObsPathError,
    assert_no_plaintext_secrets,
    build_obs_browser_url,
    sanitize_secret_text,
    validate_obs_uri,
)
from .obs_path import join_bucket

OBS_FOUR_PATH_FIELDS = (
    "task_configs_obs",
    "skills_obs",
    "agents_obs",
    "environments_obs",
)

# Mapping from canonical chain OBS path keys to task_registrations DB columns
REGISTRATION_OBS_COLUMN_MAP = {
    "task_configs_obs": "task_path_obs",
    "skills_obs": "skill_dir_obs",
    "agents_obs": "agent_dir_obs",
    "environments_obs": "user_folder_obs",
}

TASK_CONFIG_EXTENSIONS = (".json", ".jsonl", ".yaml", ".yml")
DEFAULT_OBS_SCAN_TIMEOUT = 180

_SAFE_CASE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
_INVALID_CASE_CHAR_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_SIZE_TOKEN_RE = re.compile(r"(?:^|\s)(\d+(?:\.\d+)?\s*(?:B|KB|MB|GB|TB))(?!\w)", re.IGNORECASE)
_TIMESTAMP_SPLIT_RE = re.compile(r"\s+\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")

# Async runner signature: (obs_prefix_with_slash, timeout_seconds) -> (returncode, stdout, stderr)
ObsLsRunner = Callable[[str, int], Awaitable[tuple[int, str, str]]]

_OBS_LS_RUNNER: Optional[ObsLsRunner] = None
_OBS_LS_DIRS_RUNNER: Optional[ObsLsRunner] = None

SIBLING_OBS_DIR_TO_FIELD: dict[str, str] = {
    "environments": "environments_obs",
    "skills": "skills_obs",
    "agents": "agents_obs",
}
_TASK_CONFIG_DIR_NAMES = frozenset({"task_configs", "task_config", "configs"})


class ObsPathValidationError(ChainValidationError):
    """Raised when an OBS path fails format, security, or traversal validation."""


class ObsScanError(RuntimeError):
    """Raised when ``obsutil`` is unavailable, fails, times out, or returns zero task configs."""

    def __init__(self, message: str, *, status_code: int = 400, error_code: str = "OBS_SCAN_ERROR") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


@dataclass(frozen=True)
class ScannedObsCase:
    case_id: str
    relative_path: str
    task_config_obs: str
    size: str = ""

    def to_preview_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "relative_path": self.relative_path,
            "task_config_obs": self.task_config_obs,
            "size": self.size,
        }


@dataclass
class ObsScanResult:
    task_configs_obs: str
    cases: list[ScannedObsCase] = field(default_factory=list)
    ignored_count: int = 0
    scanned_at: str = ""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def set_obs_ls_runner(runner: Optional[ObsLsRunner]) -> None:
    """Override the async ``obsutil ls`` runner (pass None to restore default)."""
    global _OBS_LS_RUNNER
    _OBS_LS_RUNNER = runner


def get_obs_ls_runner() -> ObsLsRunner:
    return _OBS_LS_RUNNER if _OBS_LS_RUNNER is not None else default_obs_ls_runner


def set_obs_ls_dirs_runner(runner: Optional[ObsLsRunner]) -> None:
    """Override the async ``obsutil ls -d`` sibling-directory runner (pass None to restore default)."""
    global _OBS_LS_DIRS_RUNNER
    _OBS_LS_DIRS_RUNNER = runner


def get_obs_ls_dirs_runner() -> ObsLsRunner:
    return _OBS_LS_DIRS_RUNNER if _OBS_LS_DIRS_RUNNER is not None else default_obs_ls_dirs_runner


def resolve_obsutil_binary(override: Optional[str] = None) -> str:
    """Locate the runtime ``obsutil`` executable without hardcoding credentials."""
    candidates = [
        override,
        os.environ.get("CHAIN_OBSUTIL_PATH"),
        os.environ.get("OBSUTIL_PATH"),
        getattr(settings, "OBSUTIL_PATH", ""),
        shutil.which("obsutil"),
    ]
    for cand in candidates:
        text = str(cand or "").strip()
        if not text:
            continue
        if os.path.isfile(text) and os.access(text, os.X_OK):
            return text
    return ""


def _obs_scan_timeout_seconds(timeout: Optional[int] = None) -> int:
    if timeout is not None and timeout > 0:
        return int(timeout)
    raw = os.environ.get("CHAIN_OBS_SCAN_TIMEOUT", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_OBS_SCAN_TIMEOUT


async def default_obs_ls_runner(obs_prefix: str, timeout: int = DEFAULT_OBS_SCAN_TIMEOUT) -> tuple[int, str, str]:
    """Run ``obsutil ls <obs_prefix> -limit=0`` using the host runtime's configured obsutil."""
    binary = resolve_obsutil_binary()
    if not binary:
        raise ObsScanError(
            "OBS 扫描不可用：未找到可执行的 obsutil，请检查运行环境 OBSUTIL_PATH 或 PATH 配置",
            status_code=503,
            error_code="OBSUTIL_NOT_FOUND",
        )
    proc = await asyncio.create_subprocess_exec(
        binary,
        "ls",
        obs_prefix,
        "-limit=0",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        try:
            proc.kill()
            await proc.communicate()
        except Exception:
            pass
        raise ObsScanError(
            f"OBS 路径扫描超时（>{timeout}s）：{obs_prefix}",
            status_code=504,
            error_code="OBS_SCAN_TIMEOUT",
        ) from exc
    return (
        int(proc.returncode or 0),
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


async def default_obs_ls_dirs_runner(obs_prefix: str, timeout: int = 15) -> tuple[int, str, str]:
    """Run ``obsutil ls -d <obs_prefix> -limit=50`` to inspect immediate sibling subdirectories."""
    binary = resolve_obsutil_binary()
    if not binary:
        return 127, "", "obsutil not found"
    proc = await asyncio.create_subprocess_exec(
        binary,
        "ls",
        "-d",
        obs_prefix,
        "-limit=50",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.communicate()
        except Exception:
            pass
        return 124, "", f"obsutil ls -d timeout ({timeout}s)"
    return (
        int(proc.returncode or 0),
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


def derive_obs_parent_dir(obs_dir: str) -> str:
    """Return parent OBS directory for ``obs://bucket/.../leaf`` (empty if already at bucket/top level)."""
    text = str(obs_dir or "").strip().rstrip("/")
    if not text.startswith("obs://"):
        return ""
    rest = text[len("obs://"):]
    parts = [p for p in rest.split("/") if p]
    # Require bucket + at least 2 path segments so parent stays under bucket (never bare obs://bucket)
    if len(parts) < 3:
        return ""
    return "obs://" + "/".join(parts[:-1])


def parse_obsutil_ls_immediate_subdirs(output: str, parent_obs: str) -> set[str]:
    """Parse immediate child directory names from ``obsutil ls -d <parent_obs>/`` output."""
    parent_norm = str(parent_obs or "").strip().rstrip("/")
    if not parent_norm.startswith("obs://"):
        return set()
    prefix = parent_norm + "/"
    found: set[str] = set()
    for raw_line in str(output or "").splitlines():
        stripped = raw_line.strip()
        if not stripped.startswith(prefix):
            continue
        uri = _extract_obs_uri_from_line(stripped)
        if not uri.startswith(prefix) or not uri.endswith("/"):
            continue
        rel = uri[len(prefix):].rstrip("/")
        if rel and "/" not in rel and rel not in (".", ".."):
            found.add(rel)
    return found


async def discover_sibling_obs_dirs(
    obs_paths: Mapping[str, str],
    *,
    timeout: int = 15,
    runner: Optional[ObsLsRunner] = None,
) -> tuple[dict[str, str], list[str]]:
    """Best-effort auto-discovery of sibling ``environments/`` (and ``skills/`` / ``agents/``) next to ``task_configs_obs``.

    Never overwrites explicitly configured or registration-populated paths, and never fails a
    request if the parent directory listing is unavailable or slow.
    """
    updated = {k: str(obs_paths.get(k) or "") for k in OBS_FOUR_PATH_FIELDS}
    task_configs_dir = updated["task_configs_obs"].strip().rstrip("/")
    if not task_configs_dir:
        return updated, []
    missing_fields = [f for f in ("environments_obs", "skills_obs", "agents_obs") if not updated[f]]
    if not missing_fields:
        return updated, []

    # Preserve pure-offline unit tests that mock only _OBS_LS_RUNNER without mocking _OBS_LS_DIRS_RUNNER
    if runner is None and _OBS_LS_DIRS_RUNNER is None and _OBS_LS_RUNNER is not None:
        return updated, []

    parent_obs = derive_obs_parent_dir(task_configs_dir)
    if not parent_obs:
        return updated, []

    ls_dirs_runner = runner if runner is not None else get_obs_ls_dirs_runner()
    try:
        rc, stdout, _stderr = await ls_dirs_runner(parent_obs + "/", timeout)
    except Exception:
        return updated, []
    if rc != 0:
        return updated, []

    subdirs = parse_obsutil_ls_immediate_subdirs(stdout, parent_obs)
    if not subdirs:
        return updated, []

    auto_discovered: list[str] = []
    for folder_name, field_name in SIBLING_OBS_DIR_TO_FIELD.items():
        if not updated[field_name] and folder_name in subdirs:
            updated[field_name] = f"{parent_obs}/{folder_name}"
            auto_discovered.append(field_name)
    return updated, auto_discovered


def infer_sibling_obs_dir_for_user_dir(
    obs_inputs: Mapping[str, Any],
    *,
    task_cfg_obs: str = "",
    user_rel_path: str = "",
) -> str:
    """Derive sibling OBS ``environments`` URI when ``environments_obs`` was omitted at batch creation.

    Given ``task_configs_obs=obs://bucket/.../dataset/task_configs`` (or
    ``task_cfg_obs=obs://bucket/.../dataset/task_configs/case.json``) and a task config whose
    ``input_dir.user_dir.path`` is e.g. ``environments/rev-.../teacher/1000_0_q1``, returns
    ``obs://bucket/.../dataset/environments``.
    """
    rel = str(user_rel_path or "").strip().strip("/")
    if not rel or ".." in rel.split("/"):
        return ""
    task_configs_dir = str(obs_inputs.get("task_configs_obs") or "").strip().rstrip("/")
    if not task_configs_dir.startswith("obs://"):
        cfg_uri = str(task_cfg_obs or obs_inputs.get("task_config_obs") or "").strip()
        if not cfg_uri.startswith("obs://"):
            return ""
        rel_cfg = str(obs_inputs.get("task_config_rel") or "").strip().lstrip("/")
        if rel_cfg and cfg_uri.endswith("/" + rel_cfg):
            task_configs_dir = cfg_uri[: -(len(rel_cfg) + 1)].rstrip("/")
        else:
            task_configs_dir = cfg_uri.rsplit("/", 1)[0].rstrip("/")

    parent_obs = derive_obs_parent_dir(task_configs_dir)
    if not parent_obs:
        return ""

    first_seg = rel.split("/", 1)[0]
    leaf_dir = task_configs_dir.rsplit("/", 1)[-1].lower()
    if first_seg == "environments":
        return f"{parent_obs}/environments"
    if leaf_dir in _TASK_CONFIG_DIR_NAMES:
        return f"{parent_obs}/environments"
    return ""


def normalize_obs_dir_uri(
    raw: Any,
    *,
    field: str = "obs_path",
    required: bool = False,
    allow_relative_bucket_join: bool = False,
) -> str:
    """Validate and normalize an ``obs://bucket/path`` directory URI (no trailing slash)."""
    text = str(raw or "").strip()
    if not text:
        if required:
            raise ObsPathValidationError(f"{field} 不能为空，请填写有效的 obs:// 路径")
        return ""

    try:
        assert_no_plaintext_secrets(text, field)
    except ChainValidationError as exc:
        raise ObsPathValidationError(str(exc)) from exc
    if any(ch.isspace() for ch in text):
        raise ObsPathValidationError(f"{field} 不能包含空白字符: {text!r}")

    if allow_relative_bucket_join and "://" not in text and not text.startswith("/"):
        if ".." in text.split("/") or "\\" in text:
            raise ObsPathValidationError(f"{field} 包含非法路径段: {text!r}")
        bucket = (getattr(settings, "OBS_BUCKET", "") or "").strip()
        if bucket:
            text = join_bucket(bucket, text).rstrip("/")

    try:
        return validate_obs_uri(text, field=field, allow_bucket_root=False)
    except (ObsPathError, ContractValidationError) as exc:
        raise ObsPathValidationError(f"{field} 无效: {exc}") from exc


def extract_registration_obs_paths(reg_row: Mapping[str, Any] | None) -> dict[str, str]:
    """Extract normalized four OBS paths from a ``task_registrations`` DB row."""
    if not reg_row:
        return {k: "" for k in OBS_FOUR_PATH_FIELDS}
    out: dict[str, str] = {}
    for canonical_key, db_col in REGISTRATION_OBS_COLUMN_MAP.items():
        raw_val = reg_row.get(db_col) if db_col in reg_row else reg_row.get(canonical_key)
        text = str(raw_val or "").strip()
        if not text:
            out[canonical_key] = ""
        else:
            out[canonical_key] = normalize_obs_dir_uri(
                text,
                field=canonical_key,
                required=False,
                allow_relative_bucket_join=True,
            )
    return out


def normalize_obs_four_paths(
    *,
    task_configs_obs: Any = "",
    skills_obs: Any = "",
    agents_obs: Any = "",
    environments_obs: Any = "",
    dataset_obs_path: Any = "",
    registration_row: Mapping[str, Any] | None = None,
    require_task_configs: bool = False,
) -> dict[str, str]:
    """Merge explicit form OBS paths with optional ``task_registrations`` backfill & validate."""
    reg_paths = extract_registration_obs_paths(registration_row)

    raw_task_configs = str(task_configs_obs or "").strip() or str(dataset_obs_path or "").strip()
    raw_skills = str(skills_obs or "").strip()
    raw_agents = str(agents_obs or "").strip()
    raw_envs = str(environments_obs or "").strip()

    resolved = {
        "task_configs_obs": (
            normalize_obs_dir_uri(raw_task_configs, field="task_configs_obs", required=False)
            if raw_task_configs
            else reg_paths["task_configs_obs"]
        ),
        "skills_obs": (
            normalize_obs_dir_uri(raw_skills, field="skills_obs", required=False)
            if raw_skills
            else reg_paths["skills_obs"]
        ),
        "agents_obs": (
            normalize_obs_dir_uri(raw_agents, field="agents_obs", required=False)
            if raw_agents
            else reg_paths["agents_obs"]
        ),
        "environments_obs": (
            normalize_obs_dir_uri(raw_envs, field="environments_obs", required=False)
            if raw_envs
            else reg_paths["environments_obs"]
        ),
    }

    if require_task_configs and not resolved["task_configs_obs"]:
        raise ObsPathValidationError(
            "请提供有效的 task_configs_obs 路径（obs://<bucket>/.../task_configs/），"
            "或关联已配置 task_path_obs 的数据集登记"
        )
    return resolved


def has_any_obs_four_paths(paths: Mapping[str, Any] | None) -> bool:
    if not isinstance(paths, Mapping):
        return False
    return any(bool(str(paths.get(k) or "").strip()) for k in OBS_FOUR_PATH_FIELDS)


def build_obs_four_browser_urls(paths: Mapping[str, str]) -> dict[str, Optional[str]]:
    return {
        key: build_obs_browser_url(paths.get(key), directory=True) if paths.get(key) else None
        for key in OBS_FOUR_PATH_FIELDS
    }


def _derive_case_id(relative_path: str, seen_ids: set[str]) -> str:
    """Derive a deterministic, path-safe, unique ``case_id`` from a relative config filename."""
    lower = relative_path.lower()
    stem = relative_path
    for ext in TASK_CONFIG_EXTENSIONS:
        if lower.endswith(ext):
            stem = relative_path[: -len(ext)]
            break

    normalized = stem.replace("/", "__")
    normalized = _INVALID_CASE_CHAR_RE.sub("_", normalized).strip("_.-")
    if not normalized or not normalized[0].isalnum():
        normalized = f"c_{normalized}" if normalized else "case"

    digest = hashlib.sha1(relative_path.encode("utf-8")).hexdigest()[:8]
    if len(normalized) > 120:
        normalized = f"{normalized[:111]}_{digest}"

    candidate = normalized
    if candidate in seen_ids or not _SAFE_CASE_ID_RE.fullmatch(candidate):
        base = normalized[:111] if len(normalized) > 111 else normalized
        candidate = f"{base}_{digest}"
        suffix_idx = 2
        while candidate in seen_ids:
            candidate = f"{base[:105]}_{digest}_{suffix_idx}"
            suffix_idx += 1
    seen_ids.add(candidate)
    return candidate


def _extract_obs_uri_from_line(stripped_line: str) -> str:
    """Extract the leading ``obs://...`` object URI from either single-line or two-line obsutil output."""
    parts = _TIMESTAMP_SPLIT_RE.split(stripped_line, maxsplit=1)
    head = parts[0].strip()
    if not head:
        return ""
    tokens = head.split()
    return tokens[0] if tokens else ""


def _is_valid_task_config_relpath(rel_path: str, extensions: Sequence[str] = TASK_CONFIG_EXTENSIONS) -> bool:
    if not rel_path or rel_path.endswith("/"):
        return False
    segments = rel_path.split("/")
    if any(not seg or seg.startswith(".") or seg in (".", "..") for seg in segments):
        return False
    fname = segments[-1]
    lower = fname.lower()
    if lower.endswith((".tmp", ".temp", ".obsutil", ".part")):
        return False
    return any(lower.endswith(ext) for ext in extensions)


def parse_obsutil_ls_task_configs(
    output: str,
    task_configs_obs: str,
    *,
    extensions: Sequence[str] = TASK_CONFIG_EXTENSIONS,
) -> tuple[list[ScannedObsCase], int]:
    """Parse ``obsutil ls`` output into sorted, deduplicated :class:`ScannedObsCase` entries.

    Supports both two-line (newer obsutil) and single-line (older / ``-s``) output formats.
    Filters out directory placeholders (trailing ``/``), hidden/temp files, and non-config files.
    """
    norm_dir = normalize_obs_dir_uri(task_configs_obs, field="task_configs_obs", required=True)
    scan_prefix = norm_dir + "/"

    lines = output.splitlines()
    raw_entries: dict[str, tuple[str, str]] = {}  # full_uri -> (rel_path, size)
    ignored = 0

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if not stripped.startswith("obs://"):
            continue

        full_uri = _extract_obs_uri_from_line(stripped)
        if not full_uri:
            continue

        # Ignore folder placeholders and the directory entry itself
        if full_uri == scan_prefix or full_uri == norm_dir or full_uri.endswith("/"):
            ignored += 1
            continue

        if not full_uri.startswith(scan_prefix):
            ignored += 1
            continue

        rel_path = full_uri[len(scan_prefix):]
        if not _is_valid_task_config_relpath(rel_path, extensions=extensions):
            ignored += 1
            continue

        if full_uri in raw_entries:
            continue

        # Parse human-readable size on same line or following metadata line
        size = ""
        m = _SIZE_TOKEN_RE.search(stripped[len(full_uri):])
        if not m and idx + 1 < len(lines):
            nxt = lines[idx + 1]
            if not nxt.strip().startswith("obs://"):
                m = _SIZE_TOKEN_RE.search(nxt)
        if m:
            size = m.group(1).replace(" ", "")

        raw_entries[full_uri] = (rel_path, size)

    # Sort deterministically by relative path before deriving case_ids
    ordered = sorted(raw_entries.items(), key=lambda kv: kv[1][0])
    seen_ids: set[str] = set()
    cases: list[ScannedObsCase] = []
    for full_uri, (rel_path, size) in ordered:
        cid = _derive_case_id(rel_path, seen_ids)
        cases.append(
            ScannedObsCase(
                case_id=cid,
                relative_path=rel_path,
                task_config_obs=full_uri,
                size=size,
            )
        )
    return cases, ignored


async def scan_obs_task_configs(
    task_configs_obs: str,
    *,
    timeout: Optional[int] = None,
    runner: Optional[ObsLsRunner] = None,
    extensions: Sequence[str] = TASK_CONFIG_EXTENSIONS,
) -> ObsScanResult:
    """Scan a real OBS ``task_configs/`` prefix via ``obsutil ls`` (fail-closed, never fabricates)."""
    norm_dir = normalize_obs_dir_uri(task_configs_obs, field="task_configs_obs", required=True)
    scan_prefix = norm_dir + "/"
    eff_timeout = _obs_scan_timeout_seconds(timeout)
    ls_runner = runner if runner is not None else get_obs_ls_runner()

    returncode, stdout, stderr = await ls_runner(scan_prefix, eff_timeout)
    if returncode != 0:
        detail = sanitize_secret_text((stderr or stdout or "").strip())[:400]
        raise ObsScanError(
            f"OBS 路径扫描失败（{scan_prefix}，exit={returncode}）: {detail or 'obsutil 返回非零退出码'}",
            status_code=502,
            error_code="OBS_LS_FAILED",
        )

    cases, ignored = parse_obsutil_ls_task_configs(stdout, norm_dir, extensions=extensions)
    if not cases:
        raise ObsScanError(
            f"OBS 路径 {scan_prefix} 下未扫描到任何有效任务配置文件"
            f"（支持 {'/'.join(extensions)}，已过滤 {ignored} 条目录占位或非配置文件）",
            status_code=400,
            error_code="OBS_EMPTY_TASK_CONFIGS",
        )

    return ObsScanResult(
        task_configs_obs=norm_dir,
        cases=cases,
        ignored_count=ignored,
        scanned_at=_utc_now_iso(),
    )


def build_chain_cases_from_obs_scan(
    scan_result: ObsScanResult,
    *,
    obs_paths: Mapping[str, str],
    registration_id: Optional[int] = None,
    sample_limit: Optional[int] = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Convert real scanned OBS configs into normalized chain case dicts + batch ``obs_inputs`` metadata."""
    total_scanned = len(scan_result.cases)
    selected = scan_result.cases
    eff_sample_limit: Optional[int] = None
    if sample_limit is not None:
        limit_int = int(sample_limit)
        if limit_int < 1:
            raise ObsPathValidationError("sample_limit 必须为 >= 1 的正整数")
        eff_sample_limit = limit_int
        selected = selected[:limit_int]

    shared_paths = {
        "task_configs_obs": str(obs_paths.get("task_configs_obs") or scan_result.task_configs_obs),
        "skills_obs": str(obs_paths.get("skills_obs") or ""),
        "agents_obs": str(obs_paths.get("agents_obs") or ""),
        "environments_obs": str(obs_paths.get("environments_obs") or ""),
    }

    batch_obs_inputs: dict[str, Any] = {
        **shared_paths,
        "source": "obs_scan",
        "source_total_cases": total_scanned,
        "selected_cases": len(selected),
        "ignored_entries": scan_result.ignored_count,
        "sample_limit": eff_sample_limit,
        "scanned_at": scan_result.scanned_at or _utc_now_iso(),
    }
    if registration_id is not None:
        batch_obs_inputs["registration_id"] = int(registration_id)

    raw_cases: list[dict[str, Any]] = []
    for entry in selected:
        case_obs_meta: dict[str, Any] = {
            **shared_paths,
            "task_config_obs": entry.task_config_obs,
            "task_config_rel": entry.relative_path,
        }
        metadata: dict[str, Any] = {
            "source": "obs_scan",
            **case_obs_meta,
        }
        if entry.size:
            metadata["task_config_size"] = entry.size
        if registration_id is not None:
            metadata["source_registration_id"] = int(registration_id)
        raw_cases.append(
            {
                "case_id": entry.case_id,
                "prompt": "",
                "task_config_path": entry.task_config_obs,
                "artifact_uri": entry.task_config_obs,
                "obs_inputs": case_obs_meta,
                "metadata": metadata,
            }
        )

    return raw_cases, batch_obs_inputs
