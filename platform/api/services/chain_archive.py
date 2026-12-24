# -*- coding: utf-8 -*-
"""Final all-passed trajectory streaming/manual ``uuid_map`` + training ``.jsonl`` archiver for HIVE native chains (TEAM-280 / TEAM-295).

Aligns with TEAM-251 (``streaming_archive.py`` + ``archive_bucket.py``), TEAM-238
(``archive_config`` validation & whitelist boundaries), TEAM-296 (``verified_trajectory.jsonl``
& ``outputs.rollout`` receipt contract), and legacy ``:8090`` ``X.jsonl <-> X.uuid_map.jsonl`` export:

1. **Archive Config & Fail-Closed Whitelist Boundary**:
   - Validates ``archive_config`` (``enabled``, ``mode``: ``auto_streaming`` | ``manual``,
     ``target_obs_path``, ``micro_batch_size``, ``allow_override_at_archive``,
     ``only_final_passed``, ``uuid_map_filename``, ``archive_format``, ``upload_to_obs``).
   - 100% backward-compatible with legacy batches lacking ``archive_config``.
   - Fail-Closed path validation rejecting traversal (``..``, ``.``), absolute paths,
     backslashes, percent encoding, empty segments ``//``, credentials/query/fragment,
     bare bucket root, and prefixes outside the configured whitelist.
2. **Final All-Passed Filtering, Nested ``outputs.rollout`` URI Resolution & Paired ``.jsonl`` Export**:
   - Archives ONLY cases whose full linear chain reached ``completed`` + ``pass`` on EVERY
     stage (strictly excluding ``reject`` / ``error`` / ``running`` / ``pending`` / ``skipped``).
   - Resolves ``trajectory_obs_uri`` and ``workspace_obs_uri`` strictly by priority across
     ``receipt.outputs.{verified_trajectory_obs_uri, trajectory_obs_uri, workspace_obs_uri}``
     and nested ``receipt.outputs.rollout.{verified_uri, uri, workspace_uri}`` (fallback
     ``<attempt_obs_uri>/rollout/workspace``), exposing ``raw_trajectory_obs_uri`` and
     ``qc_pipeline_summary`` when available.
   - Reads final passed trajectories (preferring local ``obs_mirror`` cache, falling back to
     ``obsutil`` secure download with ephemeral ``0600`` config; supporting both ``.jsonl`` and
     legacy single-object ``.json``) and atomically writes paired training ``.jsonl`` + ``uuid_map``:
     ``archive.jsonl``, ``archive.uuid_map.jsonl``, ``uuid_map.json``, ``archive_index.json``,
     ``runs/<batch_id>/<batch_id>.jsonl``, ``runs/<batch_id>/<batch_id>.uuid_map.jsonl``,
     ``runs/<batch_id>/batch_manifest.json``.
3. **Micro-Batch Auto-Streaming, Terminal Flush, Idempotent Dedup & Rerun Support**:
   - In ``auto_streaming`` mode, automatically flushes incremental micro-batches whenever
     unarchived all-passed cases reach ``micro_batch_size``, plus a final flush on batch finish.
   - Strictly deduplicates on ``(run_id, case_id, traj_uuid)`` keeping ``archive.jsonl`` and
     ``archive.uuid_map.jsonl`` in identical key/order alignment; supports incremental archive
     after targeted rerun fixes previously failed cases or replaces stale ``attempt`` rows in both
     files simultaneously.
4. **Per-Normalized-Target Bucket Locking & Safe ``obsutil`` Upload**:
   - Serializes writes per normalized target path (thread ``RLock`` + cross-process ``flock``)
     via TEAM-251 :class:`ArchiveTargetLockRegistry` so different target dirs run in parallel
     while same target dir never corrupts ``archive.jsonl``, ``uuid_map``, or ``archive_index.json``.
   - Supports local mirror persistence and optional real ``obsutil`` upload using runtime
     environment/config only (zero hardcoded credentials; zero argv secrets; all errors scrubbed).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Optional, Sequence
from urllib.parse import urlsplit
import uuid

from ..core.config import settings
from ..core.database import get_connection
from .chain_contracts import (
    ChainValidationError,
    assert_no_plaintext_secrets,
    build_obs_browser_url,
    format_attempt_dir,
    sanitize_path_segment,
    sanitize_secret_text,
    validate_obs_uri,
)
from .chain_executor import chain_local_mirror_root, read_local_case_index
from .chain_obs_uploader import (
    ephemeral_obsutil_config_file,
    redact_obs_text,
    resolve_obs_runtime_credentials,
    resolve_obsutil_binary,
)

logger = logging.getLogger(__name__)

# Reuse TEAM-251 archive_bucket & TEAM-244 INDEX_SCHEMA_VERSION when available in monorepo.
_THIS_FILE = Path(__file__).resolve()
_REPO_ROOT = _THIS_FILE.parents[6] if len(_THIS_FILE.parents) > 6 else _THIS_FILE.parents[3]
_TRAJ_QA_ROOT = _REPO_ROOT / "modules" / "03-trajectory-qa"
_QC_ORCH_ROOT = _TRAJ_QA_ROOT / "qc_orchestrator"
for _cand in (_TRAJ_QA_ROOT, _QC_ORCH_ROOT):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

try:
    from archive_bucket import (  # type: ignore[import-not-found]
        ArchivePathError,
        ArchiveTargetLockRegistry,
        archive_target_lock,
        is_archive_obs_disabled as _bucket_is_obs_disabled,
        validate_archive_obs_target as _bucket_validate_obs_target,
        validate_archive_subdir_strict as _bucket_validate_subdir_strict,
    )
except Exception:  # pragma: no cover - defensive standalone fallback
    from contextlib import contextmanager
    import fcntl

    class ArchivePathError(ValueError):  # type: ignore[no-redef]
        pass

    _BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,62}$")
    _SUBDIR_SEG_RE = re.compile(r"^[0-9A-Za-z_][0-9A-Za-z_.-]{0,127}$")
    _TRUTHY_FALLBACK = frozenset({"1", "true", "yes", "on"})

    def _bucket_is_obs_disabled(*, staging: bool = False, flag_override: bool | None = None) -> bool:
        if flag_override is not None:
            return bool(flag_override)
        if staging:
            return True
        if os.environ.get("QC_STAGING", "").strip().lower() in _TRUTHY_FALLBACK:
            return True
        if os.environ.get("QC_ARCHIVE_OBS_DISABLE", "").strip().lower() in _TRUTHY_FALLBACK:
            return True
        return False

    def _bucket_validate_subdir_strict(value: Any, *, allow_empty: bool = False) -> str:
        if value is None:
            if allow_empty:
                return ""
            raise ArchivePathError("归档子目录不能为空")
        if not isinstance(value, str):
            raise ArchivePathError("归档子目录必须为字符串")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ArchivePathError(f"非法的归档目录（含控制字符）: {value!r}")
        raw = value.strip()
        if not raw:
            if allow_empty:
                return ""
            raise ArchivePathError("归档子目录不能为空")
        if raw.startswith("/") or "\\" in raw or "%" in raw or ":" in raw or "://" in raw:
            raise ArchivePathError(f"非法的归档子目录: {value!r}")
        trimmed = raw[:-1] if raw.endswith("/") and not raw.endswith("//") else raw
        if not trimmed or trimmed.endswith("/"):
            raise ArchivePathError(f"归档子目录包含非法空段: {value!r}")
        segs = trimmed.split("/")
        for seg in segs:
            if not seg or seg in {".", ".."} or ".." in seg or not _SUBDIR_SEG_RE.fullmatch(seg):
                raise ArchivePathError(f"归档子目录包含非法段 {seg!r}: {value!r}")
        return "/".join(segs)

    def _bucket_validate_obs_target(
        uri: Any,
        *,
        scope: str | None = None,
        allowed_prefixes: Sequence[str] | None = None,
        use_env_whitelist: bool = False,
    ) -> str:
        if not isinstance(uri, str) or not uri.strip():
            raise ArchivePathError("归档目标 OBS 地址不能为空")
        raw = uri.strip()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw) or "\\" in raw or "%" in raw:
            raise ArchivePathError(f"归档目标 OBS 地址包含非法字符: {uri!r}")
        if not raw.startswith("obs://") or "//" in raw[len("obs://"):]:
            raise ArchivePathError(f"归档目标 OBS 地址格式无效: {uri!r}")
        parsed = urlsplit(raw)
        if not parsed.netloc or not _BUCKET_RE.fullmatch(parsed.netloc) or parsed.query or parsed.fragment or "@" in parsed.netloc:
            raise ArchivePathError(f"归档目标 OBS 桶或结构无效: {uri!r}")
        path_clean = parsed.path.removeprefix("/").rstrip("/")
        if not path_clean:
            raise ArchivePathError("归档目标 OBS 地址不能指向空桶根路径")
        parts = path_clean.split("/")
        if any(not s or s in {".", ".."} or ".." in s for s in parts):
            raise ArchivePathError(f"归档目标 OBS 地址禁止路径穿越或空段: {uri!r}")
        norm = f"obs://{parsed.netloc}/{'/'.join(parts)}"
        if allowed_prefixes:
            eff = [p.strip().rstrip("/") for p in allowed_prefixes if isinstance(p, str) and p.strip()]
            if eff and not any(norm == p or norm.startswith(p + "/") for p in eff):
                raise ArchivePathError(f"归档目标越权：OBS 路径 {norm!r} 不在允许白名单前缀内 {eff}")
        elif scope:
            ns = scope.strip().rstrip("/")
            if norm != ns and not norm.startswith(ns + "/"):
                raise ArchivePathError(f"归档目标越权：OBS 路径 {norm!r} 超出允许范围 {ns!r}")
        return norm

    class ArchiveTargetLockRegistry:  # type: ignore[no-redef]
        def __init__(self, *, cross_process_lock_dir: Path | None = None) -> None:
            self._guard = threading.Lock()
            self._entries: dict[str, tuple[threading.RLock, int]] = {}
            self._cross_process_lock_dir = cross_process_lock_dir

        @staticmethod
        def normalize_key(target_key: str) -> str:
            raw = str(target_key or "").strip().rstrip("/")
            if not raw:
                raise ArchivePathError("归档分桶锁键不能为空")
            return raw

        @contextmanager
        def acquire(self, target_key: str, *, cross_process_lock_dir: Path | None = None):
            key = self.normalize_key(target_key)
            with self._guard:
                lock, ref = self._entries.get(key, (threading.RLock(), 0))
                self._entries[key] = (lock, ref + 1)
            flock_fp = None
            lock.acquire()
            try:
                ldir = cross_process_lock_dir or self._cross_process_lock_dir
                if ldir is not None:
                    ldir.mkdir(parents=True, exist_ok=True)
                    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
                    flock_fp = (ldir / f"bucket-{digest}.lock").open("a", encoding="utf-8")
                    fcntl.flock(flock_fp.fileno(), fcntl.LOCK_EX)
                yield key
            finally:
                if flock_fp is not None:
                    try:
                        fcntl.flock(flock_fp.fileno(), fcntl.LOCK_UN)
                    finally:
                        flock_fp.close()
                lock.release()
                with self._guard:
                    cur_lock, cur_ref = self._entries[key]
                    if cur_ref <= 1:
                        self._entries.pop(key, None)
                    else:
                        self._entries[key] = (cur_lock, cur_ref - 1)

    def archive_target_lock(target_key: str, *, registry=None, cross_process_lock_dir=None):  # type: ignore[no-redef]
        reg = registry or CHAIN_ARCHIVE_LOCK_REGISTRY
        return reg.acquire(target_key, cross_process_lock_dir=cross_process_lock_dir)


try:
    from pipeline_contracts.artifacts import INDEX_SCHEMA_VERSION
except Exception:  # pragma: no cover
    INDEX_SCHEMA_VERSION = "1.0"


VALID_CHAIN_ARCHIVE_MODES = ("auto_streaming", "manual")
_ARCHIVE_MODE_ALIASES = {
    "auto_streaming": "auto_streaming",
    "streaming": "auto_streaming",
    "manual": "manual",
}
VALID_ARCHIVE_STATUSES = ("idle", "running", "partial", "completed", "failed")
DEFAULT_MICRO_BATCH_SIZE = 20
MAX_MICRO_BATCH_SIZE = 5000
ARCHIVE_INDEX_FILENAME = "archive_index.json"
DEFAULT_ARCHIVE_JSONL_FILENAME = "archive.jsonl"
DEFAULT_UUID_MAP_JSONL_FILENAME = "archive.uuid_map.jsonl"
DEFAULT_UUID_MAP_JSON_FILENAME = "uuid_map.json"
CHAIN_ARCHIVE_INDEX_FORMAT = "hive-chain-streaming-archive-index/v1"
CHAIN_BATCH_MANIFEST_FORMAT = "hive-chain-batch-manifest/v1"
DEFAULT_ARCHIVE_OBS_UPLOAD_TIMEOUT = 600
DEFAULT_ARCHIVE_OBS_DOWNLOAD_TIMEOUT = 300
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SAFE_STORAGE_SEG_RE = re.compile(r"[^0-9A-Za-z_.-]+")

_ARCHIVE_PHASE_LABELS: dict[str, str] = {
    "queued": "准备归档任务",
    "waiting_lock": "等待目标目录互斥锁",
    "scanning": "扫描全链通过轨迹",
    "loading_trajectories": "读取并校验单题轨迹",
    "writing_files": "落盘归档产物文件",
    "uploading_obs": "上传归档文件至 OBS",
    "committing": "写入归档台账",
    "completed": "归档完成",
    "failed": "归档失败",
    "idle": "待归档",
}

ObsUploaderCallable = Callable[[Sequence[tuple[Path, str]], str], dict[str, Any]]
ObsDownloaderCallable = Callable[[str, Path], Path]
ObsUploadProgressCallback = Callable[[int, int, str, str], None]


class ArchiveAlreadyRunningError(RuntimeError):
    """Raised when a batch already has an active archive run in progress."""

    def __init__(
        self,
        message: str,
        *,
        batch_id: str = "",
        active_run_id: str = "",
        target_obs_path: str = "",
    ) -> None:
        super().__init__(message)
        self.batch_id = batch_id
        self.active_run_id = active_run_id
        self.target_obs_path = target_obs_path


class ArchiveTrajectoryError(RuntimeError):
    """Fail-Closed error raised when a passed case's training trajectory is missing or corrupt."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "ARCHIVE_TRAJECTORY_ERROR",
        case_id: str = "",
        uri: str = "",
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.case_id = case_id
        self.uri = uri


CHAIN_ARCHIVE_LOCK_REGISTRY = ArchiveTargetLockRegistry()
_ACTIVE_ARCHIVE_GUARD = threading.Lock()
_ACTIVE_ARCHIVE_BATCHES: set[str] = set()
_ACTIVE_ARCHIVE_RUNS: dict[str, dict[str, Any]] = {}
_ACTIVE_ARCHIVE_PROGRESS: dict[str, dict[str, Any]] = {}
_AUTO_HOOK_LOCKS_GUARD = threading.Lock()
_AUTO_HOOK_LOCKS: dict[str, threading.Lock] = {}
_OBS_UPLOADER: Optional[ObsUploaderCallable] = None
_OBS_DOWNLOADER: Optional[ObsDownloaderCallable] = None


def _get_batch_auto_lock(batch_id: str) -> threading.Lock:
    with _AUTO_HOOK_LOCKS_GUARD:
        lock = _AUTO_HOOK_LOCKS.get(batch_id)
        if lock is None:
            lock = threading.Lock()
            _AUTO_HOOK_LOCKS[batch_id] = lock
        return lock


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def set_obs_uploader(uploader: Optional[ObsUploaderCallable]) -> None:
    """Override OBS uploader (pass None to restore default ``obsutil`` uploader)."""
    global _OBS_UPLOADER
    _OBS_UPLOADER = uploader


def get_obs_uploader() -> ObsUploaderCallable:
    return _OBS_UPLOADER if _OBS_UPLOADER is not None else _default_obs_uploader


def set_obs_downloader(downloader: Optional[ObsDownloaderCallable]) -> None:
    """Override OBS trajectory downloader (pass None to restore default ``obsutil`` downloader)."""
    global _OBS_DOWNLOADER
    _OBS_DOWNLOADER = downloader


def get_obs_downloader() -> ObsDownloaderCallable:
    return _OBS_DOWNLOADER if _OBS_DOWNLOADER is not None else _default_obs_downloader


def is_chain_archive_obs_disabled(*, flag_override: bool | None = None) -> bool:
    """Return True when real OBS uploads must be strictly skipped."""
    if flag_override is not None:
        return bool(flag_override)
    if os.environ.get("HIVE_CHAIN_ARCHIVE_OBS_DISABLE", "").strip().lower() in _TRUTHY:
        return True
    return _bucket_is_obs_disabled(staging=False, flag_override=None)


def _platform_obs_bucket() -> str:
    raw = (
        os.environ.get("QC_ARCHIVE_OBS_BUCKET")
        or getattr(settings, "OBS_BUCKET", "")
        or "obs://rl-agentdata"
    ).strip().rstrip("/")
    if not raw.startswith("obs://"):
        raw = "obs://" + raw.lstrip("/")
    parsed = urlsplit(raw)
    if not parsed.netloc:
        return "obs://rl-agentdata"
    return f"obs://{parsed.netloc}"


def default_archive_prefix() -> str:
    """Return normalized default ``obs://<bucket>/<prefix>`` archive root."""
    bucket = _platform_obs_bucket()
    env_custom = (
        os.environ.get("HIVE_CHAIN_ARCHIVE_DEFAULT_PREFIX")
        or os.environ.get("QC_ARCHIVE_OBS_PREFIX")
        or ""
    ).strip()
    if env_custom:
        if "://" in env_custom:
            try:
                return _bucket_validate_obs_target(env_custom)
            except ArchivePathError:
                pass
        else:
            try:
                sub = _bucket_validate_subdir_strict(env_custom, allow_empty=False)
                return f"{bucket}/{sub}"
            except ArchivePathError:
                pass
    return f"{bucket}/archive"


def _parse_prefix_entry(raw: str, *, default_bucket: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" in text:
        return _bucket_validate_obs_target(text)
    sub = _bucket_validate_subdir_strict(text, allow_empty=False)
    return f"{default_bucket}/{sub}"


def get_allowed_archive_prefixes(batch_obs_root: str | None = None) -> tuple[str, ...]:
    """Return effective Fail-Closed OBS prefix whitelist aligned with TEAM-238 & TEAM-251.

    Explicit env whitelists take strict precedence:
    1. ``HIVE_CHAIN_ARCHIVE_ALLOWED_PREFIXES``
    2. ``QC_ARCHIVE_ALLOWED_OBS_PREFIXES`` (TEAM-251)
    3. ``QC_ARCHIVE_ALLOWED_PREFIXES`` (TEAM-238)

    When no env whitelist is set, defaults to safe archive prefixes anchored to the
    configured platform OBS bucket (``<bucket>/archive``, ``<bucket>/wanyi/archive``,
    configured default prefix, and batch-local ``<batch_obs_root>/archive`` when inside
    the same bucket).
    """
    bucket = _platform_obs_bucket()
    for env_name in (
        "HIVE_CHAIN_ARCHIVE_ALLOWED_PREFIXES",
        "QC_ARCHIVE_ALLOWED_OBS_PREFIXES",
        "QC_ARCHIVE_ALLOWED_PREFIXES",
    ):
        raw = os.environ.get(env_name, "").strip()
        if not raw:
            continue
        prefixes: list[str] = []
        for part in raw.split(","):
            cleaned = part.strip()
            if not cleaned:
                continue
            try:
                norm = _parse_prefix_entry(cleaned, default_bucket=bucket)
            except ArchivePathError as exc:
                raise ChainValidationError(f"环境变量 {env_name} 包含非法归档前缀 {cleaned!r}: {exc}") from exc
            if norm and norm not in prefixes:
                prefixes.append(norm)
        if prefixes:
            return tuple(prefixes)

    defaults: list[str] = []
    for cand in (
        default_archive_prefix(),
        f"{bucket}/archive",
        f"{bucket}/wanyi/archive",
    ):
        if cand and cand not in defaults:
            defaults.append(cand)

    if batch_obs_root and isinstance(batch_obs_root, str) and batch_obs_root.strip():
        try:
            norm_root = validate_obs_uri(batch_obs_root.strip(), field="obs_root", allow_bucket_root=False)
            if norm_root.startswith(bucket + "/"):
                batch_arch = f"{norm_root}/archive"
                if batch_arch not in defaults:
                    defaults.append(batch_arch)
        except Exception:
            pass
    return tuple(defaults)


def normalize_and_validate_archive_target(
    raw_target: Any,
    *,
    raw_subdir: Any = None,
    batch_obs_root: str | None = None,
    allowed_prefixes: Sequence[str] | None = None,
) -> str:
    """Validate and normalize an archive target OBS path or relative subdir (Fail-Closed)."""
    has_target = raw_target is not None and str(raw_target).strip() != ""
    has_subdir = raw_subdir is not None and str(raw_subdir).strip() != ""
    if not has_target and not has_subdir:
        raise ChainValidationError("归档目标 OBS 路径不能为空")
    if has_target and not isinstance(raw_target, str):
        raise ChainValidationError("target_obs_path 必须为字符串")
    if has_subdir and not isinstance(raw_subdir, str):
        raise ChainValidationError("archive_subdir 必须为字符串")

    eff_prefixes = (
        tuple(allowed_prefixes)
        if allowed_prefixes is not None
        else get_allowed_archive_prefixes(batch_obs_root=batch_obs_root)
    )
    def_prefix = default_archive_prefix()

    try:
        if has_target:
            target_str = raw_target.strip()
            if "://" in target_str:
                obs_uri = _bucket_validate_obs_target(
                    target_str,
                    allowed_prefixes=eff_prefixes,
                )
                if has_subdir:
                    sub = _bucket_validate_subdir_strict(raw_subdir, allow_empty=False)
                    obs_uri = _bucket_validate_obs_target(
                        f"{obs_uri}/{sub}",
                        allowed_prefixes=eff_prefixes,
                    )
                return obs_uri
            # Treat non-URI target strictly as a relative subdirectory under default_archive_prefix
            sub = _bucket_validate_subdir_strict(target_str, allow_empty=False)
            if has_subdir:
                sub2 = _bucket_validate_subdir_strict(raw_subdir, allow_empty=False)
                if sub2 != sub:
                    raise ArchivePathError(
                        f"target_obs_path({sub!r}) 与 archive_subdir({sub2!r}) 冲突"
                    )
            return _bucket_validate_obs_target(
                f"{def_prefix}/{sub}",
                allowed_prefixes=eff_prefixes,
            )

        sub = _bucket_validate_subdir_strict(raw_subdir, allow_empty=False)
        return _bucket_validate_obs_target(
            f"{def_prefix}/{sub}",
            allowed_prefixes=eff_prefixes,
        )
    except ArchivePathError as exc:
        raise ChainValidationError(str(exc)) from exc


def default_archive_config() -> dict[str, Any]:
    """Return backward-compatible disabled default archive config for legacy batches."""
    return {
        "enabled": False,
        "mode": "manual",
        "target_obs_path": "",
        "micro_batch_size": DEFAULT_MICRO_BATCH_SIZE,
        "allow_override_at_archive": True,
        "only_final_passed": True,
        "uuid_map_filename": DEFAULT_UUID_MAP_JSON_FILENAME,
        "archive_format": "uuid_map_v1",
        "upload_to_obs": True,
    }


def validate_and_normalize_archive_config(
    raw_cfg: Mapping[str, Any] | None,
    *,
    batch_obs_root: str | None = None,
    allowed_prefixes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Validate and normalize optional ``archive_config`` aligned with TEAM-238 & TEAM-251."""
    if raw_cfg is None:
        return default_archive_config()
    if not isinstance(raw_cfg, Mapping):
        raise ChainValidationError("archive_config 必须为对象（dict）")
    if not raw_cfg:
        return default_archive_config()

    assert_no_plaintext_secrets(dict(raw_cfg), "archive_config")

    enabled = raw_cfg.get("enabled", False)
    if type(enabled) is not bool:
        raise ChainValidationError("archive_config.enabled 必须为布尔值")

    raw_mode = raw_cfg.get("mode")
    if raw_mode is None or str(raw_mode).strip() == "":
        mode = "auto_streaming" if enabled else "manual"
    else:
        mode_key = str(raw_mode).strip().lower()
        if mode_key not in _ARCHIVE_MODE_ALIASES:
            raise ChainValidationError(
                f"archive_config.mode={raw_mode!r} 无效，允许值: {list(VALID_CHAIN_ARCHIVE_MODES)}"
            )
        mode = _ARCHIVE_MODE_ALIASES[mode_key]

    raw_mb = raw_cfg.get("micro_batch_size", DEFAULT_MICRO_BATCH_SIZE)
    if type(raw_mb) is bool:
        raise ChainValidationError("archive_config.micro_batch_size 必须为正整数")
    try:
        micro_batch_size = int(raw_mb)
    except (TypeError, ValueError) as exc:
        raise ChainValidationError("archive_config.micro_batch_size 必须为正整数") from exc
    if micro_batch_size < 1 or micro_batch_size > MAX_MICRO_BATCH_SIZE:
        raise ChainValidationError(
            f"archive_config.micro_batch_size 必须在 1..{MAX_MICRO_BATCH_SIZE} 之间，收到 {micro_batch_size}"
        )

    allow_override = raw_cfg.get("allow_override_at_archive", True)
    if type(allow_override) is not bool:
        raise ChainValidationError("archive_config.allow_override_at_archive 必须为布尔值")

    only_final_passed = raw_cfg.get("only_final_passed", True)
    if type(only_final_passed) is not bool:
        raise ChainValidationError("archive_config.only_final_passed 必须为布尔值")
    if not only_final_passed:
        raise ChainValidationError(
            "原生链式最终归档强制仅归档全链通过轨迹（only_final_passed=true），禁止混入未通过轨迹"
        )

    upload_to_obs = raw_cfg.get("upload_to_obs", True)
    if type(upload_to_obs) is not bool:
        raise ChainValidationError("archive_config.upload_to_obs 必须为布尔值")

    uuid_map_filename = str(raw_cfg.get("uuid_map_filename") or DEFAULT_UUID_MAP_JSON_FILENAME).strip()
    archive_format = str(raw_cfg.get("archive_format") or "uuid_map_v1").strip()
    try:
        uuid_map_filename = sanitize_path_segment(
            uuid_map_filename, label="archive_config.uuid_map_filename", allow_sanitize=False
        )
        archive_format = sanitize_path_segment(
            archive_format, label="archive_config.archive_format", allow_sanitize=False
        )
    except Exception as exc:
        raise ChainValidationError(str(exc)) from exc

    raw_target = (
        raw_cfg.get("target_obs_path")
        if raw_cfg.get("target_obs_path") not in (None, "")
        else (raw_cfg.get("target_obs_uri") or raw_cfg.get("archive_target"))
    )
    raw_subdir = raw_cfg.get("archive_subdir") or raw_cfg.get("subdir")
    target_obs_path = ""
    if (raw_target is not None and str(raw_target).strip() != "") or (
        raw_subdir is not None and str(raw_subdir).strip() != ""
    ):
        target_obs_path = normalize_and_validate_archive_target(
            raw_target,
            raw_subdir=raw_subdir,
            batch_obs_root=batch_obs_root,
            allowed_prefixes=allowed_prefixes,
        )

    return {
        "enabled": enabled,
        "mode": mode,
        "target_obs_path": target_obs_path,
        "micro_batch_size": micro_batch_size,
        "allow_override_at_archive": allow_override,
        "only_final_passed": True,
        "uuid_map_filename": uuid_map_filename,
        "archive_format": archive_format,
        "upload_to_obs": upload_to_obs,
    }


def _resolve_output_filenames(uuid_map_filename: str) -> tuple[str, str]:
    configured = str(uuid_map_filename or DEFAULT_UUID_MAP_JSON_FILENAME).strip()
    if configured.endswith(".uuid_map.jsonl"):
        stem = configured[: -len(".uuid_map.jsonl")] or "archive"
        return configured, f"{stem}.uuid_map.json"
    if configured.endswith(".jsonl"):
        stem = configured[: -len(".jsonl")] or "archive"
        jsonl_name = configured if configured.endswith(".uuid_map.jsonl") else f"{stem}.uuid_map.jsonl"
        return jsonl_name, f"{stem}.json"
    if configured.endswith(".json"):
        stem = configured[: -len(".json")] or "uuid_map"
        jsonl_name = DEFAULT_UUID_MAP_JSONL_FILENAME if stem == "uuid_map" else f"{stem}.uuid_map.jsonl"
        return jsonl_name, configured
    return f"{configured}.uuid_map.jsonl", f"{configured}.json"


def _derive_archive_jsonl_filename(uuid_map_jsonl_filename: str) -> str:
    """Derive paired training trajectory JSONL filename matching :8090 ``X.jsonl <-> X.uuid_map.jsonl``."""
    name = str(uuid_map_jsonl_filename or DEFAULT_UUID_MAP_JSONL_FILENAME).strip()
    if name.endswith(".uuid_map.jsonl"):
        stem = name[: -len(".uuid_map.jsonl")] or "archive"
        return f"{stem}.jsonl"
    return DEFAULT_ARCHIVE_JSONL_FILENAME


def chain_archive_local_root() -> Path:
    """Root local directory storing normalized per-target archive buckets."""
    env_root = os.environ.get("HIVE_CHAIN_ARCHIVE_LOCAL_ROOT", "").strip()
    root = Path(env_root).resolve() if env_root else (Path(settings.INSTANCE_DIR).resolve() / "chains" / "_archives")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _local_dir_for_target_obs(target_obs_path: str) -> Path:
    """Deterministically map a normalized ``obs://bucket/path`` URI to an isolated local directory."""
    root = chain_archive_local_root().resolve()
    parsed = urlsplit(target_obs_path)
    safe_bucket = _SAFE_STORAGE_SEG_RE.sub("_", parsed.netloc).strip("._") or "bucket"
    rel_segs = [
        _SAFE_STORAGE_SEG_RE.sub("_", seg).strip("._") or "seg"
        for seg in parsed.path.removeprefix("/").split("/")
        if seg
    ]
    if not rel_segs:
        raise ChainValidationError(f"无法映射空的 OBS 路径: {target_obs_path!r}")
    candidate = (root / safe_bucket / Path(*rel_segs)).resolve()
    if not candidate.is_relative_to(root):
        raise ChainValidationError(f"归档本地目录越界: {target_obs_path!r}")
    return candidate


@dataclass(frozen=True)
class ResolvedChainArchiveTarget:
    target_obs_path: str
    bucket_lock_key: str
    source: str  # "request_override" | "batch_config" | "last_override" | "global_default"
    local_dir: Path
    uuid_map_jsonl_filename: str
    uuid_map_json_filename: str
    archive_config: dict[str, Any]
    archive_jsonl_filename: str = DEFAULT_ARCHIVE_JSONL_FILENAME

    def artifact_paths(self, batch_id: str) -> dict[str, str]:
        safe_batch = sanitize_path_segment(batch_id, label="batch_id", allow_sanitize=True)
        obs_base = self.target_obs_path.rstrip("/")
        return {
            "archive_jsonl_obs_uri": f"{obs_base}/{self.archive_jsonl_filename}",
            "run_jsonl_obs_uri": f"{obs_base}/runs/{safe_batch}/{safe_batch}.jsonl",
            "uuid_map_jsonl_obs_uri": f"{obs_base}/{self.uuid_map_jsonl_filename}",
            "uuid_map_json_obs_uri": f"{obs_base}/{self.uuid_map_json_filename}",
            "run_uuid_map_jsonl_obs_uri": f"{obs_base}/runs/{safe_batch}/{safe_batch}.uuid_map.jsonl",
            "batch_manifest_obs_uri": f"{obs_base}/runs/{safe_batch}/batch_manifest.json",
            "archive_index_obs_uri": f"{obs_base}/{ARCHIVE_INDEX_FILENAME}",
            "archive_jsonl_local_path": str(self.local_dir / self.archive_jsonl_filename),
            "run_jsonl_local_path": str(self.local_dir / "runs" / safe_batch / f"{safe_batch}.jsonl"),
            "uuid_map_jsonl_local_path": str(self.local_dir / self.uuid_map_jsonl_filename),
            "uuid_map_json_local_path": str(self.local_dir / self.uuid_map_json_filename),
            "run_uuid_map_jsonl_local_path": str(self.local_dir / "runs" / safe_batch / f"{safe_batch}.uuid_map.jsonl"),
            "batch_manifest_local_path": str(self.local_dir / "runs" / safe_batch / "batch_manifest.json"),
            "archive_index_local_path": str(self.local_dir / ARCHIVE_INDEX_FILENAME),
        }


def _extract_batch_archive_config(batch: Mapping[str, Any]) -> dict[str, Any]:
    raw = _json_loads(batch.get("archive_config_json"), {})
    if not raw:
        cfg_json = _json_loads(batch.get("config_json"), {})
        if isinstance(cfg_json, Mapping) and isinstance(cfg_json.get("archive_config"), Mapping):
            raw = cfg_json["archive_config"]
    if not isinstance(raw, Mapping) or not raw:
        return default_archive_config()
    # Rehydrate without failing on stored legacy values if whitelist env changed after creation
    merged = default_archive_config()
    merged.update(raw)
    if str(merged.get("mode") or "") in _ARCHIVE_MODE_ALIASES:
        merged["mode"] = _ARCHIVE_MODE_ALIASES[str(merged["mode"])]
    else:
        merged["mode"] = "auto_streaming" if merged.get("enabled") else "manual"
    merged["enabled"] = bool(merged.get("enabled", False))
    merged["micro_batch_size"] = max(1, int(merged.get("micro_batch_size") or DEFAULT_MICRO_BATCH_SIZE))
    merged["allow_override_at_archive"] = bool(merged.get("allow_override_at_archive", True))
    merged["only_final_passed"] = True
    merged["upload_to_obs"] = bool(merged.get("upload_to_obs", True))
    merged["target_obs_path"] = str(merged.get("target_obs_path") or "").strip().rstrip("/")
    return merged


def resolve_effective_archive_target(
    batch: Mapping[str, Any],
    *,
    request_target: Any = None,
    request_subdir: Any = None,
    allowed_prefixes: Sequence[str] | None = None,
    prefer_last_override: bool = False,
) -> ResolvedChainArchiveTarget:
    """Resolve effective archive target for a native chain batch with Fail-Closed validation.

    Precedence:
    1. Request dynamic override (``request_target`` / ``request_subdir``)
    2. Last explicit override (when ``prefer_last_override=True`` for status display / retry)
    3. Batch ``archive_config.target_obs_path``
    4. Global default fallback ``<default_archive_prefix>/<batch_id>``
    """
    cfg = _extract_batch_archive_config(batch)
    batch_id = str(batch.get("id") or "batch")
    batch_obs_root = str(batch.get("obs_root") or "").strip() or None
    jsonl_name, json_name = _resolve_output_filenames(cfg["uuid_map_filename"])
    archive_jsonl_name = _derive_archive_jsonl_filename(jsonl_name)
    eff_prefixes = (
        tuple(allowed_prefixes)
        if allowed_prefixes is not None
        else get_allowed_archive_prefixes(batch_obs_root=batch_obs_root)
    )

    preset_uri: Optional[str] = None
    if cfg.get("target_obs_path"):
        preset_uri = normalize_and_validate_archive_target(
            cfg["target_obs_path"],
            batch_obs_root=batch_obs_root,
            allowed_prefixes=eff_prefixes,
        )

    has_req_target = request_target is not None and str(request_target).strip() != ""
    has_req_subdir = request_subdir is not None and str(request_subdir).strip() != ""
    if has_req_target or has_req_subdir:
        candidate = normalize_and_validate_archive_target(
            request_target,
            raw_subdir=request_subdir,
            batch_obs_root=batch_obs_root,
            allowed_prefixes=eff_prefixes,
        )
        if not cfg["allow_override_at_archive"] and preset_uri and candidate != preset_uri:
            raise ChainValidationError("当前批次的 archive_config 禁止在归档期动态覆盖目标路径")
        return ResolvedChainArchiveTarget(
            target_obs_path=candidate,
            bucket_lock_key=candidate,
            source="request_override",
            local_dir=_local_dir_for_target_obs(candidate),
            uuid_map_jsonl_filename=jsonl_name,
            uuid_map_json_filename=json_name,
            archive_config=cfg,
            archive_jsonl_filename=archive_jsonl_name,
        )

    state = _json_loads(batch.get("archive_state_json"), {})
    if prefer_last_override and isinstance(state, Mapping):
        last_target = str(state.get("last_target_obs_path") or "").strip()
        last_source = str(state.get("last_target_source") or "").strip()
        if last_target and last_source == "request_override":
            try:
                norm_last = normalize_and_validate_archive_target(
                    last_target,
                    batch_obs_root=batch_obs_root,
                    allowed_prefixes=eff_prefixes,
                )
                return ResolvedChainArchiveTarget(
                    target_obs_path=norm_last,
                    bucket_lock_key=norm_last,
                    source="request_override",
                    local_dir=_local_dir_for_target_obs(norm_last),
                    uuid_map_jsonl_filename=jsonl_name,
                    uuid_map_json_filename=json_name,
                    archive_config=cfg,
                    archive_jsonl_filename=archive_jsonl_name,
                )
            except ChainValidationError:
                pass

    if preset_uri:
        return ResolvedChainArchiveTarget(
            target_obs_path=preset_uri,
            bucket_lock_key=preset_uri,
            source="batch_config",
            local_dir=_local_dir_for_target_obs(preset_uri),
            uuid_map_jsonl_filename=jsonl_name,
            uuid_map_json_filename=json_name,
            archive_config=cfg,
            archive_jsonl_filename=archive_jsonl_name,
        )

    safe_bid = sanitize_path_segment(batch_id, label="batch_id", allow_sanitize=True)
    fallback_base = eff_prefixes[0] if eff_prefixes else default_archive_prefix()
    fallback_uri = normalize_and_validate_archive_target(
        f"{fallback_base.rstrip('/')}/{safe_bid}",
        batch_obs_root=batch_obs_root,
        allowed_prefixes=eff_prefixes,
    )
    return ResolvedChainArchiveTarget(
        target_obs_path=fallback_uri,
        bucket_lock_key=fallback_uri,
        source="global_default",
        local_dir=_local_dir_for_target_obs(fallback_uri),
        uuid_map_jsonl_filename=jsonl_name,
        uuid_map_json_filename=json_name,
        archive_config=cfg,
        archive_jsonl_filename=archive_jsonl_name,
    )


_RENAME_UNSUPPORTED_ERRNOS = frozenset({
    errno.EPERM,
    errno.ENOSYS,
    errno.EOPNOTSUPP,
    errno.EXDEV,
})
_FSYNC_IGNORABLE_ERRNOS = frozenset({
    errno.EINVAL,
    errno.ENOSYS,
    errno.EOPNOTSUPP,
    errno.EBADF,
})


def _best_effort_fsync(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in _FSYNC_IGNORABLE_ERRNOS:
            raise


def _write_bytes_in_place_verified(path: Path, data: bytes) -> None:
    """Verified in-place write fallback for filesystems lacking POSIX rename (e.g. SFS Turbo NFSv3).

    Callers in ``archive_chain_batch`` hold ``archive_target_lock`` (thread RLock + cross-process
    flock) and persist data files strictly before manifests/indexes so retries stay idempotent.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fp:
        fp.write(data)
        fp.flush()
        _best_effort_fsync(fp.fileno())
    actual_size = path.stat().st_size
    if actual_size != len(data):
        raise OSError(
            errno.EIO,
            f"写入归档文件字节校验不匹配 ({path.name}: expected={len(data)}, actual={actual_size})",
        )


def _atomic_write_text(
    path: Path,
    content: str,
    *,
    rename_state: Optional[dict[str, bool]] = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    if rename_state is not None and rename_state.get("supported") is False:
        _write_bytes_in_place_verified(path, data)
        return

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_active = True
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
            fp.flush()
            _best_effort_fsync(fp.fileno())
        try:
            os.replace(tmp_name, path)
            tmp_active = False
        except OSError as exc:
            if exc.errno not in _RENAME_UNSUPPORTED_ERRNOS:
                raise
            # Huawei SFS Turbo (OBS-backed NFSv3) rejects rename/replace with EPERM even when
            # directory & file writes succeed. Fall back to verified in-place write under bucket lock.
            logger.info(
                "Archive target filesystem does not support atomic rename (%s, errno=%s); "
                "falling back to verified in-place write for %s",
                type(exc).__name__,
                exc.errno,
                path,
            )
            if rename_state is not None:
                rename_state["supported"] = False
            _write_bytes_in_place_verified(path, data)
    finally:
        if tmp_active:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _dumps_jsonl_line(obj: Mapping[str, Any], *, sort_keys: bool = False) -> str:
    """Serialize a JSON object onto a single JSONL line safely escaping Unicode line separators.

    Python's ``json.dumps(..., ensure_ascii=False)`` leaves ``U+2028`` (Line Separator),
    ``U+2029`` (Paragraph Separator), and ``U+0085`` (NEL) unescaped. Downstream tools using
    ``str.splitlines()`` or JS line parsers would split mid-string and see false JSON corruption.
    Escaping these three code points is 100% RFC 8259 compliant and preserves exact semantics.
    """
    raw = json.dumps(dict(obj), ensure_ascii=False, sort_keys=sort_keys)
    if "\u2028" in raw or "\u2029" in raw or "\u0085" in raw:
        raw = (
            raw.replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
            .replace("\u0085", "\\u0085")
        )
    return raw


def _iter_jsonl_lines(path: Path) -> Iterator[tuple[int, str]]:
    """Stream lines strictly separated by ``\\n`` (never splitting on ``U+2028``/``U+2029``/``U+0085``)."""
    with path.open("r", encoding="utf-8", newline="\n") as fp:
        for lineno, raw_line in enumerate(fp, start=1):
            if raw_line.endswith("\n"):
                raw_line = raw_line[:-1]
            if raw_line.endswith("\r"):
                raw_line = raw_line[:-1]
            yield lineno, raw_line


def _write_jsonl_records_in_place_verified(
    path: Path,
    records: Sequence[Mapping[str, Any]],
    *,
    sort_keys: bool = False,
) -> tuple[int, int]:
    """Streaming verified in-place JSONL write for filesystems lacking POSIX rename (SFS Turbo)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    total_lines = 0
    total_bytes = 0
    with path.open("wb") as fp:
        for rec in records:
            line_bytes = (_dumps_jsonl_line(rec, sort_keys=sort_keys) + "\n").encode("utf-8")
            fp.write(line_bytes)
            total_lines += 1
            total_bytes += len(line_bytes)
        fp.flush()
        _best_effort_fsync(fp.fileno())
    actual_size = path.stat().st_size
    if actual_size != total_bytes:
        raise OSError(
            errno.EIO,
            f"写入归档 JSONL 文件字节校验不匹配 ({path.name}: expected={total_bytes}, actual={actual_size})",
        )
    return total_lines, total_bytes


def _atomic_write_jsonl_records(
    path: Path,
    records: Sequence[Mapping[str, Any]],
    *,
    rename_state: Optional[dict[str, bool]] = None,
    sort_keys: bool = False,
) -> tuple[int, int]:
    """Stream-write JSONL records atomically (with SFS Turbo NFSv3 EPERM fallback) and return ``(lines, bytes)``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if rename_state is not None and rename_state.get("supported") is False:
        return _write_jsonl_records_in_place_verified(path, records, sort_keys=sort_keys)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_active = True
    total_lines = 0
    total_bytes = 0
    try:
        with os.fdopen(fd, "wb") as fp:
            for rec in records:
                line_bytes = (_dumps_jsonl_line(rec, sort_keys=sort_keys) + "\n").encode("utf-8")
                fp.write(line_bytes)
                total_lines += 1
                total_bytes += len(line_bytes)
            fp.flush()
            _best_effort_fsync(fp.fileno())
        tmp_size = os.stat(tmp_name).st_size
        if tmp_size != total_bytes:
            raise OSError(
                errno.EIO,
                f"归档 JSONL 临时文件字节校验不匹配 ({path.name}: expected={total_bytes}, actual={tmp_size})",
            )
        try:
            os.replace(tmp_name, path)
            tmp_active = False
        except OSError as exc:
            if exc.errno not in _RENAME_UNSUPPORTED_ERRNOS:
                raise
            logger.info(
                "Archive target filesystem does not support atomic rename (%s, errno=%s); "
                "falling back to verified in-place JSONL write for %s",
                type(exc).__name__,
                exc.errno,
                path,
            )
            if rename_state is not None:
                rename_state["supported"] = False
            return _write_jsonl_records_in_place_verified(path, records, sort_keys=sort_keys)
    finally:
        if tmp_active:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return total_lines, total_bytes


def _validate_local_archive_files_before_upload(
    file_pairs: Sequence[tuple[Path, str]],
    expected_sizes: Mapping[Path, int],
) -> None:
    """Verify every persisted local archive file before invoking OBS upload (Fail-Closed)."""
    for local_file, obs_uri in file_pairs:
        if not local_file.is_file():
            raise ArchiveTrajectoryError(
                f"上传前本地归档文件缺失 ({local_file.name} -> {obs_uri})",
                error_code="ARCHIVE_LOCAL_FILE_MISSING",
                uri=obs_uri,
            )
        actual_size = local_file.stat().st_size
        exp_size = expected_sizes.get(local_file)
        if exp_size is not None and actual_size != exp_size:
            raise ArchiveTrajectoryError(
                f"上传前本地归档文件字节校验不匹配 ({local_file.name}: expected={exp_size}, actual={actual_size})",
                error_code="ARCHIVE_LOCAL_FILE_SIZE_MISMATCH",
                uri=obs_uri,
            )
        if local_file.suffix.lower() == ".jsonl" and actual_size > 0:
            with local_file.open("rb") as fp:
                fp.seek(-1, os.SEEK_END)
                last_byte = fp.read(1)
            if last_byte != b"\n":
                raise ArchiveTrajectoryError(
                    f"上传前本地归档 JSONL 末尾缺少换行符，疑似写入不完整 ({local_file.name})",
                    error_code="ARCHIVE_LOCAL_FILE_TRUNCATED",
                    uri=obs_uri,
                )


def _atomic_write_json(
    path: Path,
    payload: Any,
    *,
    rename_state: Optional[dict[str, bool]] = None,
) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _atomic_write_text(path, text, rename_state=rename_state)


def _read_json_file(path: Path) -> Optional[dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _parse_uuid_map_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    try:
        for _lineno, raw_line in _iter_jsonl_lines(path):
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("run_id") and row.get("case_id") and row.get("traj_uuid"):
                entries.append(row)
    except (OSError, UnicodeDecodeError):
        return []
    return entries


def _serialize_uuid_map_jsonl(entries: Sequence[Mapping[str, Any]]) -> str:
    if not entries:
        return ""
    return "".join(
        _dumps_jsonl_line(entry, sort_keys=True) + "\n"
        for entry in entries
    )


def _serialize_jsonl_records(records: Sequence[Mapping[str, Any]]) -> str:
    if not records:
        return ""
    return "".join(
        _dumps_jsonl_line(rec, sort_keys=False) + "\n"
        for rec in records
    )


def _dedup_key(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(entry["run_id"]), str(entry["case_id"]), str(entry["traj_uuid"]))


def _scrub_obs_error(text: str, runtime_secrets: Sequence[str]) -> str:
    out = str(text or "")
    for secret in runtime_secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
    return redact_obs_text(out)


def _resolve_archive_obsutil_bin() -> str:
    """Resolve runtime ``obsutil`` path (supports configured path file or executable on PATH)."""
    for cand in (
        os.environ.get("CHAIN_OBSUTIL_PATH"),
        os.environ.get("OBSUTIL_PATH"),
        getattr(settings, "OBSUTIL_PATH", ""),
    ):
        text = str(cand or "").strip()
        if text and Path(text).is_file():
            return text
    return resolve_obsutil_binary()


def _obsutil_config_has_credentials(path: Path) -> bool:
    """Return True iff ``obsutil`` config file exists and contains non-placeholder ``ak`` & ``sk``."""
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    has_ak = False
    has_sk = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip().lower()
        val = v.strip()
        if not val or "***" in val or val.lower().startswith("provide your"):
            continue
        if key == "ak":
            has_ak = True
        elif key == "sk":
            has_sk = True
    return has_ak and has_sk


def _archive_obs_upload_timeout() -> int:
    raw = str(os.environ.get("CHAIN_ARCHIVE_OBS_UPLOAD_TIMEOUT") or "").strip()
    try:
        val = int(raw) if raw else DEFAULT_ARCHIVE_OBS_UPLOAD_TIMEOUT
    except ValueError:
        val = DEFAULT_ARCHIVE_OBS_UPLOAD_TIMEOUT
    return max(30, val)


def _archive_obs_download_timeout() -> int:
    raw = str(os.environ.get("CHAIN_ARCHIVE_OBS_DOWNLOAD_TIMEOUT") or "").strip()
    try:
        val = int(raw) if raw else DEFAULT_ARCHIVE_OBS_DOWNLOAD_TIMEOUT
    except ValueError:
        val = DEFAULT_ARCHIVE_OBS_DOWNLOAD_TIMEOUT
    return max(30, val)


def _default_obs_uploader(
    file_pairs: Sequence[tuple[Path, str]],
    target_obs_path: str,
    *,
    progress_cb: Optional[ObsUploadProgressCallback] = None,
) -> dict[str, Any]:
    """Upload archive artifacts to OBS using runtime ``obsutil cp -u -f`` (0600 ephemeral config, zero argv keys)."""
    if is_chain_archive_obs_disabled():
        return {"uploaded": False, "status": "disabled", "files": []}

    obsutil_bin = _resolve_archive_obsutil_bin()
    if not obsutil_bin:
        return {
            "uploaded": False,
            "status": "local_only",
            "files": [],
            "detail": "未检测到 obsutil 可执行文件，仅落盘本地归档目录",
        }

    creds = resolve_obs_runtime_credentials()
    has_obsutil_cfg = _obsutil_config_has_credentials(Path.home() / ".obsutilconfig")
    force_upload = os.environ.get("HIVE_CHAIN_ARCHIVE_OBS_UPLOAD", "").strip().lower() in _TRUTHY

    if not (has_obsutil_cfg or creds.is_configured or force_upload):
        return {
            "uploaded": False,
            "status": "local_only",
            "files": [],
            "detail": "未配置 OBS 运行时凭据或 ~/.obsutilconfig，仅落盘本地归档目录",
        }

    existing_pairs = [(local_file, obs_uri) for local_file, obs_uri in file_pairs if local_file.is_file()]
    total_files = len(existing_pairs)
    upload_timeout = _archive_obs_upload_timeout()
    uploaded_uris: list[str] = []
    runtime_secrets = [creds.ak, creds.sk]
    with ephemeral_obsutil_config_file(creds) as cfg_path:
        for idx, (local_file, obs_uri) in enumerate(existing_pairs, start=1):
            if progress_cb is not None:
                progress_cb(idx - 1, total_files, local_file.name, obs_uri)
            cmd = [obsutil_bin, "cp", str(local_file), obs_uri, "-u", "-f"]
            if cfg_path:
                cmd.append(f"-config={cfg_path}")
            elif creds.endpoint:
                cmd.append(f"-e={creds.endpoint}")
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=upload_timeout)
            except Exception as exc:
                raise RuntimeError(
                    f"obsutil 上传异常 ({obs_uri}): {_scrub_obs_error(str(exc), runtime_secrets)}"
                ) from exc
            if proc.returncode != 0:
                err_detail = _scrub_obs_error(proc.stderr or proc.stdout or f"exit={proc.returncode}", runtime_secrets)
                raise RuntimeError(f"obsutil 上传失败 ({obs_uri}): {err_detail[:400]}")
            uploaded_uris.append(obs_uri)
            if progress_cb is not None:
                progress_cb(idx, total_files, local_file.name, obs_uri)

    return {
        "uploaded": True,
        "status": "uploaded",
        "files": uploaded_uris,
    }


def _default_obs_downloader(obs_uri: str, dest_path: Path) -> Path:
    """Securely pull a trajectory object from OBS into ``dest_path`` via runtime ``obsutil``."""
    try:
        norm_uri = validate_obs_uri(obs_uri, field="trajectory_obs_uri", allow_bucket_root=False)
    except Exception as exc:
        raise ArchiveTrajectoryError(
            f"轨迹 OBS URI 非法 ({obs_uri!r}): {sanitize_secret_text(str(exc))}",
            error_code="ARCHIVE_TRAJECTORY_URI_INVALID",
            uri=str(obs_uri or ""),
        ) from exc

    if is_chain_archive_obs_disabled():
        raise ArchiveTrajectoryError(
            f"本地镜像未命中轨迹且 OBS 已被禁用，无法拉取 {norm_uri}",
            error_code="ARCHIVE_TRAJECTORY_NOT_FOUND",
            uri=norm_uri,
        )

    obsutil_bin = _resolve_archive_obsutil_bin()
    if not obsutil_bin:
        raise ArchiveTrajectoryError(
            f"本地镜像未命中轨迹且未检测到 obsutil 可执行文件，无法拉取 {norm_uri}",
            error_code="ARCHIVE_OBS_DOWNLOAD_FAILED",
            uri=norm_uri,
        )

    creds = resolve_obs_runtime_credentials()
    has_obsutil_cfg = _obsutil_config_has_credentials(Path.home() / ".obsutilconfig")
    force_dl = (
        os.environ.get("HIVE_CHAIN_ARCHIVE_OBS_DOWNLOAD", "").strip().lower() in _TRUTHY
        or os.environ.get("HIVE_CHAIN_ARCHIVE_OBS_UPLOAD", "").strip().lower() in _TRUTHY
    )
    if not (has_obsutil_cfg or creds.is_configured or force_dl):
        raise ArchiveTrajectoryError(
            f"本地镜像未命中轨迹且未配置 OBS 运行时凭据或 ~/.obsutilconfig，无法拉取 {norm_uri}",
            error_code="ARCHIVE_TRAJECTORY_NOT_FOUND",
            uri=norm_uri,
        )

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    download_timeout = _archive_obs_download_timeout()
    runtime_secrets = [creds.ak, creds.sk]
    with ephemeral_obsutil_config_file(creds) as cfg_path:
        cmd = [obsutil_bin, "cp", norm_uri, str(dest_path), "-u", "-f"]
        if cfg_path:
            cmd.append(f"-config={cfg_path}")
        elif creds.endpoint:
            cmd.append(f"-e={creds.endpoint}")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=download_timeout)
        except Exception as exc:
            raise ArchiveTrajectoryError(
                f"obsutil 拉取轨迹异常 ({norm_uri}): {_scrub_obs_error(str(exc), runtime_secrets)}",
                error_code="ARCHIVE_OBS_DOWNLOAD_FAILED",
                uri=norm_uri,
            ) from exc
        if proc.returncode != 0:
            err_detail = _scrub_obs_error(proc.stderr or proc.stdout or f"exit={proc.returncode}", runtime_secrets)
            raise ArchiveTrajectoryError(
                f"obsutil 拉取轨迹失败 ({norm_uri}): {err_detail[:400]}",
                error_code="ARCHIVE_OBS_DOWNLOAD_FAILED",
                uri=norm_uri,
            )

    if not dest_path.is_file():
        raise ArchiveTrajectoryError(
            f"obsutil 拉取轨迹返回成功但目标文件未生成: {norm_uri}",
            error_code="ARCHIVE_OBS_DOWNLOAD_FAILED",
            uri=norm_uri,
        )
    return dest_path


def _load_batch_snapshot(
    conn,
    batch_id: str,
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[int, dict[str, Any]]]]:
    brow = conn.execute("SELECT * FROM chain_batches WHERE id = ?", (batch_id,)).fetchone()
    if not brow:
        return None, [], [], {}
    stages = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM chain_stages WHERE batch_id = ? ORDER BY stage_index ASC",
            (batch_id,),
        ).fetchall()
    ]
    cases = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM chain_cases WHERE batch_id = ? ORDER BY case_index ASC",
            (batch_id,),
        ).fetchall()
    ]
    run_rows = conn.execute(
        "SELECT * FROM chain_case_stage_runs WHERE batch_id = ? "
        "ORDER BY case_id ASC, stage_index ASC, attempt ASC",
        (batch_id,),
    ).fetchall()
    latest_runs: dict[str, dict[int, dict[str, Any]]] = {}
    for r in run_rows:
        d = dict(r)
        latest_runs.setdefault(d["case_id"], {})[int(d["stage_index"])] = d
    return dict(brow), stages, cases, latest_runs


def evaluate_batch_cases_eligibility(
    stages: Sequence[Mapping[str, Any]],
    cases: Sequence[Mapping[str, Any]],
    latest_runs: Mapping[str, Mapping[int, Mapping[str, Any]]],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Strictly select ONLY final all-passed cases (every stage latest run == pass)."""
    if not stages:
        return [], {str(c["case_id"]): "empty_stages" for c in cases}

    eligible: list[dict[str, Any]] = []
    excluded: dict[str, str] = {}
    stage_count = len(stages)

    for case in cases:
        cid = str(case["case_id"])
        cstatus = str(case.get("status") or "pending").strip().lower()
        cverdict = str(case.get("final_verdict") or "").strip().lower()
        if cstatus != "completed":
            excluded[cid] = f"case_status:{cstatus}"
            continue
        if cverdict != "pass":
            excluded[cid] = f"final_verdict:{cverdict or 'empty'}"
            continue

        c_runs = latest_runs.get(cid, {})
        failed_reason: Optional[str] = None
        for idx in range(stage_count):
            st = stages[idx]
            rec = c_runs.get(idx)
            if not rec:
                failed_reason = f"stage_missing:{st['node_id']}"
                break
            r_status = str(rec.get("status") or "").strip().lower()
            r_verdict = str(rec.get("verdict") or "").strip().lower()
            if r_status != "pass" or r_verdict != "pass":
                failed_reason = f"stage_not_pass:{st['node_id']}:{r_status or 'empty'}/{r_verdict or 'empty'}"
                break

        if failed_reason is not None:
            excluded[cid] = failed_reason
        else:
            eligible.append(dict(case))

    return eligible, excluded


def _clean_obs_uri_value(val: Any) -> Optional[str]:
    if isinstance(val, str):
        cleaned = val.strip().rstrip("/")
        if cleaned.startswith("obs://"):
            return cleaned
    return None


def _extract_uri_from_receipt(receipt: Mapping[str, Any], keys: Sequence[str]) -> Optional[str]:
    outputs = receipt.get("outputs") if isinstance(receipt.get("outputs"), Mapping) else {}
    rollout = outputs.get("rollout") if isinstance(outputs.get("rollout"), Mapping) else {}
    artifacts = receipt.get("artifacts") if isinstance(receipt.get("artifacts"), Mapping) else {}
    for container in (outputs, rollout, receipt, artifacts):
        if not isinstance(container, Mapping):
            continue
        for key in keys:
            found = _clean_obs_uri_value(container.get(key))
            if found:
                return found
    return None


def _resolve_stage_trajectory_obs_uri(
    receipt: Mapping[str, Any],
    lmeta: Mapping[str, Any],
) -> Optional[str]:
    """Resolve stage final trajectory OBS URI with strict TEAM-295/TEAM-296 precedence.

    Priority:
    1. ``receipt.outputs.verified_trajectory_obs_uri``
    2. ``receipt.outputs.trajectory_obs_uri``
    3. ``receipt.outputs.rollout.verified_uri``
    4. ``receipt.outputs.rollout.uri``
    5. ``receipt.trajectory_obs_uri``
    6. Backward-compatible aliases and local ``case_index`` / ``node_meta`` fallbacks.
    """
    outputs = receipt.get("outputs") if isinstance(receipt.get("outputs"), Mapping) else {}
    rollout = outputs.get("rollout") if isinstance(outputs.get("rollout"), Mapping) else {}
    artifacts = receipt.get("artifacts") if isinstance(receipt.get("artifacts"), Mapping) else {}
    l_outputs = lmeta.get("outputs") if isinstance(lmeta.get("outputs"), Mapping) else {}
    l_rollout = l_outputs.get("rollout") if isinstance(l_outputs.get("rollout"), Mapping) else {}

    candidates = (
        outputs.get("verified_trajectory_obs_uri"),
        outputs.get("trajectory_obs_uri"),
        rollout.get("verified_uri"),
        rollout.get("uri"),
        receipt.get("trajectory_obs_uri"),
        # Compatibility fallbacks
        receipt.get("verified_trajectory_obs_uri"),
        outputs.get("traj_obs_uri"),
        outputs.get("trajectory_uri"),
        artifacts.get("verified_trajectory_obs_uri"),
        artifacts.get("trajectory_obs_uri"),
        artifacts.get("traj_obs_uri"),
        artifacts.get("trajectory_uri"),
        receipt.get("traj_obs_uri"),
        receipt.get("trajectory_uri"),
        l_outputs.get("verified_trajectory_obs_uri"),
        l_outputs.get("trajectory_obs_uri"),
        l_rollout.get("verified_uri"),
        l_rollout.get("uri"),
        lmeta.get("verified_trajectory_obs_uri"),
        lmeta.get("trajectory_obs_uri"),
    )
    for raw in candidates:
        found = _clean_obs_uri_value(raw)
        if found:
            return found
    return None


def _resolve_stage_raw_trajectory_obs_uri(
    receipt: Mapping[str, Any],
    lmeta: Mapping[str, Any],
) -> Optional[str]:
    """Resolve raw pre-QC rollout trajectory OBS URI (if provided) for auditability."""
    outputs = receipt.get("outputs") if isinstance(receipt.get("outputs"), Mapping) else {}
    rollout = outputs.get("rollout") if isinstance(outputs.get("rollout"), Mapping) else {}
    l_outputs = lmeta.get("outputs") if isinstance(lmeta.get("outputs"), Mapping) else {}
    l_rollout = l_outputs.get("rollout") if isinstance(l_outputs.get("rollout"), Mapping) else {}

    candidates = (
        outputs.get("raw_trajectory_obs_uri"),
        rollout.get("raw_uri"),
        rollout.get("uri"),
        receipt.get("raw_trajectory_obs_uri"),
        l_outputs.get("raw_trajectory_obs_uri"),
        l_rollout.get("raw_uri"),
        l_rollout.get("uri"),
        lmeta.get("raw_trajectory_obs_uri"),
    )
    for raw in candidates:
        found = _clean_obs_uri_value(raw)
        if found:
            return found
    return None


def _resolve_stage_workspace_obs_uri(
    receipt: Mapping[str, Any],
    lmeta: Mapping[str, Any],
    obs_uri: str,
) -> Optional[str]:
    """Resolve stage workspace OBS URI with strict TEAM-295/TEAM-296 precedence.

    Priority:
    1. ``receipt.outputs.workspace_obs_uri``
    2. ``receipt.outputs.rollout.workspace_uri``
    3. ``receipt.workspace_obs_uri``
    4. Backward-compatible aliases and local ``case_index`` / ``node_meta`` fallbacks
    5. Fallback ``<attempt_obs_uri>/rollout/workspace`` (aligns with actual rollout layout).
    """
    outputs = receipt.get("outputs") if isinstance(receipt.get("outputs"), Mapping) else {}
    rollout = outputs.get("rollout") if isinstance(outputs.get("rollout"), Mapping) else {}
    artifacts = receipt.get("artifacts") if isinstance(receipt.get("artifacts"), Mapping) else {}
    l_outputs = lmeta.get("outputs") if isinstance(lmeta.get("outputs"), Mapping) else {}
    l_rollout = l_outputs.get("rollout") if isinstance(l_outputs.get("rollout"), Mapping) else {}

    candidates = (
        outputs.get("workspace_obs_uri"),
        rollout.get("workspace_uri"),
        receipt.get("workspace_obs_uri"),
        # Compatibility fallbacks
        outputs.get("workspace_obs"),
        outputs.get("workspace_uri"),
        receipt.get("workspace_obs"),
        receipt.get("workspace_uri"),
        artifacts.get("workspace_obs_uri"),
        artifacts.get("workspace_obs"),
        artifacts.get("workspace_uri"),
        l_outputs.get("workspace_obs_uri"),
        l_rollout.get("workspace_uri"),
        lmeta.get("workspace_obs_uri"),
    )
    for raw in candidates:
        found = _clean_obs_uri_value(raw)
        if found:
            return found
    return f"{obs_uri}/rollout/workspace" if obs_uri else None


def _resolve_stage_qc_report_obs_uri(
    receipt: Mapping[str, Any],
    lmeta: Mapping[str, Any],
) -> Optional[str]:
    outputs = receipt.get("outputs") if isinstance(receipt.get("outputs"), Mapping) else {}
    qc_report_obj = outputs.get("qc_report") if isinstance(outputs.get("qc_report"), Mapping) else {}
    artifacts = receipt.get("artifacts") if isinstance(receipt.get("artifacts"), Mapping) else {}
    l_outputs = lmeta.get("outputs") if isinstance(lmeta.get("outputs"), Mapping) else {}
    l_qc = l_outputs.get("qc_report") if isinstance(l_outputs.get("qc_report"), Mapping) else {}

    candidates = (
        outputs.get("qc_report_obs_uri"),
        qc_report_obj.get("uri"),
        receipt.get("qc_report_obs_uri"),
        outputs.get("qc_report_uri"),
        receipt.get("qc_report_uri"),
        artifacts.get("qc_report_obs_uri"),
        artifacts.get("qc_report_uri"),
        l_outputs.get("qc_report_obs_uri"),
        l_qc.get("uri"),
        lmeta.get("qc_report_obs_uri"),
    )
    for raw in candidates:
        found = _clean_obs_uri_value(raw)
        if found:
            return found
    return None


def _resolve_stage_qc_pipeline_summary(
    receipt: Mapping[str, Any],
    lmeta: Mapping[str, Any],
) -> Optional[dict[str, Any]]:
    outputs = receipt.get("outputs") if isinstance(receipt.get("outputs"), Mapping) else {}
    l_outputs = lmeta.get("outputs") if isinstance(lmeta.get("outputs"), Mapping) else {}
    for cand in (
        outputs.get("qc_pipeline_summary"),
        receipt.get("qc_pipeline_summary"),
        l_outputs.get("qc_pipeline_summary"),
        lmeta.get("qc_pipeline_summary"),
    ):
        if isinstance(cand, Mapping) and cand:
            return dict(cand)
    return None


def _build_uuid_map_entry(
    batch: Mapping[str, Any],
    stages: Sequence[Mapping[str, Any]],
    case_row: Mapping[str, Any],
    case_runs: Mapping[int, Mapping[str, Any]],
    *,
    microbatch_id: Optional[str],
    archive_format: str,
    archived_at: str,
) -> dict[str, Any]:
    """Project an all-passed case into a TEAM-251 compatible canonical ``uuid_map`` entry."""
    batch_id = str(batch["id"])
    case_id = str(case_row["case_id"])
    terminal_stage = stages[-1]
    terminal_idx = len(stages) - 1
    terminal_node_id = str(terminal_stage["node_id"])
    terminal_run = case_runs[terminal_idx]

    local_case_idx = read_local_case_index(batch_id, case_id) or {}
    local_nodes_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(local_case_idx.get("nodes"), list):
        for n in local_case_idx["nodes"]:
            if isinstance(n, Mapping) and n.get("node_id"):
                nid = str(n["node_id"])
                prev = local_nodes_by_id.get(nid)
                if prev is None or int(n.get("attempt") or 0) >= int(prev.get("attempt") or 0):
                    local_nodes_by_id[nid] = dict(n)

    cross_node_meta: dict[str, Any] = {}
    workspace_obs: Optional[str] = None
    trajectory_obs: Optional[str] = None
    raw_trajectory_obs: Optional[str] = None
    qc_pipeline_summary: Optional[dict[str, Any]] = None
    artifact_node_id = terminal_node_id

    # Build per-stage cross-node metadata and pick best workspace/trajectory URIs (latest produce/passed first)
    node_records_ordered: list[tuple[int, str, dict[str, Any]]] = []
    for idx, st in enumerate(stages):
        nid = str(st["node_id"])
        rec = case_runs[idx]
        receipt = _json_loads(rec.get("receipt_json"), {})
        if not isinstance(receipt, Mapping):
            receipt = {}
        lmeta = local_nodes_by_id.get(nid, {})
        obs_uri = str(rec.get("obs_uri") or "").strip().rstrip("/")
        ws_uri = _resolve_stage_workspace_obs_uri(receipt, lmeta, obs_uri)
        traj_uri = _resolve_stage_trajectory_obs_uri(receipt, lmeta)
        raw_traj_uri = _resolve_stage_raw_trajectory_obs_uri(receipt, lmeta)
        qc_uri = _resolve_stage_qc_report_obs_uri(receipt, lmeta)
        stage_qc_summary = _resolve_stage_qc_pipeline_summary(receipt, lmeta)
        meta_item: dict[str, Any] = {
            "stage_index": idx,
            "attempt": int(rec.get("attempt") or 1),
            "traj_uuid": str(rec.get("traj_uuid") or ""),
            "obs_uri": obs_uri,
            "workspace_obs_uri": ws_uri,
            "trajectory_obs_uri": traj_uri,
            "qc_report_obs_uri": qc_uri,
            "qc_status": "pass",
            "execution_status": "succeeded",
            "execution_mode": str(rec.get("execution_mode") or st.get("execution_mode") or ""),
            "harness_type": str(st.get("harness_type") or ""),
            "queue_id": str(rec.get("queue_id") or st.get("queue_id") or ""),
            "sandbox_id": str(rec.get("sandbox_id") or ""),
            "updated_at": rec.get("finished_at") or rec.get("updated_at") or archived_at,
        }
        if raw_traj_uri:
            meta_item["raw_trajectory_obs_uri"] = raw_traj_uri
        if stage_qc_summary is not None:
            meta_item["qc_pipeline_summary"] = stage_qc_summary
        cross_node_meta[nid] = meta_item
        node_records_ordered.append((idx, nid, meta_item))

    # Prefer latest stage that actually produced a workspace/trajectory (walking backward from terminal)
    for _idx, nid, meta_item in reversed(node_records_ordered):
        mode = meta_item.get("execution_mode") or ""
        if workspace_obs is None and meta_item.get("workspace_obs_uri"):
            if mode != "verify_only":
                workspace_obs = meta_item["workspace_obs_uri"]
                artifact_node_id = nid
        if trajectory_obs is None and meta_item.get("trajectory_obs_uri"):
            trajectory_obs = meta_item["trajectory_obs_uri"]
        if raw_trajectory_obs is None and meta_item.get("raw_trajectory_obs_uri"):
            raw_trajectory_obs = meta_item["raw_trajectory_obs_uri"]
        if qc_pipeline_summary is None and isinstance(meta_item.get("qc_pipeline_summary"), Mapping):
            qc_pipeline_summary = dict(meta_item["qc_pipeline_summary"])

    if workspace_obs is None:
        term_meta = cross_node_meta[terminal_node_id]
        term_obs_fallback = str(terminal_run.get("obs_uri") or "").strip().rstrip("/")
        workspace_obs = (
            term_meta.get("workspace_obs_uri")
            or (f"{term_obs_fallback}/rollout/workspace" if term_obs_fallback else "")
        )

    input_spec = _json_loads(case_row.get("input_spec_json"), {})
    meta_dict = input_spec.get("metadata") if isinstance(input_spec.get("metadata"), Mapping) else {}
    source_case_id = str(meta_dict.get("source_case_id") or case_id)
    term_obs_uri = str(terminal_run.get("obs_uri") or "").strip().rstrip("/")

    entry: dict[str, Any] = {
        "schema_version": INDEX_SCHEMA_VERSION,
        "format": archive_format,
        "traj_uuid": str(terminal_run.get("traj_uuid") or ""),
        "workspace_obs": workspace_obs,
        "workspace_obs_uri": workspace_obs,
        "trajectory_obs_uri": trajectory_obs,
        "obs_uri": term_obs_uri,
        "case_root_obs_uri": str(case_row.get("case_obs_root") or "").rstrip("/"),
        "case_index_obs_uri": str(case_row.get("case_index_obs_uri") or ""),
        "run_id": batch_id,
        "batch_id": batch_id,
        "case_id": case_id,
        "source_case_id": source_case_id,
        "node_id": artifact_node_id,
        "terminal_node_id": terminal_node_id,
        "terminal_node_ids": [terminal_node_id],
        "attempt": int(terminal_run.get("attempt") or 1),
        "microbatch_id": microbatch_id,
        "qc_status": "pass",
        "final_status": "pass",
        "nodes": cross_node_meta,
        "archived_at": archived_at,
    }
    if raw_trajectory_obs:
        entry["raw_trajectory_obs_uri"] = raw_trajectory_obs
    if qc_pipeline_summary is not None:
        entry["qc_pipeline_summary"] = qc_pipeline_summary
    return entry


_LOCAL_TRAJ_FALLBACK_RELPATHS = (
    "rollout/verified_trajectory.jsonl",
    "rollout/trajectory.jsonl",
    "rollout/trajectory.json",
    "trajectory.jsonl",
    "trajectory.json",
)


def _safe_rel_under_dir(base_dir: Path, rel_path: str) -> Optional[Path]:
    """Resolve ``rel_path`` strictly inside ``base_dir`` (Fail-Closed against traversal & symlinks)."""
    raw = str(rel_path or "").strip()
    if not raw or raw.startswith("/") or "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None
    parts = raw.split("/")
    if any(not p or p in {".", ".."} for p in parts):
        return None
    root = base_dir.resolve()
    cand = (root / Path(*parts)).resolve()
    if not cand.is_relative_to(root):
        return None
    if cand.is_symlink() or not cand.is_file():
        return None
    return cand


def _find_local_trajectory_file(
    batch: Mapping[str, Any],
    stages: Sequence[Mapping[str, Any]],
    case_id: str,
    case_runs: Mapping[int, Mapping[str, Any]],
    trajectory_obs_uri: Optional[str],
) -> Optional[Path]:
    """Locate a case's final trajectory inside the local ``obs_mirror`` cache (traversal-safe)."""
    batch_id = str(batch["id"])
    mirror_root = chain_local_mirror_root(batch_id).resolve()

    if trajectory_obs_uri:
        norm_uri = trajectory_obs_uri.strip().rstrip("/")
        # 1) Match against per-stage OBS prefix -> obs_mirror/tasks/<case_id>/<node_id>/attempt-<NNN>/<rel>
        for idx in range(len(stages) - 1, -1, -1):
            st = stages[idx]
            rec = case_runs.get(idx)
            if not rec:
                continue
            stage_obs = str(rec.get("obs_uri") or "").strip().rstrip("/")
            if stage_obs and norm_uri.startswith(stage_obs + "/"):
                rel = norm_uri[len(stage_obs) + 1 :]
                stage_dir = mirror_root / "tasks" / case_id / str(st["node_id"]) / format_attempt_dir(int(rec.get("attempt") or 1))
                found = _safe_rel_under_dir(stage_dir, rel)
                if found is not None:
                    return found
        # 2) Match against batch obs_root prefix -> obs_mirror/<rel>
        batch_obs_root = str(batch.get("obs_root") or "").strip().rstrip("/")
        if batch_obs_root and norm_uri.startswith(batch_obs_root + "/"):
            rel = norm_uri[len(batch_obs_root) + 1 :]
            found = _safe_rel_under_dir(mirror_root, rel)
            if found is not None:
                return found
        # Do NOT silently downgrade an explicit verified_trajectory URI to an unrelated raw local file.
        return None

    # Only when receipt declared no trajectory_obs_uri at all: scan local stage mirror in priority order
    for idx in range(len(stages) - 1, -1, -1):
        st = stages[idx]
        rec = case_runs.get(idx)
        if not rec:
            continue
        stage_dir = mirror_root / "tasks" / case_id / str(st["node_id"]) / format_attempt_dir(int(rec.get("attempt") or 1))
        for rel in _LOCAL_TRAJ_FALLBACK_RELPATHS:
            found = _safe_rel_under_dir(stage_dir, rel)
            if found is not None:
                return found
    return None


def _parse_trajectory_file(
    path: Path,
    *,
    case_id: str,
    source_uri: str,
) -> list[dict[str, Any]]:
    """Parse training trajectory file supporting both ``.jsonl`` and legacy single-object ``.json``.

    Strictly splits JSONL lines on ``\\n`` (never ``str.splitlines()``) so legal Unicode line
    separators (``U+2028``, ``U+2029``, ``U+0085``) inside JSON string values never break parsing.
    """
    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        records: list[dict[str, Any]] = []
        has_any_text = False
        try:
            for lineno, raw_line in _iter_jsonl_lines(path):
                s = raw_line.strip()
                if not s:
                    continue
                has_any_text = True
                try:
                    obj = json.loads(s)
                except ValueError as exc:
                    raise ArchiveTrajectoryError(
                        f"单题 {case_id} JSONL 轨迹第 {lineno} 行 JSON 损坏 ({source_uri or path.name}): {exc}",
                        error_code="ARCHIVE_TRAJECTORY_CORRUPT",
                        case_id=case_id,
                        uri=source_uri,
                    ) from exc
                if not isinstance(obj, dict):
                    raise ArchiveTrajectoryError(
                        f"单题 {case_id} JSONL 轨迹第 {lineno} 行必须为 JSON 对象 ({source_uri or path.name})",
                        error_code="ARCHIVE_TRAJECTORY_CORRUPT",
                        case_id=case_id,
                        uri=source_uri,
                    )
                records.append(obj)
        except (OSError, UnicodeDecodeError) as exc:
            raise ArchiveTrajectoryError(
                f"单题 {case_id} 轨迹文件不可读 ({source_uri or path.name}): {exc}",
                error_code="ARCHIVE_TRAJECTORY_CORRUPT",
                case_id=case_id,
                uri=source_uri,
            ) from exc
        if not has_any_text:
            raise ArchiveTrajectoryError(
                f"单题 {case_id} 轨迹文件为空 ({source_uri or path.name})",
                error_code="ARCHIVE_TRAJECTORY_EMPTY",
                case_id=case_id,
                uri=source_uri,
            )
        if not records:
            raise ArchiveTrajectoryError(
                f"单题 {case_id} JSONL 轨迹无有效记录 ({source_uri or path.name})",
                error_code="ARCHIVE_TRAJECTORY_EMPTY",
                case_id=case_id,
                uri=source_uri,
            )
        return records

    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ArchiveTrajectoryError(
            f"单题 {case_id} 轨迹文件不可读 ({source_uri or path.name}): {exc}",
            error_code="ARCHIVE_TRAJECTORY_CORRUPT",
            case_id=case_id,
            uri=source_uri,
        ) from exc

    stripped = raw_text.strip()
    if not stripped:
        raise ArchiveTrajectoryError(
            f"单题 {case_id} 轨迹文件为空 ({source_uri or path.name})",
            error_code="ARCHIVE_TRAJECTORY_EMPTY",
            case_id=case_id,
            uri=source_uri,
        )

    # Legacy single-object .json (or JSON list of objects, or JSONL stored under .json suffix)
    try:
        parsed = json.loads(stripped)
    except ValueError as json_exc:
        # Fallback: check if file is valid multi-line JSONL stored with .json suffix (strictly \n-delimited)
        records = []
        for lineno, raw_line in enumerate(raw_text.split("\n"), start=1):
            s = raw_line.rstrip("\r").strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError:
                raise ArchiveTrajectoryError(
                    f"单题 {case_id} 轨迹 JSON 损坏 ({source_uri or path.name}): {json_exc}",
                    error_code="ARCHIVE_TRAJECTORY_CORRUPT",
                    case_id=case_id,
                    uri=source_uri,
                ) from json_exc
            if not isinstance(obj, dict):
                raise ArchiveTrajectoryError(
                    f"单题 {case_id} 轨迹第 {lineno} 行必须为 JSON 对象 ({source_uri or path.name})",
                    error_code="ARCHIVE_TRAJECTORY_CORRUPT",
                    case_id=case_id,
                    uri=source_uri,
                )
            records.append(obj)
        if not records:
            raise ArchiveTrajectoryError(
                f"单题 {case_id} 轨迹无有效记录 ({source_uri or path.name})",
                error_code="ARCHIVE_TRAJECTORY_EMPTY",
                case_id=case_id,
                uri=source_uri,
            )
        return records

    if isinstance(parsed, dict):
        if not parsed:
            raise ArchiveTrajectoryError(
                f"单题 {case_id} 轨迹 JSON 对象为空 ({source_uri or path.name})",
                error_code="ARCHIVE_TRAJECTORY_EMPTY",
                case_id=case_id,
                uri=source_uri,
            )
        return [parsed]
    if isinstance(parsed, list):
        if not parsed or not all(isinstance(item, dict) for item in parsed):
            raise ArchiveTrajectoryError(
                f"单题 {case_id} 轨迹 JSON 数组为空或包含非对象元素 ({source_uri or path.name})",
                error_code="ARCHIVE_TRAJECTORY_CORRUPT",
                case_id=case_id,
                uri=source_uri,
            )
        return list(parsed)
    raise ArchiveTrajectoryError(
        f"单题 {case_id} 轨迹 JSON 根节点类型非法 ({type(parsed).__name__})",
        error_code="ARCHIVE_TRAJECTORY_CORRUPT",
        case_id=case_id,
        uri=source_uri,
    )


def _align_trajectory_records(
    raw_records: Sequence[Mapping[str, Any]],
    entry: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Preserve all training trajectory fields intact while aligning ``traj_uuid`` with ``uuid_map``."""
    traj_uuid = str(entry["traj_uuid"])
    run_id = str(entry["run_id"])
    batch_id = str(entry.get("batch_id") or run_id)
    case_id = str(entry["case_id"])
    terminal_node_id = str(entry.get("terminal_node_id") or entry.get("node_id") or "")
    attempt = int(entry.get("attempt") or 1)
    workspace_obs = str(entry.get("workspace_obs") or "")
    total_segs = len(raw_records)

    aligned: list[dict[str, Any]] = []
    for seg_idx, raw in enumerate(raw_records):
        rec = dict(raw)
        raw_meta = rec.get("meta_info")
        meta_info = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        raw_unique = meta_info.get("unique_info")
        unique_info = dict(raw_unique) if isinstance(raw_unique, Mapping) else {}

        # Preserve any pre-existing source traj_uuid before aligning to canonical archive traj_uuid
        old_top_uuid = rec.get("traj_uuid")
        if isinstance(old_top_uuid, str) and old_top_uuid.strip() and old_top_uuid.strip() != traj_uuid:
            unique_info.setdefault("source_traj_uuid", old_top_uuid.strip())
        old_u_uuid = unique_info.get("traj_uuid")
        if isinstance(old_u_uuid, str) and old_u_uuid.strip() and old_u_uuid.strip() != traj_uuid:
            unique_info.setdefault("source_traj_uuid", old_u_uuid.strip())

        rec["traj_uuid"] = traj_uuid
        unique_info["traj_uuid"] = traj_uuid
        if not (isinstance(unique_info.get("uuid"), str) and str(unique_info["uuid"]).strip()):
            unique_info["uuid"] = traj_uuid
        unique_info["run_id"] = run_id
        unique_info["batch_id"] = batch_id
        unique_info["case_id"] = case_id
        unique_info["terminal_node_id"] = terminal_node_id
        unique_info["attempt"] = attempt
        if workspace_obs:
            unique_info.setdefault("workspace_obs", workspace_obs)
        if total_segs > 1:
            unique_info.setdefault("segment_index", seg_idx)
            unique_info.setdefault("segment_count", total_segs)

        meta_info["unique_info"] = unique_info
        rec["meta_info"] = meta_info
        aligned.append(rec)
    return aligned


def _load_case_trajectory_records(
    batch: Mapping[str, Any],
    stages: Sequence[Mapping[str, Any]],
    case_runs: Mapping[int, Mapping[str, Any]],
    entry: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Load & validate final training trajectory for a passed case (local mirror -> OBS -> Fail-Closed)."""
    case_id = str(entry["case_id"])
    traj_uri = _clean_obs_uri_value(entry.get("trajectory_obs_uri"))
    if entry.get("trajectory_obs_uri") not in (None, "") and traj_uri is None:
        raise ArchiveTrajectoryError(
            f"单题 {case_id} 的 trajectory_obs_uri 格式非法: {entry.get('trajectory_obs_uri')!r}",
            error_code="ARCHIVE_TRAJECTORY_URI_INVALID",
            case_id=case_id,
            uri=str(entry.get("trajectory_obs_uri") or ""),
        )

    if traj_uri:
        try:
            traj_uri = validate_obs_uri(traj_uri, field="trajectory_obs_uri", allow_bucket_root=False)
        except Exception as exc:
            raise ArchiveTrajectoryError(
                f"单题 {case_id} 的 trajectory_obs_uri 校验失败 ({traj_uri!r}): {sanitize_secret_text(str(exc))}",
                error_code="ARCHIVE_TRAJECTORY_URI_INVALID",
                case_id=case_id,
                uri=traj_uri,
            ) from exc

    local_path = _find_local_trajectory_file(batch, stages, case_id, case_runs, traj_uri)
    if local_path is not None:
        raw_records = _parse_trajectory_file(local_path, case_id=case_id, source_uri=traj_uri or str(local_path))
        return _align_trajectory_records(raw_records, entry)

    if not traj_uri:
        raise ArchiveTrajectoryError(
            f"单题 {case_id} 缺少 trajectory_obs_uri 且本地镜像无可用轨迹文件（Fail-Closed）",
            error_code="ARCHIVE_TRAJECTORY_URI_MISSING",
            case_id=case_id,
        )

    # Pull from OBS into an isolated temporary directory and parse immediately
    filename = Path(urlsplit(traj_uri).path).name or "trajectory.jsonl"
    safe_name = sanitize_path_segment(filename, label="trajectory_filename", allow_sanitize=True)
    with tempfile.TemporaryDirectory(prefix="hive_chain_arch_dl_") as tmp_dir:
        dest_file = Path(tmp_dir) / safe_name
        try:
            downloaded = get_obs_downloader()(traj_uri, dest_file)
        except ArchiveTrajectoryError as exc:
            if not exc.case_id:
                raise ArchiveTrajectoryError(
                    f"单题 {case_id} 拉取轨迹失败: {exc}",
                    error_code=exc.error_code,
                    case_id=case_id,
                    uri=exc.uri or traj_uri,
                ) from exc
            raise
        except Exception as exc:
            raise ArchiveTrajectoryError(
                f"单题 {case_id} 拉取轨迹异常 ({traj_uri}): {redact_obs_text(str(exc))}",
                error_code="ARCHIVE_OBS_DOWNLOAD_FAILED",
                case_id=case_id,
                uri=traj_uri,
            ) from exc
        raw_records = _parse_trajectory_file(Path(downloaded), case_id=case_id, source_uri=traj_uri)
        return _align_trajectory_records(raw_records, entry)


def _trajectory_record_dedup_key(
    rec: Mapping[str, Any],
    entry_by_uuid: Mapping[str, Mapping[str, Any]],
) -> Optional[tuple[str, str, str]]:
    meta = rec.get("meta_info") if isinstance(rec.get("meta_info"), Mapping) else {}
    uinfo = meta.get("unique_info") if isinstance(meta.get("unique_info"), Mapping) else {}
    traj_uuid = str(rec.get("traj_uuid") or uinfo.get("traj_uuid") or uinfo.get("uuid") or "").strip()
    run_id = str(uinfo.get("run_id") or uinfo.get("batch_id") or "").strip()
    case_id = str(uinfo.get("case_id") or rec.get("case_id") or "").strip()
    if run_id and case_id and traj_uuid:
        return (run_id, case_id, traj_uuid)
    if traj_uuid and traj_uuid in entry_by_uuid:
        ref = entry_by_uuid[traj_uuid]
        return _dedup_key(ref)
    return None


def _parse_archive_jsonl(
    path: Path,
    existing_entries: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    """Stream-read existing target ``archive.jsonl`` indexed by ``(run_id, case_id, traj_uuid)``.

    Strictly splits on ``\\n`` (immune to ``U+2028``/``U+2029``/``U+0085`` inside JSON strings)
    and fails closed with actionable recovery guidance on genuinely truncated/corrupted lines so
    existing valid trajectories are never silently dropped.
    """
    if not path.is_file():
        return {}
    entry_by_uuid = {str(e["traj_uuid"]): e for e in existing_entries if e.get("traj_uuid")}
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    valid_lines = 0
    try:
        for lineno, raw_line in _iter_jsonl_lines(path):
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise ArchiveTrajectoryError(
                    f"已有归档成品轨迹文件第 {lineno} 行 JSON 损坏 ({path.name}, 已校验有效行 {valid_lines} 条): {exc}。"
                    f"为保护已有有效轨迹，系统已中止覆写；请检查修复 {path.name} 或指定新的归档目标路径",
                    error_code="ARCHIVE_EXISTING_JSONL_CORRUPT",
                    uri=str(path),
                ) from exc
            if not isinstance(row, dict):
                raise ArchiveTrajectoryError(
                    f"已有归档成品轨迹文件第 {lineno} 行必须为 JSON 对象 ({path.name}, 已校验有效行 {valid_lines} 条)。"
                    f"为保护已有有效轨迹，系统已中止覆写；请检查修复 {path.name} 或指定新的归档目标路径",
                    error_code="ARCHIVE_EXISTING_JSONL_CORRUPT",
                    uri=str(path),
                )
            valid_lines += 1
            dkey = _trajectory_record_dedup_key(row, entry_by_uuid)
            if dkey is not None:
                grouped.setdefault(dkey, []).append(row)
    except (OSError, UnicodeDecodeError) as exc:
        raise ArchiveTrajectoryError(
            f"已有归档成品轨迹文件不可读 ({path.name}): {exc}",
            error_code="ARCHIVE_EXISTING_JSONL_CORRUPT",
            uri=str(path),
        ) from exc
    return grouped


def _find_unarchived_passed_cases(
    conn,
    batch_id: str,
    normalized_target_key: str,
    stages: Sequence[Mapping[str, Any]],
    eligible_cases: Sequence[Mapping[str, Any]],
    latest_runs: Mapping[str, Mapping[int, Mapping[str, Any]]],
) -> tuple[list[str], set[str]]:
    """Compare eligible all-passed cases against ``chain_archive_entries`` for this target."""
    if not stages or not eligible_cases:
        return [], set()
    term_idx = len(stages) - 1
    term_node_id = str(stages[-1]["node_id"])
    rows = conn.execute(
        "SELECT case_id, traj_uuid, terminal_attempt FROM chain_archive_entries "
        "WHERE batch_id = ? AND normalized_target_key = ? AND terminal_node_id = ?",
        (batch_id, normalized_target_key, term_node_id),
    ).fetchall()
    archived_by_case = {str(r["case_id"]): (str(r["traj_uuid"]), int(r["terminal_attempt"] or 0)) for r in rows}

    unarchived: list[str] = []
    up_to_date_archived: set[str] = set()
    for case in eligible_cases:
        cid = str(case["case_id"])
        t_run = latest_runs.get(cid, {}).get(term_idx)
        if not t_run:
            continue
        cur_uuid = str(t_run.get("traj_uuid") or "")
        cur_att = int(t_run.get("attempt") or 1)
        prev = archived_by_case.get(cid)
        if prev is not None and prev[0] == cur_uuid and prev[1] >= cur_att:
            up_to_date_archived.add(cid)
        else:
            unarchived.append(cid)
    return unarchived, up_to_date_archived


def _compute_duration_ms(started_at: Any, finished_at: Any) -> Optional[int]:
    if not started_at:
        return None
    try:
        start_dt = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        if finished_at:
            end_dt = datetime.fromisoformat(str(finished_at).replace("Z", "+00:00"))
        else:
            end_dt = datetime.now(timezone.utc)
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        return max(0, int((end_dt - start_dt).total_seconds() * 1000))
    except (ValueError, TypeError):
        return None


def _make_progress_snapshot(
    *,
    archive_run_id: str,
    status: str,
    phase: str,
    percent: int,
    processed_cases: int = 0,
    total_cases: int = 0,
    written_files: int = 0,
    total_files: int = 7,
    uploaded_files: int = 0,
    total_upload_files: int = 7,
    current_case_id: str = "",
    current_file: str = "",
    message: str = "",
    started_at: Optional[str] = None,
    updated_at: Optional[str] = None,
    elapsed_ms: int = 0,
) -> dict[str, Any]:
    clamped_pct = max(0, min(100, int(percent)))
    return {
        "archive_run_id": archive_run_id,
        "status": status,
        "phase": phase,
        "phase_label": _ARCHIVE_PHASE_LABELS.get(phase, phase),
        "percent": clamped_pct,
        "processed_cases": max(0, int(processed_cases)),
        "total_cases": max(0, int(total_cases)),
        "written_files": max(0, int(written_files)),
        "total_files": max(0, int(total_files)),
        "uploaded_files": max(0, int(uploaded_files)),
        "total_upload_files": max(0, int(total_upload_files)),
        "current_case_id": str(current_case_id or ""),
        "current_file": str(current_file or ""),
        "message": str(message or _ARCHIVE_PHASE_LABELS.get(phase, "")),
        "started_at": started_at,
        "updated_at": updated_at or _utc_now(),
        "elapsed_ms": max(0, int(elapsed_ms)),
    }


def _get_live_archive_state(batch_id: str) -> tuple[bool, str, Optional[dict[str, Any]]]:
    """Return ``(is_active, active_run_id, live_progress_copy)`` from in-memory registry."""
    with _ACTIVE_ARCHIVE_GUARD:
        active_meta = _ACTIVE_ARCHIVE_RUNS.get(batch_id)
        is_active = (batch_id in _ACTIVE_ARCHIVE_BATCHES) or (active_meta is not None)
        active_run_id = str((active_meta or {}).get("run_id") or "")
        raw_prog = _ACTIVE_ARCHIVE_PROGRESS.get(batch_id)
        prog = dict(raw_prog) if isinstance(raw_prog, Mapping) else None
        started_mono = (active_meta or {}).get("started_mono")
    if prog is not None and is_active and isinstance(started_mono, (int, float)):
        prog["elapsed_ms"] = max(0, int((time.monotonic() - started_mono) * 1000))
    return is_active, active_run_id, prog


def _resolve_progress_for_response(
    batch_id: str,
    *,
    is_running: bool,
    last_run: Optional[Mapping[str, Any]],
    eligible_count: int,
    archived_count: int,
) -> tuple[str, dict[str, Any]]:
    is_active, active_run_id, live_prog = _get_live_archive_state(batch_id)
    if is_active and live_prog is not None:
        return active_run_id or str(live_prog.get("archive_run_id") or ""), live_prog

    last_details = _json_loads((last_run or {}).get("details_json"), {}) if last_run else {}
    if not isinstance(last_details, Mapping):
        last_details = {}
    persisted_prog = (
        dict(last_run.get("progress"))
        if (last_run and isinstance(last_run.get("progress"), Mapping) and last_run.get("progress"))
        else (
            dict(last_details.get("progress"))
            if isinstance(last_details.get("progress"), Mapping) and last_details.get("progress")
            else None
        )
    )
    run_id = active_run_id or str((last_run or {}).get("id") or "")
    if is_running:
        if persisted_prog:
            persisted_prog["status"] = "running"
            dur = _compute_duration_ms((last_run or {}).get("started_at"), None)
            if dur is not None:
                persisted_prog["elapsed_ms"] = dur
            return run_id, persisted_prog
        return run_id, _make_progress_snapshot(
            archive_run_id=run_id,
            status="running",
            phase="queued",
            percent=5,
            total_cases=eligible_count,
            message="归档任务正在后台执行中…",
            started_at=(last_run or {}).get("started_at"),
            elapsed_ms=_compute_duration_ms((last_run or {}).get("started_at"), None) or 0,
        )

    if last_run and str(last_run.get("status") or "") == "completed":
        if persisted_prog:
            persisted_prog["status"] = "completed"
            persisted_prog["phase"] = "completed"
            persisted_prog["phase_label"] = _ARCHIVE_PHASE_LABELS["completed"]
            persisted_prog["percent"] = 100
            return "", persisted_prog
        return "", _make_progress_snapshot(
            archive_run_id=str(last_run.get("id") or ""),
            status="completed",
            phase="completed",
            percent=100,
            processed_cases=int(last_run.get("candidate_count") or archived_count),
            total_cases=int(last_run.get("eligible_count") or eligible_count),
            written_files=7,
            total_files=7,
            uploaded_files=7 if last_run.get("obs_uploaded") else 0,
            total_upload_files=7,
            message="归档已完成",
            started_at=last_run.get("started_at"),
            updated_at=last_run.get("finished_at"),
            elapsed_ms=_compute_duration_ms(last_run.get("started_at"), last_run.get("finished_at")) or 0,
        )

    if last_run and str(last_run.get("status") or "") == "failed":
        if persisted_prog:
            persisted_prog["status"] = "failed"
            persisted_prog["phase"] = "failed"
            persisted_prog["phase_label"] = _ARCHIVE_PHASE_LABELS["failed"]
            return "", persisted_prog
        return "", _make_progress_snapshot(
            archive_run_id=str(last_run.get("id") or ""),
            status="failed",
            phase="failed",
            percent=0,
            total_cases=int(last_run.get("eligible_count") or eligible_count),
            message=str(last_run.get("error_message") or "归档失败"),
            started_at=last_run.get("started_at"),
            updated_at=last_run.get("finished_at"),
            elapsed_ms=_compute_duration_ms(last_run.get("started_at"), last_run.get("finished_at")) or 0,
        )

    return "", _make_progress_snapshot(
        archive_run_id="",
        status="idle",
        phase="idle",
        percent=100 if (eligible_count > 0 and archived_count >= eligible_count) else 0,
        processed_cases=archived_count,
        total_cases=eligible_count,
        written_files=0,
        total_files=7,
        uploaded_files=0,
        total_upload_files=7,
        message="尚未执行归档" if archived_count == 0 else f"已归档 {archived_count}/{eligible_count}",
    )


class _ArchiveProgressTracker:
    """Thread-safe live progress publisher (instant in-memory reads + throttled DB persistence)."""

    def __init__(
        self,
        *,
        batch_id: str,
        run_id: str,
        started_at: str,
        started_mono: float,
    ) -> None:
        self.batch_id = batch_id
        self.run_id = run_id
        self.started_at = started_at
        self.started_mono = started_mono
        self._last_persist_mono = 0.0
        self._last_phase = ""
        self._state: dict[str, Any] = _make_progress_snapshot(
            archive_run_id=run_id,
            status="running",
            phase="queued",
            percent=2,
            message="归档任务已创建，正在准备执行…",
            started_at=started_at,
            elapsed_ms=0,
        )

    @property
    def snapshot(self) -> dict[str, Any]:
        snap = dict(self._state)
        snap["elapsed_ms"] = max(0, int((time.monotonic() - self.started_mono) * 1000))
        return snap

    def update(
        self,
        phase: str,
        *,
        status: str = "running",
        percent: Optional[int] = None,
        processed_cases: Optional[int] = None,
        total_cases: Optional[int] = None,
        written_files: Optional[int] = None,
        total_files: Optional[int] = None,
        uploaded_files: Optional[int] = None,
        total_upload_files: Optional[int] = None,
        current_case_id: Optional[str] = None,
        current_file: Optional[str] = None,
        message: Optional[str] = None,
        force_persist: bool = False,
    ) -> dict[str, Any]:
        now_mono = time.monotonic()
        elapsed_ms = max(0, int((now_mono - self.started_mono) * 1000))
        self._state = _make_progress_snapshot(
            archive_run_id=self.run_id,
            status=status,
            phase=phase,
            percent=self._state["percent"] if percent is None else percent,
            processed_cases=self._state["processed_cases"] if processed_cases is None else processed_cases,
            total_cases=self._state["total_cases"] if total_cases is None else total_cases,
            written_files=self._state["written_files"] if written_files is None else written_files,
            total_files=self._state["total_files"] if total_files is None else total_files,
            uploaded_files=self._state["uploaded_files"] if uploaded_files is None else uploaded_files,
            total_upload_files=self._state["total_upload_files"] if total_upload_files is None else total_upload_files,
            current_case_id=self._state["current_case_id"] if current_case_id is None else current_case_id,
            current_file=self._state["current_file"] if current_file is None else current_file,
            message=message if message is not None else _ARCHIVE_PHASE_LABELS.get(phase, phase),
            started_at=self.started_at,
            updated_at=_utc_now(),
            elapsed_ms=elapsed_ms,
        )
        snap = dict(self._state)
        with _ACTIVE_ARCHIVE_GUARD:
            active_meta = _ACTIVE_ARCHIVE_RUNS.get(self.batch_id)
            if active_meta is None or active_meta.get("run_id") == self.run_id:
                _ACTIVE_ARCHIVE_PROGRESS[self.batch_id] = snap

        phase_changed = phase != self._last_phase
        if force_persist or phase_changed or (now_mono - self._last_persist_mono >= 0.8):
            self._last_phase = phase
            self._last_persist_mono = now_mono
            if status == "running":
                self._persist_running_progress(snap)
        return snap

    def _persist_running_progress(self, snap: dict[str, Any]) -> None:
        try:
            with get_connection() as conn:
                conn.execute(
                    "UPDATE chain_archive_runs SET details_json = ? WHERE id = ? AND status = 'running'",
                    (json.dumps({"progress": snap}, ensure_ascii=False), self.run_id),
                )
        except Exception:
            # Progress persistence is best-effort and must never abort archiving on transient SQLite lock
            pass


def _serialize_archive_run_row(row: Mapping[str, Any]) -> dict[str, Any]:
    details = _json_loads(row.get("details_json"), {})
    if not isinstance(details, dict):
        details = {}
    run_lines = int(row.get("run_jsonl_lines") or details.get("run_jsonl_lines") or 0)
    run_bytes = int(row.get("run_jsonl_bytes") or details.get("run_jsonl_bytes") or 0)
    arch_lines = int(row.get("archive_jsonl_lines") or details.get("archive_jsonl_lines") or 0)
    arch_bytes = int(row.get("archive_jsonl_bytes") or details.get("archive_jsonl_bytes") or 0)
    progress = details.get("progress") if isinstance(details.get("progress"), dict) else {}
    duration_ms = _compute_duration_ms(row.get("started_at"), row.get("finished_at"))
    return {
        "id": row["id"],
        "batch_id": row["batch_id"],
        "trigger_source": row.get("trigger_source") or "manual",
        "mode": row.get("mode") or "incremental",
        "target_obs_path": row.get("target_obs_path") or "",
        "target_source": row.get("target_source") or "batch_config",
        "status": row.get("status") or "idle",
        "eligible_count": int(row.get("eligible_count") or 0),
        "candidate_count": int(row.get("candidate_count") or 0),
        "added_count": int(row.get("added_count") or 0),
        "updated_count": int(row.get("updated_count") or 0),
        "skipped_duplicates": int(row.get("skipped_duplicates") or 0),
        "excluded_count": int(row.get("excluded_count") or 0),
        "failed_count": int(row.get("failed_count") or 0),
        "obs_uploaded": bool(row.get("obs_uploaded")),
        "obs_upload_status": row.get("obs_upload_status") or "",
        "local_dir": row.get("local_dir") or "",
        "uuid_map_jsonl_path": row.get("uuid_map_jsonl_path") or "",
        "uuid_map_json_path": row.get("uuid_map_json_path") or "",
        "archive_index_path": row.get("archive_index_path") or "",
        "archive_jsonl_path": row.get("archive_jsonl_path") or "",
        "run_jsonl_path": row.get("run_jsonl_path") or "",
        "archive_jsonl_obs_uri": row.get("archive_jsonl_obs_uri") or details.get("archive_jsonl_obs_uri") or "",
        "run_jsonl_obs_uri": row.get("run_jsonl_obs_uri") or details.get("run_jsonl_obs_uri") or "",
        "run_jsonl_lines": run_lines,
        "run_jsonl_bytes": run_bytes,
        "archive_jsonl_lines": arch_lines,
        "archive_jsonl_bytes": arch_bytes,
        "trajectory_lines": run_lines,
        "trajectory_bytes": run_bytes,
        "error_code": str(details.get("error_code") or ""),
        "error_message": row.get("error_message") or "",
        "progress": progress,
        "duration_ms": duration_ms,
        "details": details,
        "triggered_by": row.get("triggered_by") or "",
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
    }


def _compute_archive_status_label(
    *,
    is_running: bool,
    last_run: Optional[Mapping[str, Any]],
    eligible_count: int,
    archived_count: int,
    pending_count: int,
    has_in_flight_cases: bool,
) -> str:
    if is_running:
        return "running"
    if last_run and str(last_run.get("status") or "") == "failed":
        return "failed"
    if archived_count > 0:
        if pending_count > 0 or has_in_flight_cases:
            return "partial"
        return "completed"
    if last_run and str(last_run.get("status") or "") == "completed":
        if pending_count > 0:
            return "partial"
        return "completed" if not has_in_flight_cases else "partial"
    return "idle"


def compute_chain_archive_summary(
    conn,
    batch: Mapping[str, Any],
    *,
    target_obs_path: Any = None,
    allowed_prefixes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Compute lightweight archive summary for batch list/detail responses (zero disk/OBS I/O)."""
    batch_id = str(batch["id"])
    cfg = _extract_batch_archive_config(batch)
    state = _json_loads(batch.get("archive_state_json"), {})
    if not isinstance(state, Mapping):
        state = {}

    stages = [
        dict(r)
        for r in conn.execute(
            "SELECT stage_index, node_id FROM chain_stages WHERE batch_id = ? ORDER BY stage_index ASC",
            (batch_id,),
        ).fetchall()
    ]
    has_in_flight_cases = (
        conn.execute(
            "SELECT 1 FROM chain_cases WHERE batch_id = ? AND status IN ('pending', 'running') LIMIT 1",
            (batch_id,),
        ).fetchone()
        is not None
    )
    # Only completed+pass cases can ever be archive-eligible; avoid scanning 10k-100k pending/running
    # cases and heavy logs_text/receipt_json blobs on every batch list/detail poll.
    passed_cases = [
        dict(r)
        for r in conn.execute(
            "SELECT case_id, status, final_verdict FROM chain_cases "
            "WHERE batch_id = ? AND status = 'completed' AND final_verdict = 'pass' "
            "ORDER BY case_index ASC",
            (batch_id,),
        ).fetchall()
    ]
    latest_runs: dict[str, dict[int, dict[str, Any]]] = {}
    if stages and passed_cases:
        run_rows = conn.execute(
            """SELECT case_id, stage_index, attempt, status, verdict, traj_uuid
               FROM (
                   SELECT r.case_id, r.stage_index, r.attempt, r.status, r.verdict, r.traj_uuid,
                          ROW_NUMBER() OVER (
                              PARTITION BY r.case_id, r.stage_index
                              ORDER BY r.attempt DESC, r.id DESC
                          ) AS rn
                   FROM chain_case_stage_runs r
                   INNER JOIN chain_cases c
                           ON c.batch_id = r.batch_id AND c.case_id = r.case_id
                   WHERE r.batch_id = ? AND c.status = 'completed' AND c.final_verdict = 'pass'
               )
               WHERE rn = 1""",
            (batch_id,),
        ).fetchall()
        for r in run_rows:
            d = dict(r)
            latest_runs.setdefault(d["case_id"], {})[int(d["stage_index"])] = d

    eligible_cases, _excluded = evaluate_batch_cases_eligibility(stages, passed_cases, latest_runs)

    try:
        resolved = resolve_effective_archive_target(
            batch,
            request_target=target_obs_path,
            allowed_prefixes=allowed_prefixes,
            prefer_last_override=True,
        )
        eff_target = resolved.target_obs_path
        target_source = resolved.source
        lock_key = resolved.bucket_lock_key
        artifacts = resolved.artifact_paths(batch_id)
    except ChainValidationError:
        eff_target = str(cfg.get("target_obs_path") or state.get("last_target_obs_path") or "")
        target_source = "batch_config" if cfg.get("target_obs_path") else "global_default"
        lock_key = eff_target
        artifacts = {}

    unarchived_ids, archived_set = _find_unarchived_passed_cases(
        conn, batch_id, lock_key, stages, eligible_cases, latest_runs
    )
    eligible_count = len(eligible_cases)
    archived_count = len(archived_set)
    pending_count = len(unarchived_ids)

    last_run_row = conn.execute(
        "SELECT * FROM chain_archive_runs WHERE batch_id = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
        (batch_id,),
    ).fetchone()
    last_run = dict(last_run_row) if last_run_row else None

    is_active, _active_run_id, _ = _get_live_archive_state(batch_id)
    is_running = is_active or bool(last_run and str(last_run.get("status") or "") == "running")

    status = _compute_archive_status_label(
        is_running=is_running,
        last_run=last_run,
        eligible_count=eligible_count,
        archived_count=archived_count,
        pending_count=pending_count,
        has_in_flight_cases=has_in_flight_cases,
    )
    active_run_id, progress = _resolve_progress_for_response(
        batch_id,
        is_running=is_running,
        last_run=last_run,
        eligible_count=eligible_count,
        archived_count=archived_count,
    )
    failed_count = (
        int(last_run.get("failed_count") or 0)
        if (last_run and str(last_run.get("status") or "") == "failed")
        else 0
    )
    last_error = (
        str(last_run.get("error_message") or "")
        if (last_run and str(last_run.get("status") or "") == "failed")
        else ""
    )

    last_completed_details = (
        _json_loads((last_run or {}).get("details_json"), {})
        if (last_run and str(last_run.get("status") or "") == "completed")
        else {}
    )
    if not isinstance(last_completed_details, dict):
        last_completed_details = {}
    run_jsonl_lines = int(
        (last_run.get("run_jsonl_lines") if (last_run and str(last_run.get("status") or "") == "completed") else None)
        or last_completed_details.get("run_jsonl_lines")
        or state.get("last_run_jsonl_lines")
        or 0
    )
    run_jsonl_bytes = int(
        (last_run.get("run_jsonl_bytes") if (last_run and str(last_run.get("status") or "") == "completed") else None)
        or last_completed_details.get("run_jsonl_bytes")
        or state.get("last_run_jsonl_bytes")
        or 0
    )
    archive_jsonl_lines = int(
        (last_run.get("archive_jsonl_lines") if (last_run and str(last_run.get("status") or "") == "completed") else None)
        or last_completed_details.get("archive_jsonl_lines")
        or state.get("last_archive_jsonl_lines")
        or 0
    )
    archive_jsonl_bytes = int(
        (last_run.get("archive_jsonl_bytes") if (last_run and str(last_run.get("status") or "") == "completed") else None)
        or last_completed_details.get("archive_jsonl_bytes")
        or state.get("last_archive_jsonl_bytes")
        or 0
    )

    return {
        "enabled": bool(cfg["enabled"]),
        "mode": cfg["mode"],
        "status": status,
        "is_running": is_running,
        "active_run_id": active_run_id,
        "progress": progress,
        "target_obs_path": eff_target,
        "target_source": target_source,
        "obs_browser_url": build_obs_browser_url(eff_target, directory=True) if eff_target else None,
        "micro_batch_size": int(cfg["micro_batch_size"]),
        "allow_override_at_archive": bool(cfg["allow_override_at_archive"]),
        "eligible_count": eligible_count,
        "archived_count": archived_count,
        "pending_count": pending_count,
        "failed_count": failed_count,
        "archive_jsonl_obs_uri": artifacts.get("archive_jsonl_obs_uri", ""),
        "run_jsonl_obs_uri": artifacts.get("run_jsonl_obs_uri", ""),
        "run_jsonl_lines": run_jsonl_lines,
        "run_jsonl_bytes": run_jsonl_bytes,
        "archive_jsonl_lines": archive_jsonl_lines,
        "archive_jsonl_bytes": archive_jsonl_bytes,
        "trajectory_lines": run_jsonl_lines,
        "trajectory_bytes": run_jsonl_bytes,
        "uuid_map_jsonl_obs_uri": artifacts.get("uuid_map_jsonl_obs_uri", ""),
        "uuid_map_json_obs_uri": artifacts.get("uuid_map_json_obs_uri", ""),
        "obs_upload_status": str((last_run or {}).get("obs_upload_status") or state.get("last_obs_upload_status") or ""),
        "last_archived_at": (last_run or {}).get("finished_at") or state.get("last_archived_at"),
        "last_error": last_error,
    }


def get_chain_archive_status(
    batch_id: str,
    *,
    target_obs_path: Any = None,
    allowed_prefixes: Sequence[str] | None = None,
    recent_limit: int = 20,
) -> dict[str, Any]:
    """Return full archive status, counters, live progress, ``uuid_map`` paths, and recent archive runs."""
    with get_connection() as conn:
        batch, stages, cases, latest_runs = _load_batch_snapshot(conn, batch_id)
        if not batch:
            raise KeyError("链式批次不存在")

        cfg = _extract_batch_archive_config(batch)
        resolved = resolve_effective_archive_target(
            batch,
            request_target=target_obs_path,
            allowed_prefixes=allowed_prefixes,
            prefer_last_override=True,
        )
        eligible_cases, excluded_reasons = evaluate_batch_cases_eligibility(stages, cases, latest_runs)
        unarchived_ids, archived_set = _find_unarchived_passed_cases(
            conn, batch_id, resolved.bucket_lock_key, stages, eligible_cases, latest_runs
        )
        has_in_flight_cases = any(str(c.get("status") or "") in ("pending", "running") for c in cases)

        recent_rows = conn.execute(
            "SELECT * FROM chain_archive_runs WHERE batch_id = ? "
            "ORDER BY started_at DESC, rowid DESC LIMIT ?",
            (batch_id, max(1, min(int(recent_limit or 20), 100))),
        ).fetchall()
        recent_runs = [_serialize_archive_run_row(dict(r)) for r in recent_rows]
        last_run = recent_runs[0] if recent_runs else None

    is_active, _active_run_id, _ = _get_live_archive_state(batch_id)
    is_running = is_active or bool(last_run and last_run.get("status") == "running")

    eligible_count = len(eligible_cases)
    archived_count = len(archived_set)
    pending_count = len(unarchived_ids)
    status = _compute_archive_status_label(
        is_running=is_running,
        last_run=last_run,
        eligible_count=eligible_count,
        archived_count=archived_count,
        pending_count=pending_count,
        has_in_flight_cases=has_in_flight_cases,
    )
    active_run_id, progress = _resolve_progress_for_response(
        batch_id,
        is_running=is_running,
        last_run=last_run,
        eligible_count=eligible_count,
        archived_count=archived_count,
    )
    failed_count = (
        int(last_run.get("failed_count") or 0)
        if (last_run and last_run.get("status") == "failed")
        else 0
    )
    last_error = (
        str(last_run.get("error_message") or "")
        if (last_run and last_run.get("status") == "failed")
        else ""
    )
    artifacts = resolved.artifact_paths(batch_id)
    batch_obs_root = str(batch.get("obs_root") or "").strip() or None
    eff_whitelist = (
        list(allowed_prefixes)
        if allowed_prefixes is not None
        else list(get_allowed_archive_prefixes(batch_obs_root=batch_obs_root))
    )
    state = _json_loads(batch.get("archive_state_json"), {})
    if not isinstance(state, Mapping):
        state = {}
    last_completed = next((r for r in recent_runs if r.get("status") == "completed"), None)
    run_jsonl_lines = int((last_completed or {}).get("run_jsonl_lines") or state.get("last_run_jsonl_lines") or 0)
    run_jsonl_bytes = int((last_completed or {}).get("run_jsonl_bytes") or state.get("last_run_jsonl_bytes") or 0)
    archive_jsonl_lines = int((last_completed or {}).get("archive_jsonl_lines") or state.get("last_archive_jsonl_lines") or 0)
    archive_jsonl_bytes = int((last_completed or {}).get("archive_jsonl_bytes") or state.get("last_archive_jsonl_bytes") or 0)

    return {
        "batch_id": batch_id,
        "batch_status": batch["status"],
        "archive_config": cfg,
        "target_obs_path": resolved.target_obs_path,
        "target_source": resolved.source,
        "bucket_lock_key": resolved.bucket_lock_key,
        "obs_browser_url": build_obs_browser_url(resolved.target_obs_path, directory=True),
        "status": status,
        "is_running": is_running,
        "active_run_id": active_run_id,
        "progress": progress,
        "eligible_count": eligible_count,
        "archived_count": archived_count,
        "pending_count": pending_count,
        "failed_count": failed_count,
        "excluded_count": len(excluded_reasons),
        "total_cases": len(cases),
        "local_dir": str(resolved.local_dir),
        "archive_jsonl_obs_uri": artifacts["archive_jsonl_obs_uri"],
        "run_jsonl_obs_uri": artifacts["run_jsonl_obs_uri"],
        "run_jsonl_lines": run_jsonl_lines,
        "run_jsonl_bytes": run_jsonl_bytes,
        "archive_jsonl_lines": archive_jsonl_lines,
        "archive_jsonl_bytes": archive_jsonl_bytes,
        "trajectory_lines": run_jsonl_lines,
        "trajectory_bytes": run_jsonl_bytes,
        "artifacts": artifacts,
        "obs_disabled": is_chain_archive_obs_disabled(),
        "obs_upload_status": str((last_run or {}).get("obs_upload_status") or ""),
        "last_archived_at": (last_run or {}).get("finished_at"),
        "last_error": last_error,
        "last_run": last_run,
        "recent_runs": recent_runs,
        "allowed_archive_prefixes": eff_whitelist,
    }


def _insert_archive_run_row(
    *,
    run_id: str,
    batch_id: str,
    trigger_source: str,
    resolved: ResolvedChainArchiveTarget,
    artifacts: Mapping[str, str],
    triggered_by: str,
    started_at: str,
    initial_progress: Mapping[str, Any],
) -> None:
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO chain_archive_runs
               (id, batch_id, trigger_source, mode, target_obs_path, normalized_target_key,
                target_source, status, local_dir, uuid_map_jsonl_path, uuid_map_json_path,
                archive_index_path, archive_jsonl_path, run_jsonl_path,
                archive_jsonl_obs_uri, run_jsonl_obs_uri, details_json, triggered_by, started_at)
               VALUES (?, ?, ?, 'incremental', ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                batch_id,
                trigger_source,
                resolved.target_obs_path,
                resolved.bucket_lock_key,
                resolved.source,
                str(resolved.local_dir),
                artifacts["uuid_map_jsonl_local_path"],
                artifacts["uuid_map_json_local_path"],
                artifacts["archive_index_local_path"],
                artifacts["archive_jsonl_local_path"],
                artifacts["run_jsonl_local_path"],
                artifacts["archive_jsonl_obs_uri"],
                artifacts["run_jsonl_obs_uri"],
                json.dumps({"progress": dict(initial_progress)}, ensure_ascii=False),
                triggered_by,
                started_at,
            ),
        )


def _release_active_archive_slot(batch_id: str, run_id: str) -> None:
    with _ACTIVE_ARCHIVE_GUARD:
        cur = _ACTIVE_ARCHIVE_RUNS.get(batch_id)
        if cur is not None and cur.get("run_id") == run_id:
            _ACTIVE_ARCHIVE_RUNS.pop(batch_id, None)
            _ACTIVE_ARCHIVE_PROGRESS.pop(batch_id, None)
            _ACTIVE_ARCHIVE_BATCHES.discard(batch_id)
        elif cur is None:
            _ACTIVE_ARCHIVE_PROGRESS.pop(batch_id, None)
            _ACTIVE_ARCHIVE_BATCHES.discard(batch_id)


def _execute_chain_archive_run(
    batch_id: str,
    *,
    run_id: str,
    started_at: str,
    started_mono: float,
    resolved: ResolvedChainArchiveTarget,
    artifacts: dict[str, str],
    case_ids: Optional[Sequence[str]] = None,
    trigger_source: str = "manual",
    microbatch_id: Optional[str] = None,
    effective_upload: bool = True,
    allowed_prefixes: Sequence[str] | None = None,
    lock_registry: Optional[ArchiveTargetLockRegistry] = None,
) -> dict[str, Any]:
    """Core archive execution shared by both synchronous and asynchronous entry points."""
    cfg = resolved.archive_config
    reg = lock_registry or CHAIN_ARCHIVE_LOCK_REGISTRY
    lock_dir = chain_archive_local_root() / ".locks"
    tracker = _ArchiveProgressTracker(
        batch_id=batch_id,
        run_id=run_id,
        started_at=started_at,
        started_mono=started_mono,
    )

    try:
        tracker.update(
            "waiting_lock",
            percent=5,
            message=f"正在等待归档目录互斥锁 ({resolved.target_obs_path})…",
            force_persist=True,
        )
        with archive_target_lock(
            resolved.bucket_lock_key,
            registry=reg,
            cross_process_lock_dir=lock_dir,
        ) as lock_key:
            tracker.update(
                "scanning",
                percent=10,
                message="已获取互斥锁，正在扫描全链通过题目与已有归档…",
                force_persist=True,
            )
            # Reload fresh DB state inside bucket lock so concurrent reruns/micro-batches stay consistent
            with get_connection() as conn:
                fresh_batch, stages, cases, latest_runs = _load_batch_snapshot(conn, batch_id)
                if not fresh_batch:
                    raise KeyError("链式批次不存在")

            eligible_all, excluded_reasons = evaluate_batch_cases_eligibility(stages, cases, latest_runs)
            eligible_by_id = {str(c["case_id"]): c for c in eligible_all}

            if case_ids is not None:
                candidate_cases = []
                seen_req: set[str] = set()
                for raw_cid in case_ids:
                    cid = str(raw_cid).strip()
                    if cid and cid not in seen_req:
                        seen_req.add(cid)
                        if cid in eligible_by_id:
                            candidate_cases.append(eligible_by_id[cid])
            else:
                candidate_cases = list(eligible_all)

            total_candidates = len(candidate_cases)
            tracker.update(
                "scanning",
                percent=12,
                processed_cases=0,
                total_cases=total_candidates,
                message=f"已筛选全链通过候选 {total_candidates} 题，正在读取已有归档索引…",
            )

            now = _utc_now()
            new_entries: list[dict[str, Any]] = []
            for cs in candidate_cases:
                cid = str(cs["case_id"])
                entry = _build_uuid_map_entry(
                    fresh_batch,
                    stages,
                    cs,
                    latest_runs[cid],
                    microbatch_id=microbatch_id,
                    archive_format=str(cfg.get("archive_format") or "uuid_map_v1"),
                    archived_at=now,
                )
                new_entries.append(entry)

            # Read existing files under bucket lock
            archive_jsonl_file = Path(artifacts["archive_jsonl_local_path"])
            run_jsonl_file = Path(artifacts["run_jsonl_local_path"])
            uuid_map_jsonl_file = Path(artifacts["uuid_map_jsonl_local_path"])
            uuid_map_json_file = Path(artifacts["uuid_map_json_local_path"])
            run_uuid_map_jsonl_file = Path(artifacts["run_uuid_map_jsonl_local_path"])
            batch_manifest_file = Path(artifacts["batch_manifest_local_path"])
            archive_index_file = Path(artifacts["archive_index_local_path"])

            existing_entries = _parse_uuid_map_jsonl(uuid_map_jsonl_file)
            traj_records_by_dedup = _parse_archive_jsonl(archive_jsonl_file, existing_entries)
            existing_index = _read_json_file(archive_index_file) or {}
            existing_manifest = _read_json_file(batch_manifest_file) or {}

            merged_list: list[dict[str, Any]] = []
            by_dedup: dict[tuple[str, str, str], int] = {}
            by_run_case_term: dict[tuple[str, str, str], int] = {}

            for row in existing_entries:
                dkey = _dedup_key(row)
                if dkey in by_dedup:
                    continue
                idx = len(merged_list)
                merged_list.append(row)
                by_dedup[dkey] = idx
                rc_key = (
                    str(row["run_id"]),
                    str(row["case_id"]),
                    str(row.get("terminal_node_id") or row.get("node_id") or ""),
                )
                by_run_case_term[rc_key] = idx

            # Fail-Closed: fetch & validate all required candidate training trajectories BEFORE mutating any archive files
            tracker.update(
                "loading_trajectories",
                percent=15,
                processed_cases=0,
                total_cases=total_candidates,
                message=f"正在读取并校验单题轨迹 (0/{total_candidates})…",
                force_persist=True,
            )
            loaded_traj_by_dedup: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
            for idx_entry, entry in enumerate(new_entries, start=1):
                dkey = _dedup_key(entry)
                cid = str(entry["case_id"])
                if dkey in by_dedup and dkey in traj_records_by_dedup and traj_records_by_dedup[dkey]:
                    loaded_traj_by_dedup[dkey] = traj_records_by_dedup[dkey]
                    entry["trajectory_record_count"] = len(traj_records_by_dedup[dkey])
                else:
                    records = _load_case_trajectory_records(fresh_batch, stages, latest_runs[cid], entry)
                    loaded_traj_by_dedup[dkey] = records
                    entry["trajectory_record_count"] = len(records)
                if total_candidates > 0:
                    pct = 15 + int((idx_entry / total_candidates) * 50)
                    tracker.update(
                        "loading_trajectories",
                        percent=min(65, pct),
                        processed_cases=idx_entry,
                        total_cases=total_candidates,
                        current_case_id=cid,
                        message=f"正在读取并校验单题轨迹 ({idx_entry}/{total_candidates}): {cid}",
                    )

            # Backfill any previously archived entry of this batch that predated JSONL export
            for existing_row in merged_list:
                if str(existing_row.get("run_id")) != batch_id:
                    continue
                edkey = _dedup_key(existing_row)
                if edkey in traj_records_by_dedup and traj_records_by_dedup[edkey]:
                    continue
                if edkey in loaded_traj_by_dedup and loaded_traj_by_dedup[edkey]:
                    traj_records_by_dedup[edkey] = loaded_traj_by_dedup[edkey]
                    continue
                cid = str(existing_row["case_id"])
                if cid in latest_runs:
                    records = _load_case_trajectory_records(fresh_batch, stages, latest_runs[cid], existing_row)
                    traj_records_by_dedup[edkey] = records
                    existing_row["trajectory_record_count"] = len(records)

            added_uuids: list[str] = []
            updated_uuids: list[str] = []
            skipped_duplicate_uuids: list[str] = []
            added_lines_count = 0

            for entry in new_entries:
                dkey = _dedup_key(entry)
                records = loaded_traj_by_dedup[dkey]
                if dkey in by_dedup:
                    if dkey not in traj_records_by_dedup or not traj_records_by_dedup[dkey]:
                        traj_records_by_dedup[dkey] = records
                        prev_idx_existing = by_dedup[dkey]
                        merged_list[prev_idx_existing]["trajectory_record_count"] = len(records)
                    skipped_duplicate_uuids.append(entry["traj_uuid"])
                    continue
                rc_key = (entry["run_id"], entry["case_id"], str(entry["terminal_node_id"]))
                prev_idx = by_run_case_term.get(rc_key)
                if prev_idx is not None:
                    prev_entry = merged_list[prev_idx]
                    prev_attempt = int(prev_entry.get("attempt") or 0)
                    if int(entry["attempt"]) > prev_attempt:
                        old_dkey = _dedup_key(prev_entry)
                        by_dedup.pop(old_dkey, None)
                        traj_records_by_dedup.pop(old_dkey, None)
                        merged_list[prev_idx] = entry
                        by_dedup[dkey] = prev_idx
                        traj_records_by_dedup[dkey] = records
                        updated_uuids.append(entry["traj_uuid"])
                        added_lines_count += len(records)
                        continue
                idx = len(merged_list)
                merged_list.append(entry)
                by_dedup[dkey] = idx
                by_run_case_term[rc_key] = idx
                traj_records_by_dedup[dkey] = records
                added_uuids.append(entry["traj_uuid"])
                added_lines_count += len(records)

            batch_entries = [e for e in merged_list if str(e.get("run_id")) == batch_id]
            flat_uuid_map = {str(e["traj_uuid"]): e for e in merged_list}

            # Strictly align training .jsonl order & keys with uuid_map.jsonl
            merged_trajectories: list[dict[str, Any]] = []
            for e in merged_list:
                recs = traj_records_by_dedup.get(_dedup_key(e)) or []
                merged_trajectories.extend(recs)
            batch_trajectories: list[dict[str, Any]] = []
            for e in batch_entries:
                recs = traj_records_by_dedup.get(_dedup_key(e)) or []
                batch_trajectories.extend(recs)

            if batch_entries and not batch_trajectories:
                raise ArchiveTrajectoryError(
                    f"批次 {batch_id} 存在 {len(batch_entries)} 条通过记录但合并后成品轨迹为空（Fail-Closed）",
                    error_code="ARCHIVE_TRAJECTORY_EMPTY",
                )

            # Atomic streaming persistence in strict order (data files first, manifests/indexes last).
            # Per-run rename_state auto-detects SFS Turbo / NFSv3 EPERM on first file so the
            # remaining 6 files avoid redundant .tmp writes while still verifying byte counts.
            rename_state: dict[str, bool] = {"supported": True}
            expected_sizes: dict[Path, int] = {}

            tracker.update(
                "writing_files",
                percent=66,
                written_files=0,
                total_files=7,
                current_case_id="",
                current_file=run_jsonl_file.name,
                message=f"正在落盘归档文件 (1/7): {run_jsonl_file.name}",
                force_persist=True,
            )
            run_jsonl_lines, run_jsonl_bytes = _atomic_write_jsonl_records(
                run_jsonl_file, batch_trajectories, rename_state=rename_state, sort_keys=False
            )
            expected_sizes[run_jsonl_file] = run_jsonl_bytes

            tracker.update(
                "writing_files",
                percent=69,
                written_files=1,
                total_files=7,
                current_file=run_uuid_map_jsonl_file.name,
                message=f"正在落盘归档文件 (2/7): {run_uuid_map_jsonl_file.name}",
            )
            _, run_umap_bytes = _atomic_write_jsonl_records(
                run_uuid_map_jsonl_file, batch_entries, rename_state=rename_state, sort_keys=True
            )
            expected_sizes[run_uuid_map_jsonl_file] = run_umap_bytes

            tracker.update(
                "writing_files",
                percent=71,
                written_files=2,
                total_files=7,
                current_file=archive_jsonl_file.name,
                message=f"正在落盘归档文件 (3/7): {archive_jsonl_file.name}",
            )
            archive_jsonl_lines, archive_jsonl_bytes = _atomic_write_jsonl_records(
                archive_jsonl_file, merged_trajectories, rename_state=rename_state, sort_keys=False
            )
            expected_sizes[archive_jsonl_file] = archive_jsonl_bytes

            tracker.update(
                "writing_files",
                percent=74,
                written_files=3,
                total_files=7,
                current_file=uuid_map_jsonl_file.name,
                message=f"正在落盘归档文件 (4/7): {uuid_map_jsonl_file.name}",
            )
            _, arch_umap_bytes = _atomic_write_jsonl_records(
                uuid_map_jsonl_file, merged_list, rename_state=rename_state, sort_keys=True
            )
            expected_sizes[uuid_map_jsonl_file] = arch_umap_bytes

            tracker.update(
                "writing_files",
                percent=76,
                written_files=4,
                total_files=7,
                current_file=uuid_map_json_file.name,
                message=f"正在落盘归档文件 (5/7): {uuid_map_json_file.name}",
            )
            _atomic_write_json(uuid_map_json_file, flat_uuid_map, rename_state=rename_state)
            expected_sizes[uuid_map_json_file] = uuid_map_json_file.stat().st_size

            prev_batches = (
                list(existing_manifest.get("batches") or [])
                if isinstance(existing_manifest.get("batches"), list)
                else []
            )
            batch_seq = len(prev_batches) + 1
            terminal_node_ids = [str(stages[-1]["node_id"])] if stages else []
            required_node_ids = [str(s["node_id"]) for s in stages]
            prev_batches.append(
                {
                    "archive_run_id": run_id,
                    "batch_seq": batch_seq,
                    "microbatch_id": microbatch_id,
                    "trigger_source": trigger_source,
                    "candidate_cases": len(candidate_cases),
                    "passed_cases": [str(c["case_id"]) for c in candidate_cases],
                    "excluded_count": len(excluded_reasons),
                    "added_uuids": added_uuids,
                    "updated_uuids": updated_uuids,
                    "skipped_duplicates": len(skipped_duplicate_uuids),
                    "added_lines": added_lines_count,
                    "run_jsonl_lines": run_jsonl_lines,
                    "run_jsonl_bytes": run_jsonl_bytes,
                    "archived_at": now,
                }
            )
            batch_manifest_payload = {
                "schema_version": INDEX_SCHEMA_VERSION,
                "format": CHAIN_BATCH_MANIFEST_FORMAT,
                "run_id": batch_id,
                "batch_id": batch_id,
                "run_name": str(fresh_batch.get("name") or batch_id),
                "target_obs_uri": resolved.target_obs_path,
                "bucket_lock_key": lock_key,
                "terminal_node_ids": terminal_node_ids,
                "required_node_ids": required_node_ids,
                "total_archived_entries": len(batch_entries),
                "run_jsonl_uri": artifacts["run_jsonl_obs_uri"],
                "archive_jsonl_uri": artifacts["archive_jsonl_obs_uri"],
                "run_jsonl_lines": run_jsonl_lines,
                "run_jsonl_bytes": run_jsonl_bytes,
                "archive_jsonl_lines": archive_jsonl_lines,
                "archive_jsonl_bytes": archive_jsonl_bytes,
                "run_uuid_map_jsonl_uri": artifacts["run_uuid_map_jsonl_obs_uri"],
                "uuid_map_jsonl_uri": artifacts["uuid_map_jsonl_obs_uri"],
                "updated_at": now,
                "batches": prev_batches[-200:],
            }
            tracker.update(
                "writing_files",
                percent=78,
                written_files=5,
                total_files=7,
                current_file=batch_manifest_file.name,
                message=f"正在落盘归档文件 (6/7): {batch_manifest_file.name}",
            )
            _atomic_write_json(batch_manifest_file, batch_manifest_payload, rename_state=rename_state)
            expected_sizes[batch_manifest_file] = batch_manifest_file.stat().st_size

            runs_ledger = (
                dict(existing_index.get("runs") or {})
                if isinstance(existing_index.get("runs"), Mapping)
                else {}
            )
            runs_ledger[batch_id] = {
                "run_id": batch_id,
                "batch_id": batch_id,
                "run_name": str(fresh_batch.get("name") or batch_id),
                "batch_prefix": str(fresh_batch.get("obs_root") or ""),
                "terminal_node_ids": terminal_node_ids,
                "archived_entries": len(batch_entries),
                "archived_cases": len({str(e["case_id"]) for e in batch_entries}),
                "run_jsonl_uri": artifacts["run_jsonl_obs_uri"],
                "run_jsonl_lines": run_jsonl_lines,
                "run_jsonl_bytes": run_jsonl_bytes,
                "run_uuid_map_jsonl_uri": artifacts["run_uuid_map_jsonl_obs_uri"],
                "batch_manifest_uri": artifacts["batch_manifest_obs_uri"],
                "last_microbatch_id": microbatch_id,
                "last_trigger_source": trigger_source,
                "last_archived_at": now,
                "batches_count": batch_seq,
            }
            dir_batches = (
                list(existing_index.get("recent_batches") or [])
                if isinstance(existing_index.get("recent_batches"), list)
                else []
            )
            dir_batches.append(
                {
                    "archive_run_id": run_id,
                    "run_id": batch_id,
                    "batch_seq": batch_seq,
                    "microbatch_id": microbatch_id,
                    "trigger_source": trigger_source,
                    "added": len(added_uuids),
                    "updated": len(updated_uuids),
                    "skipped_duplicates": len(skipped_duplicate_uuids),
                    "run_jsonl_lines": run_jsonl_lines,
                    "run_jsonl_bytes": run_jsonl_bytes,
                    "archive_jsonl_lines": archive_jsonl_lines,
                    "archive_jsonl_bytes": archive_jsonl_bytes,
                    "archived_at": now,
                }
            )
            archive_index_payload = {
                "schema_version": INDEX_SCHEMA_VERSION,
                "format": CHAIN_ARCHIVE_INDEX_FORMAT,
                "version": 1,
                "target_obs_uri": resolved.target_obs_path,
                "bucket_lock_key": lock_key,
                "created_at": existing_index.get("created_at") or now,
                "updated_at": now,
                "entries_count": len(merged_list),
                "dedup_keys_count": len(by_dedup),
                "trajectory_lines": archive_jsonl_lines,
                "trajectory_bytes": archive_jsonl_bytes,
                "files": {
                    "archive_index": artifacts["archive_index_obs_uri"],
                    "archive_jsonl": artifacts["archive_jsonl_obs_uri"],
                    "uuid_map_jsonl": artifacts["uuid_map_jsonl_obs_uri"],
                    "uuid_map_json": artifacts["uuid_map_json_obs_uri"],
                },
                "runs": runs_ledger,
                "recent_batches": dir_batches[-200:],
            }
            tracker.update(
                "writing_files",
                percent=80,
                written_files=6,
                total_files=7,
                current_file=archive_index_file.name,
                message=f"正在落盘归档文件 (7/7): {archive_index_file.name}",
            )
            _atomic_write_json(archive_index_file, archive_index_payload, rename_state=rename_state)
            expected_sizes[archive_index_file] = archive_index_file.stat().st_size

            file_pairs = [
                (run_jsonl_file, artifacts["run_jsonl_obs_uri"]),
                (run_uuid_map_jsonl_file, artifacts["run_uuid_map_jsonl_obs_uri"]),
                (archive_jsonl_file, artifacts["archive_jsonl_obs_uri"]),
                (uuid_map_jsonl_file, artifacts["uuid_map_jsonl_obs_uri"]),
                (uuid_map_json_file, artifacts["uuid_map_json_obs_uri"]),
                (batch_manifest_file, artifacts["batch_manifest_obs_uri"]),
                (archive_index_file, artifacts["archive_index_obs_uri"]),
            ]
            _validate_local_archive_files_before_upload(file_pairs, expected_sizes)

            # Optional OBS sync (real obsutil cp -u -f or pluggable mock uploader; data files before manifest/index)
            upload_res: dict[str, Any] = {"uploaded": False, "status": "local_only", "files": []}
            if effective_upload:
                total_up = len(file_pairs)
                tracker.update(
                    "uploading_obs",
                    percent=81,
                    written_files=7,
                    total_files=7,
                    uploaded_files=0,
                    total_upload_files=total_up,
                    current_file=file_pairs[0][0].name if file_pairs else "",
                    message=f"正在上传归档文件至 OBS (0/{total_up})…",
                    force_persist=True,
                )

                def _on_upload_progress(done_cnt: int, tot_cnt: int, fname: str, _uri: str) -> None:
                    ratio = (done_cnt / tot_cnt) if tot_cnt > 0 else 1.0
                    pct = 81 + int(ratio * 14)
                    tracker.update(
                        "uploading_obs",
                        percent=min(95, pct),
                        uploaded_files=done_cnt,
                        total_upload_files=tot_cnt,
                        current_file=fname,
                        message=(
                            f"正在上传归档文件至 OBS ({done_cnt}/{tot_cnt}): {fname}"
                            if done_cnt < tot_cnt
                            else f"OBS 文件上传完成 ({done_cnt}/{tot_cnt})"
                        ),
                        force_persist=True,
                    )

                if _OBS_UPLOADER is None:
                    upload_res = _default_obs_uploader(
                        file_pairs, resolved.target_obs_path, progress_cb=_on_upload_progress
                    )
                else:
                    upload_res = _OBS_UPLOADER(file_pairs, resolved.target_obs_path)
                    if upload_res.get("uploaded"):
                        _on_upload_progress(total_up, total_up, file_pairs[-1][0].name, "")
            else:
                upload_res = {"uploaded": False, "status": "disabled", "files": []}

            obs_uploaded = bool(upload_res.get("uploaded"))
            obs_upload_status = str(upload_res.get("status") or ("uploaded" if obs_uploaded else "local_only"))

            tracker.update(
                "committing",
                percent=96,
                written_files=7,
                total_files=7,
                uploaded_files=len(upload_res.get("files") or []) if obs_uploaded else 0,
                total_upload_files=len(file_pairs),
                current_file="",
                message="正在提交归档幂等台账…",
                force_persist=True,
            )

            # Commit per-case idempotent ledger & archive run audit inside SQLite
            finished_at = _utc_now()
            final_progress = tracker.update(
                "completed",
                status="completed",
                percent=100,
                processed_cases=total_candidates,
                total_cases=total_candidates,
                written_files=7,
                total_files=7,
                uploaded_files=len(upload_res.get("files") or []) if obs_uploaded else 0,
                total_upload_files=len(file_pairs),
                current_case_id="",
                current_file="",
                message=(
                    f"归档完成：新增 {len(added_uuids)}、更新 {len(updated_uuids)}、"
                    f"跳过 {len(skipped_duplicate_uuids)}（共 {archive_jsonl_lines} 行）"
                ),
            )
            with get_connection() as conn:
                for entry in new_entries:
                    conn.execute(
                        """INSERT INTO chain_archive_entries
                           (batch_id, target_obs_path, normalized_target_key, case_id, traj_uuid,
                            terminal_node_id, terminal_attempt, workspace_obs, entry_json,
                            archive_run_id, archived_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(batch_id, normalized_target_key, case_id, terminal_node_id)
                           DO UPDATE SET
                               target_obs_path=excluded.target_obs_path,
                               traj_uuid=excluded.traj_uuid,
                               terminal_attempt=excluded.terminal_attempt,
                               workspace_obs=excluded.workspace_obs,
                               entry_json=excluded.entry_json,
                               archive_run_id=excluded.archive_run_id,
                               updated_at=excluded.updated_at""",
                        (
                            batch_id,
                            resolved.target_obs_path,
                            lock_key,
                            entry["case_id"],
                            entry["traj_uuid"],
                            entry["terminal_node_id"],
                            int(entry["attempt"]),
                            entry["workspace_obs"],
                            json.dumps(entry, ensure_ascii=False),
                            run_id,
                            now,
                            finished_at,
                        ),
                    )

                details_payload = {
                    "microbatch_id": microbatch_id,
                    "batch_seq": batch_seq,
                    "added_uuids": added_uuids,
                    "updated_uuids": updated_uuids,
                    "skipped_duplicate_uuids": skipped_duplicate_uuids,
                    "excluded_reasons": excluded_reasons,
                    "total_archived_for_batch": len(batch_entries),
                    "total_archived_in_target": len(merged_list),
                    "archive_jsonl_obs_uri": artifacts["archive_jsonl_obs_uri"],
                    "run_jsonl_obs_uri": artifacts["run_jsonl_obs_uri"],
                    "run_jsonl_lines": run_jsonl_lines,
                    "run_jsonl_bytes": run_jsonl_bytes,
                    "archive_jsonl_lines": archive_jsonl_lines,
                    "archive_jsonl_bytes": archive_jsonl_bytes,
                    "obs_uploaded_files": list(upload_res.get("files") or []),
                    "progress": final_progress,
                }
                conn.execute(
                    """UPDATE chain_archive_runs
                       SET status='completed', eligible_count=?, candidate_count=?,
                           added_count=?, updated_count=?, skipped_duplicates=?,
                           excluded_count=?, failed_count=0, obs_uploaded=?,
                           obs_upload_status=?, run_jsonl_lines=?, run_jsonl_bytes=?,
                           archive_jsonl_lines=?, archive_jsonl_bytes=?,
                           error_message='', details_json=?, finished_at=?
                       WHERE id=?""",
                    (
                        len(eligible_all),
                        len(candidate_cases),
                        len(added_uuids),
                        len(updated_uuids),
                        len(skipped_duplicate_uuids),
                        len(excluded_reasons),
                        1 if obs_uploaded else 0,
                        obs_upload_status,
                        run_jsonl_lines,
                        run_jsonl_bytes,
                        archive_jsonl_lines,
                        archive_jsonl_bytes,
                        json.dumps(details_payload, ensure_ascii=False),
                        finished_at,
                        run_id,
                    ),
                )

                prev_state = _json_loads(fresh_batch.get("archive_state_json"), {})
                if not isinstance(prev_state, dict):
                    prev_state = {}
                next_state = {
                    **prev_state,
                    "last_run_id": run_id,
                    "last_target_obs_path": resolved.target_obs_path,
                    "last_target_source": resolved.source,
                    "last_status": "completed",
                    "last_obs_upload_status": obs_upload_status,
                    "last_archived_at": finished_at,
                    "last_archive_jsonl_obs_uri": artifacts["archive_jsonl_obs_uri"],
                    "last_run_jsonl_obs_uri": artifacts["run_jsonl_obs_uri"],
                    "last_run_jsonl_lines": run_jsonl_lines,
                    "last_run_jsonl_bytes": run_jsonl_bytes,
                    "last_archive_jsonl_lines": archive_jsonl_lines,
                    "last_archive_jsonl_bytes": archive_jsonl_bytes,
                    "last_error": "",
                    "microbatch_seq": int(prev_state.get("microbatch_seq") or 0) + 1,
                }
                conn.execute(
                    "UPDATE chain_batches SET archive_state_json=?, updated_at=? WHERE id=?",
                    (json.dumps(next_state, ensure_ascii=False), finished_at, batch_id),
                )

        # Release active marker before reading final status snapshot
        _release_active_archive_slot(batch_id, run_id)

        archive_snapshot = get_chain_archive_status(
            batch_id,
            target_obs_path=resolved.target_obs_path,
            allowed_prefixes=allowed_prefixes,
        )
        return {
            "archive_run_id": run_id,
            "batch_id": batch_id,
            "status": "completed",
            "accepted": True,
            "async_mode": False,
            "already_running": False,
            "trigger_source": trigger_source,
            "microbatch_id": microbatch_id,
            "target_obs_path": resolved.target_obs_path,
            "target_source": resolved.source,
            "bucket_lock_key": resolved.bucket_lock_key,
            "eligible_count": len(eligible_all),
            "candidate_count": len(candidate_cases),
            "added_count": len(added_uuids),
            "updated_count": len(updated_uuids),
            "skipped_duplicates": len(skipped_duplicate_uuids),
            "excluded_count": len(excluded_reasons),
            "excluded_reasons": excluded_reasons,
            "failed_count": 0,
            "total_archived_for_batch": len(batch_entries),
            "total_archived_in_target": len(merged_list),
            "archive_jsonl_obs_uri": artifacts["archive_jsonl_obs_uri"],
            "run_jsonl_obs_uri": artifacts["run_jsonl_obs_uri"],
            "run_jsonl_lines": run_jsonl_lines,
            "run_jsonl_bytes": run_jsonl_bytes,
            "archive_jsonl_lines": archive_jsonl_lines,
            "archive_jsonl_bytes": archive_jsonl_bytes,
            "trajectory_lines": run_jsonl_lines,
            "trajectory_bytes": run_jsonl_bytes,
            "obs_uploaded": obs_uploaded,
            "obs_upload_status": obs_upload_status,
            "artifacts": artifacts,
            "progress": final_progress,
            "error_code": "",
            "error_message": "",
            "archive": archive_snapshot,
        }

    except Exception as exc:
        err_code = exc.error_code if isinstance(exc, ArchiveTrajectoryError) else ""
        err_msg = redact_obs_text(str(exc))[:1000]
        finished_at = _utc_now()
        fail_progress = tracker.update(
            "failed",
            status="failed",
            message=err_msg,
        )
        fail_details: dict[str, Any] = {"progress": fail_progress}
        if err_code:
            fail_details["error_code"] = err_code
        with get_connection() as conn:
            fresh_batch, stages, cases, latest_runs = _load_batch_snapshot(conn, batch_id)
            elig_cnt = 0
            pending_cnt = 0
            if fresh_batch:
                elig_list, _ = evaluate_batch_cases_eligibility(stages, cases, latest_runs)
                elig_cnt = len(elig_list)
                unarchived_ids, _ = _find_unarchived_passed_cases(
                    conn, batch_id, resolved.bucket_lock_key, stages, elig_list, latest_runs
                )
                pending_cnt = len(unarchived_ids)
            # Only count the cases actually pending/attempted in this failed run rather than
            # inflating failed_count with hundreds of already-archived cases.
            if case_ids:
                fail_cnt = max(1, len(case_ids))
            elif pending_cnt > 0:
                fail_cnt = pending_cnt
            else:
                fail_cnt = 1
            conn.execute(
                """UPDATE chain_archive_runs
                   SET status='failed', eligible_count=?, failed_count=?,
                       obs_uploaded=0, obs_upload_status='failed',
                       error_message=?, details_json=?, finished_at=?
                   WHERE id=?""",
                (
                    elig_cnt,
                    fail_cnt,
                    err_msg,
                    json.dumps(fail_details, ensure_ascii=False),
                    finished_at,
                    run_id,
                ),
            )
            if fresh_batch:
                prev_state = _json_loads(fresh_batch.get("archive_state_json"), {})
                if not isinstance(prev_state, dict):
                    prev_state = {}
                next_state = {
                    **prev_state,
                    "last_run_id": run_id,
                    "last_target_obs_path": resolved.target_obs_path,
                    "last_target_source": resolved.source,
                    "last_status": "failed",
                    "last_obs_upload_status": "failed",
                    "last_error": err_msg,
                }
                conn.execute(
                    "UPDATE chain_batches SET archive_state_json=?, updated_at=? WHERE id=?",
                    (json.dumps(next_state, ensure_ascii=False), finished_at, batch_id),
                )
        _release_active_archive_slot(batch_id, run_id)

        logger.warning("Chain archive failed for batch %s (%s): %s", batch_id, run_id, err_msg)
        archive_snapshot = get_chain_archive_status(
            batch_id,
            target_obs_path=resolved.target_obs_path,
            allowed_prefixes=allowed_prefixes,
        )
        return {
            "archive_run_id": run_id,
            "batch_id": batch_id,
            "status": "failed",
            "accepted": True,
            "async_mode": False,
            "already_running": False,
            "trigger_source": trigger_source,
            "microbatch_id": microbatch_id,
            "target_obs_path": resolved.target_obs_path,
            "target_source": resolved.source,
            "bucket_lock_key": resolved.bucket_lock_key,
            "eligible_count": archive_snapshot["eligible_count"],
            "candidate_count": 0,
            "added_count": 0,
            "updated_count": 0,
            "skipped_duplicates": 0,
            "excluded_count": archive_snapshot["excluded_count"],
            "failed_count": archive_snapshot["failed_count"],
            "archive_jsonl_obs_uri": artifacts["archive_jsonl_obs_uri"],
            "run_jsonl_obs_uri": artifacts["run_jsonl_obs_uri"],
            "run_jsonl_lines": 0,
            "run_jsonl_bytes": 0,
            "archive_jsonl_lines": 0,
            "archive_jsonl_bytes": 0,
            "trajectory_lines": 0,
            "trajectory_bytes": 0,
            "obs_uploaded": False,
            "obs_upload_status": "failed",
            "artifacts": artifacts,
            "progress": fail_progress,
            "error_code": err_code,
            "error_message": err_msg,
            "archive": archive_snapshot,
        }
    finally:
        _release_active_archive_slot(batch_id, run_id)


def start_chain_archive_async(
    batch_id: str,
    *,
    target_obs_path: Any = None,
    target_subdir: Any = None,
    case_ids: Optional[Sequence[str]] = None,
    trigger_source: str = "manual",
    microbatch_id: Optional[str] = None,
    only_final_passed: bool = True,
    upload_to_obs: Optional[bool] = None,
    triggered_by: str = "",
    allowed_prefixes: Sequence[str] | None = None,
    lock_registry: Optional[ArchiveTargetLockRegistry] = None,
) -> dict[str, Any]:
    """Launch final archiving in a background thread and return immediately with live progress metadata.

    Concurrency & idempotency guarantees:
    - If ``batch_id`` already has an active archive run targeting the **same** normalized path,
      returns immediately with ``already_running=True`` attached to the in-flight run (zero duplicate runs).
    - If ``batch_id`` already has an active archive run targeting a **different** path, raises
      :class:`ArchiveAlreadyRunningError` (HTTP 409) so one batch never runs overlapping archive writes.
    """
    if only_final_passed is False:
        raise ChainValidationError(
            "原生链式最终归档强制仅归档全链通过轨迹（only_final_passed=true），禁止混入未通过轨迹"
        )

    with get_connection() as conn:
        batch, _stages, _cases, _latest = _load_batch_snapshot(conn, batch_id)
        if not batch:
            raise KeyError("链式批次不存在")

    resolved = resolve_effective_archive_target(
        batch,
        request_target=target_obs_path,
        request_subdir=target_subdir,
        allowed_prefixes=allowed_prefixes,
        prefer_last_override=(trigger_source in ("manual", "retry")),
    )
    cfg = resolved.archive_config
    effective_upload = bool(cfg.get("upload_to_obs", True)) if upload_to_obs is None else bool(upload_to_obs)
    artifacts = resolved.artifact_paths(batch_id)

    run_id = f"arch-{uuid.uuid4().hex[:12]}"
    started_at = _utc_now()
    started_mono = time.monotonic()
    initial_progress = _make_progress_snapshot(
        archive_run_id=run_id,
        status="running",
        phase="queued",
        percent=2,
        message="归档任务已受理，正在启动后台归档…",
        started_at=started_at,
        elapsed_ms=0,
    )

    existing_attach: Optional[dict[str, Any]] = None
    with _ACTIVE_ARCHIVE_GUARD:
        active_meta = _ACTIVE_ARCHIVE_RUNS.get(batch_id)
        if active_meta is not None:
            active_thread = active_meta.get("thread")
            thread_alive = active_thread is None or active_thread.is_alive()
            if thread_alive:
                if active_meta.get("target_key") == resolved.bucket_lock_key:
                    existing_attach = dict(active_meta)
                else:
                    raise ArchiveAlreadyRunningError(
                        f"批次 {batch_id} 正在归档至 {active_meta.get('target_obs_path')}（任务 {active_meta.get('run_id')}），"
                        "请等待当前归档完成后再切换目标路径",
                        batch_id=batch_id,
                        active_run_id=str(active_meta.get("run_id") or ""),
                        target_obs_path=str(active_meta.get("target_obs_path") or ""),
                    )
            else:
                _ACTIVE_ARCHIVE_RUNS.pop(batch_id, None)
                _ACTIVE_ARCHIVE_BATCHES.discard(batch_id)

        if existing_attach is None:
            _ACTIVE_ARCHIVE_BATCHES.add(batch_id)
            _ACTIVE_ARCHIVE_RUNS[batch_id] = {
                "run_id": run_id,
                "target_key": resolved.bucket_lock_key,
                "target_obs_path": resolved.target_obs_path,
                "target_source": resolved.source,
                "trigger_source": trigger_source,
                "started_at": started_at,
                "started_mono": started_mono,
                "thread": None,
            }
            _ACTIVE_ARCHIVE_PROGRESS[batch_id] = dict(initial_progress)

    if existing_attach is not None:
        archive_snapshot = get_chain_archive_status(
            batch_id,
            target_obs_path=existing_attach["target_obs_path"],
            allowed_prefixes=allowed_prefixes,
        )
        return {
            "archive_run_id": str(existing_attach["run_id"]),
            "batch_id": batch_id,
            "status": "running",
            "accepted": True,
            "async_mode": True,
            "already_running": True,
            "trigger_source": str(existing_attach.get("trigger_source") or trigger_source),
            "microbatch_id": microbatch_id,
            "target_obs_path": str(existing_attach["target_obs_path"]),
            "target_source": str(existing_attach.get("target_source") or resolved.source),
            "bucket_lock_key": str(existing_attach["target_key"]),
            "eligible_count": archive_snapshot["eligible_count"],
            "candidate_count": 0,
            "added_count": 0,
            "updated_count": 0,
            "skipped_duplicates": 0,
            "excluded_count": archive_snapshot["excluded_count"],
            "failed_count": 0,
            "obs_uploaded": False,
            "obs_upload_status": "running",
            "artifacts": archive_snapshot["artifacts"],
            "progress": archive_snapshot["progress"],
            "error_code": "",
            "error_message": "",
            "archive": archive_snapshot,
        }

    try:
        _insert_archive_run_row(
            run_id=run_id,
            batch_id=batch_id,
            trigger_source=trigger_source,
            resolved=resolved,
            artifacts=artifacts,
            triggered_by=triggered_by,
            started_at=started_at,
            initial_progress=initial_progress,
        )

        case_ids_tuple = tuple(case_ids) if case_ids is not None else None

        def _bg_worker() -> None:
            _execute_chain_archive_run(
                batch_id,
                run_id=run_id,
                started_at=started_at,
                started_mono=started_mono,
                resolved=resolved,
                artifacts=artifacts,
                case_ids=case_ids_tuple,
                trigger_source=trigger_source,
                microbatch_id=microbatch_id,
                effective_upload=effective_upload,
                allowed_prefixes=allowed_prefixes,
                lock_registry=lock_registry,
            )

        t = threading.Thread(
            target=_bg_worker,
            name=f"chain-archive-{batch_id}-{run_id[-6:]}",
            daemon=True,
        )
        with _ACTIVE_ARCHIVE_GUARD:
            if batch_id in _ACTIVE_ARCHIVE_RUNS and _ACTIVE_ARCHIVE_RUNS[batch_id].get("run_id") == run_id:
                _ACTIVE_ARCHIVE_RUNS[batch_id]["thread"] = t
        t.start()
    except Exception:
        _release_active_archive_slot(batch_id, run_id)
        raise

    archive_snapshot = get_chain_archive_status(
        batch_id,
        target_obs_path=resolved.target_obs_path,
        allowed_prefixes=allowed_prefixes,
    )
    return {
        "archive_run_id": run_id,
        "batch_id": batch_id,
        "status": "running",
        "accepted": True,
        "async_mode": True,
        "already_running": False,
        "trigger_source": trigger_source,
        "microbatch_id": microbatch_id,
        "target_obs_path": resolved.target_obs_path,
        "target_source": resolved.source,
        "bucket_lock_key": resolved.bucket_lock_key,
        "eligible_count": archive_snapshot["eligible_count"],
        "candidate_count": 0,
        "added_count": 0,
        "updated_count": 0,
        "skipped_duplicates": 0,
        "excluded_count": archive_snapshot["excluded_count"],
        "failed_count": 0,
        "obs_uploaded": False,
        "obs_upload_status": "running",
        "artifacts": artifacts,
        "progress": archive_snapshot["progress"],
        "error_code": "",
        "error_message": "",
        "archive": archive_snapshot,
    }


def archive_chain_batch(
    batch_id: str,
    *,
    target_obs_path: Any = None,
    target_subdir: Any = None,
    case_ids: Optional[Sequence[str]] = None,
    trigger_source: str = "manual",
    microbatch_id: Optional[str] = None,
    only_final_passed: bool = True,
    upload_to_obs: Optional[bool] = None,
    triggered_by: str = "",
    allowed_prefixes: Sequence[str] | None = None,
    lock_registry: Optional[ArchiveTargetLockRegistry] = None,
) -> dict[str, Any]:
    """Execute final all-passed ``uuid_map`` archiving synchronously under per-batch & per-target locks."""
    if only_final_passed is False:
        raise ChainValidationError(
            "原生链式最终归档强制仅归档全链通过轨迹（only_final_passed=true），禁止混入未通过轨迹"
        )

    with get_connection() as conn:
        batch, _stages, _cases, _latest = _load_batch_snapshot(conn, batch_id)
        if not batch:
            raise KeyError("链式批次不存在")

    resolved = resolve_effective_archive_target(
        batch,
        request_target=target_obs_path,
        request_subdir=target_subdir,
        allowed_prefixes=allowed_prefixes,
        prefer_last_override=(trigger_source in ("manual", "retry")),
    )
    cfg = resolved.archive_config
    effective_upload = bool(cfg.get("upload_to_obs", True)) if upload_to_obs is None else bool(upload_to_obs)

    run_id = f"arch-{uuid.uuid4().hex[:12]}"
    started_at = _utc_now()
    started_mono = time.monotonic()
    artifacts = resolved.artifact_paths(batch_id)
    initial_progress = _make_progress_snapshot(
        archive_run_id=run_id,
        status="running",
        phase="queued",
        percent=2,
        message="正在启动归档任务…",
        started_at=started_at,
        elapsed_ms=0,
    )

    with _ACTIVE_ARCHIVE_GUARD:
        active_meta = _ACTIVE_ARCHIVE_RUNS.get(batch_id)
        if active_meta is not None:
            active_thread = active_meta.get("thread")
            if active_thread is None or active_thread.is_alive():
                raise ArchiveAlreadyRunningError(
                    f"批次 {batch_id} 当前已有归档任务运行中（{active_meta.get('run_id')}），请勿重复提交",
                    batch_id=batch_id,
                    active_run_id=str(active_meta.get("run_id") or ""),
                    target_obs_path=str(active_meta.get("target_obs_path") or ""),
                )
            _ACTIVE_ARCHIVE_RUNS.pop(batch_id, None)
            _ACTIVE_ARCHIVE_BATCHES.discard(batch_id)

        _ACTIVE_ARCHIVE_BATCHES.add(batch_id)
        _ACTIVE_ARCHIVE_RUNS[batch_id] = {
            "run_id": run_id,
            "target_key": resolved.bucket_lock_key,
            "target_obs_path": resolved.target_obs_path,
            "target_source": resolved.source,
            "trigger_source": trigger_source,
            "started_at": started_at,
            "started_mono": started_mono,
            "thread": threading.current_thread(),
        }
        _ACTIVE_ARCHIVE_PROGRESS[batch_id] = dict(initial_progress)

    try:
        _insert_archive_run_row(
            run_id=run_id,
            batch_id=batch_id,
            trigger_source=trigger_source,
            resolved=resolved,
            artifacts=artifacts,
            triggered_by=triggered_by,
            started_at=started_at,
            initial_progress=initial_progress,
        )
    except Exception:
        _release_active_archive_slot(batch_id, run_id)
        raise

    return _execute_chain_archive_run(
        batch_id,
        run_id=run_id,
        started_at=started_at,
        started_mono=started_mono,
        resolved=resolved,
        artifacts=artifacts,
        case_ids=case_ids,
        trigger_source=trigger_source,
        microbatch_id=microbatch_id,
        effective_upload=effective_upload,
        allowed_prefixes=allowed_prefixes,
        lock_registry=lock_registry,
    )


def wait_for_all_archive_tasks(timeout: float = 10.0) -> None:
    """Wait for all active background archive threads to complete (primarily for tests/shutdown)."""
    deadline = time.monotonic() + max(0.1, float(timeout))
    while True:
        with _ACTIVE_ARCHIVE_GUARD:
            threads = [
                meta["thread"]
                for meta in _ACTIVE_ARCHIVE_RUNS.values()
                if isinstance(meta.get("thread"), threading.Thread)
                and meta["thread"] is not threading.current_thread()
                and meta["thread"].is_alive()
            ]
        if not threads:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        for t in threads:
            t.join(timeout=max(0.05, min(0.5, remaining)))


def recover_orphan_archive_runs() -> int:
    """Mark stale ``running`` archive runs interrupted by process restart as ``failed`` (startup-safe)."""
    with _ACTIVE_ARCHIVE_GUARD:
        active_run_ids = {
            str(meta.get("run_id") or "")
            for meta in _ACTIVE_ARCHIVE_RUNS.values()
            if meta.get("run_id")
        }
    now = _utc_now()
    err_msg = "归档任务因服务重启中断，请重新触发归档"
    recovered = 0
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, batch_id, details_json FROM chain_archive_runs WHERE status = 'running'"
        ).fetchall()
        for r in rows:
            rid = str(r["id"])
            bid = str(r["batch_id"])
            if rid in active_run_ids:
                continue
            details = _json_loads(r["details_json"], {})
            if not isinstance(details, dict):
                details = {}
            details["error_code"] = "ARCHIVE_INTERRUPTED_ON_RESTART"
            prog = details.get("progress") if isinstance(details.get("progress"), dict) else {}
            details["progress"] = _make_progress_snapshot(
                archive_run_id=rid,
                status="failed",
                phase="failed",
                percent=int(prog.get("percent") or 0),
                message=err_msg,
                started_at=prog.get("started_at"),
                updated_at=now,
            )
            conn.execute(
                """UPDATE chain_archive_runs
                   SET status='failed', obs_uploaded=0, obs_upload_status='failed',
                       failed_count=CASE WHEN failed_count > 0 THEN failed_count ELSE 1 END,
                       error_message=?, details_json=?, finished_at=?
                   WHERE id=? AND status='running'""",
                (err_msg, json.dumps(details, ensure_ascii=False), now, rid),
            )
            brow = conn.execute(
                "SELECT archive_state_json FROM chain_batches WHERE id=?", (bid,)
            ).fetchone()
            if brow:
                state = _json_loads(brow["archive_state_json"], {})
                if isinstance(state, dict) and (
                    state.get("last_run_id") == rid or state.get("last_status") == "running"
                ):
                    state["last_status"] = "failed"
                    state["last_obs_upload_status"] = "failed"
                    state["last_error"] = err_msg
                    conn.execute(
                        "UPDATE chain_batches SET archive_state_json=?, updated_at=? WHERE id=?",
                        (json.dumps(state, ensure_ascii=False), now, bid),
                    )
            recovered += 1
    return recovered


def is_batch_auto_streaming_enabled(batch: Mapping[str, Any]) -> bool:
    cfg = _extract_batch_archive_config(batch)
    return bool(cfg["enabled"] and cfg["mode"] == "auto_streaming")


def maybe_auto_archive_on_case_pass(batch_id: str, case_id: str) -> Optional[dict[str, Any]]:
    """Scheduler hook: trigger micro-batch streaming archive once unarchived passed count >= threshold."""
    try:
        with _get_batch_auto_lock(batch_id):
            is_active, _, _ = _get_live_archive_state(batch_id)
            if is_active:
                return None
            with get_connection() as conn:
                batch, stages, cases, latest_runs = _load_batch_snapshot(conn, batch_id)
                if not batch or not is_batch_auto_streaming_enabled(batch):
                    return None
                cfg = _extract_batch_archive_config(batch)
                resolved = resolve_effective_archive_target(batch, prefer_last_override=False)
                eligible_cases, _ = evaluate_batch_cases_eligibility(stages, cases, latest_runs)
                unarchived_ids, _ = _find_unarchived_passed_cases(
                    conn, batch_id, resolved.bucket_lock_key, stages, eligible_cases, latest_runs
                )
                mb_size = max(1, int(cfg.get("micro_batch_size") or DEFAULT_MICRO_BATCH_SIZE))
                if len(unarchived_ids) < mb_size:
                    return None
                state = _json_loads(batch.get("archive_state_json"), {})
                seq = int((state or {}).get("microbatch_seq") or 0) + 1
                batch_slice = unarchived_ids[:mb_size]

            return archive_chain_batch(
                batch_id,
                case_ids=batch_slice,
                trigger_source="auto_micro_batch",
                microbatch_id=f"mb-{seq:04d}",
                triggered_by="scheduler",
            )
    except ArchiveAlreadyRunningError:
        return None
    except Exception as exc:
        logger.warning("Auto micro-batch archive hook error for %s/%s: %s", batch_id, case_id, sanitize_secret_text(str(exc)))
        return None


def maybe_auto_flush_on_batch_terminal(batch_id: str) -> Optional[dict[str, Any]]:
    """Scheduler hook: flush all remaining unarchived all-passed cases when batch reaches terminal state."""
    try:
        with _get_batch_auto_lock(batch_id):
            # If an interactive/background archive for this batch is mid-flight, wait for it before flushing leftovers
            with _ACTIVE_ARCHIVE_GUARD:
                active_meta = _ACTIVE_ARCHIVE_RUNS.get(batch_id)
                active_thread = active_meta.get("thread") if active_meta else None
            if (
                isinstance(active_thread, threading.Thread)
                and active_thread is not threading.current_thread()
                and active_thread.is_alive()
            ):
                active_thread.join(timeout=30.0)

            with get_connection() as conn:
                batch, stages, cases, latest_runs = _load_batch_snapshot(conn, batch_id)
                if not batch or not is_batch_auto_streaming_enabled(batch):
                    return None
                if str(batch.get("status") or "") == "cancelled":
                    return None
                resolved = resolve_effective_archive_target(batch, prefer_last_override=False)
                eligible_cases, _ = evaluate_batch_cases_eligibility(stages, cases, latest_runs)
                unarchived_ids, _ = _find_unarchived_passed_cases(
                    conn, batch_id, resolved.bucket_lock_key, stages, eligible_cases, latest_runs
                )
                if not unarchived_ids:
                    return None
                state = _json_loads(batch.get("archive_state_json"), {})
                seq = int((state or {}).get("microbatch_seq") or 0) + 1

            return archive_chain_batch(
                batch_id,
                case_ids=unarchived_ids,
                trigger_source="auto_final_flush",
                microbatch_id=f"flush-{seq:04d}",
                triggered_by="scheduler",
            )
    except ArchiveAlreadyRunningError:
        return None
    except Exception as exc:
        logger.warning("Auto final flush archive hook error for %s: %s", batch_id, sanitize_secret_text(str(exc)))
        return None


__all__ = [
    "ARCHIVE_INDEX_FILENAME",
    "ArchiveAlreadyRunningError",
    "ArchivePathError",
    "ArchiveTargetLockRegistry",
    "ArchiveTrajectoryError",
    "CHAIN_ARCHIVE_INDEX_FORMAT",
    "CHAIN_ARCHIVE_LOCK_REGISTRY",
    "CHAIN_BATCH_MANIFEST_FORMAT",
    "DEFAULT_ARCHIVE_JSONL_FILENAME",
    "DEFAULT_ARCHIVE_OBS_DOWNLOAD_TIMEOUT",
    "DEFAULT_ARCHIVE_OBS_UPLOAD_TIMEOUT",
    "DEFAULT_MICRO_BATCH_SIZE",
    "DEFAULT_UUID_MAP_JSONL_FILENAME",
    "DEFAULT_UUID_MAP_JSON_FILENAME",
    "MAX_MICRO_BATCH_SIZE",
    "ResolvedChainArchiveTarget",
    "VALID_ARCHIVE_STATUSES",
    "VALID_CHAIN_ARCHIVE_MODES",
    "archive_chain_batch",
    "chain_archive_local_root",
    "compute_chain_archive_summary",
    "default_archive_config",
    "default_archive_prefix",
    "evaluate_batch_cases_eligibility",
    "get_allowed_archive_prefixes",
    "get_chain_archive_status",
    "get_obs_downloader",
    "get_obs_uploader",
    "is_batch_auto_streaming_enabled",
    "is_chain_archive_obs_disabled",
    "maybe_auto_archive_on_case_pass",
    "maybe_auto_flush_on_batch_terminal",
    "normalize_and_validate_archive_target",
    "recover_orphan_archive_runs",
    "resolve_effective_archive_target",
    "set_obs_downloader",
    "set_obs_uploader",
    "start_chain_archive_async",
    "validate_and_normalize_archive_config",
    "wait_for_all_archive_tasks",
]
