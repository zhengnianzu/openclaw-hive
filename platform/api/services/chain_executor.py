"""Stage sandbox execution backends for HIVE native chains (TEAM-273).

Provides:
- ``LocalSubprocessStageRunner``: spawns an isolated per-stage temp sandbox workspace
  and runs ``openclaw-task/chain_stage_runner.py`` via subprocess, guaranteeing
  cross-cut artifact persistence (``tasks/<case_id>/<node_id>/attempt-<NNN>/``) and
  immediate sandbox release inside ``finally:`` before returning.
- ``HiveSandboxStageRunner``: prepares stage-specific dual Git sources (TEAM-246) and
  image/model/queue parameters and invokes single-case HIVE sandbox execution when
  running against a live cluster.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sys
import tarfile
import tempfile
import uuid
from typing import Any, Awaitable, Callable, Mapping, Optional
import weakref

from fastapi import HTTPException

from ..core.config import settings
from ..core.database import get_connection
from .chain_contracts import (
    ChainValidationError,
    build_case_node_obs_uri,
    derive_traj_uuid,
    format_attempt_dir,
    is_configured_code_source,
    normalize_chain_code_source,
    qc_scripts_root_dir,
    sanitize_secret_text,
)
from .chain_hive_sandbox import (
    DSH_SCHEME_27_BLUEPRINT,
    resolve_stage_sandbox_bundle_async,
    run_stage_in_hive_sandbox as _run_stage_in_hive_sandbox_impl,
    set_hive_sandbox_client_factory,
)
from .chain_obs_uploader import (
    resolve_obs_upload_mode,
    set_obs_cmd_runner,
    upload_stage_artifacts_to_obs,
)
from .code_repo_sync import (
    DEFAULT_BATCH_MOUNT_DIR,
    DEFAULT_VERIFIER_MOUNT_DIR,
    ReleaseTagAdmissionError,
    ensure_dual_code_sources_ready,
    source_cache_key,
)

_LOOP_SOURCE_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _get_source_sync_lock(cache_key: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = _LOOP_SOURCE_LOCKS.get(loop)
    if locks is None:
        locks = {}
        _LOOP_SOURCE_LOCKS[loop] = locks
    lock = locks.get(cache_key)
    if lock is None:
        lock = asyncio.Lock()
        locks[cache_key] = lock
    return lock


class CodeSourceSyncError(RuntimeError):
    """Fail-closed error raised when remote dual code sources cannot be prepared or unpacked."""

    def __init__(self, message: str, *, error_code: str = "CODE_SOURCE_SYNC_FAILED") -> None:
        super().__init__(message)
        self.error_code = error_code


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def chain_local_mirror_root(batch_id: str) -> Path:
    """Local mirror root for cross-cut OBS artifacts of a chain batch."""
    base = Path(settings.INSTANCE_DIR) / "chains" / batch_id / "obs_mirror"
    base.mkdir(parents=True, exist_ok=True)
    return base


def openclaw_task_runner_path() -> Path:
    """Locate ``modules/02-batch-run/openclaw-task/chain_stage_runner.py``."""
    hive_root = Path(settings.HIVE_ROOT).resolve()
    cand = hive_root.parent / "openclaw-task" / "chain_stage_runner.py"
    if cand.is_file():
        return cand
    # Fallback relative to this file: services -> api -> platform -> openclaw-hive -> 02-batch-run
    _here = Path(__file__).resolve()
    _base = _here.parents[4] if len(_here.parents) > 4 else _here.parents[3]
    cand2 = _base / "openclaw-task" / "chain_stage_runner.py"
    return cand2


@dataclass
class StageExecutionContext:
    batch_id: str
    case_id: str
    stage_index: int
    node_id: str
    attempt: int
    execution_mode: str
    harness_type: str
    specialty: str
    obs_root: str
    stage_obs_uri: str
    traj_uuid: str
    image_name: str
    sandbox_type: str
    sandbox_config_id: Optional[int]
    code_repo_id: Optional[int]
    batch_code_source: dict[str, Any]
    verifier_code_source: dict[str, Any]
    model_slots: dict[str, Any]
    queue_id: str
    verifier_config: dict[str, Any]
    stage_params: dict[str, Any]
    input_spec: dict[str, Any]
    upstream_context: dict[str, Any]
    runner_mode: str = "auto"
    progress_callback: Optional[Callable[[Mapping[str, Any]], None]] = field(
        default=None, repr=False, compare=False
    )


@dataclass
class StageExecutionResult:
    sandbox_id: str
    sandbox_released: bool
    sandbox_released_at: str
    status: str  # pass | reject | error
    verdict: str  # pass | reject | error
    obs_uri: str
    traj_uuid: str
    receipt: dict[str, Any] = field(default_factory=dict)
    logs_text: str = ""
    log_file_path: str = ""
    error_code: str = ""
    error_message: str = ""


StageRunnerCallable = Callable[[StageExecutionContext], Awaitable[StageExecutionResult]]


def _lookup_code_repo_row(repo_id: Optional[int]) -> Optional[dict[str, Any]]:
    if repo_id is None:
        return None
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM code_repos WHERE id = ?", (int(repo_id),)).fetchone()
    if not row:
        raise CodeSourceSyncError(
            f"阶段引用的代码仓 code_repo_id={repo_id} 不存在",
            error_code="CODE_REPO_NOT_FOUND",
        )
    return dict(row)


def _resolve_sandbox_extract_dir(sandbox_workspace: Path, mount_dir: str, *, role: str) -> Path:
    """Resolve an isolated directory strictly inside ``sandbox_workspace`` for unpacking a code tar."""
    ws_root = sandbox_workspace.resolve()
    default_rel = DEFAULT_BATCH_MOUNT_DIR if role == "batch" else DEFAULT_VERIFIER_MOUNT_DIR
    raw = str(mount_dir or "").strip()
    if not raw or raw.startswith("/"):
        rel = default_rel
    else:
        parts = [p for p in raw.replace("\\", "/").split("/") if p]
        if any(p in (".", "..") for p in parts):
            raise CodeSourceSyncError(
                f"{role} 挂载目录不允许路径穿越: {raw!r}",
                error_code="CODE_SOURCE_MOUNT_INVALID",
            )
        rel = "/".join(parts) or default_rel
    target = (ws_root / rel).resolve()
    if not target.is_relative_to(ws_root):
        raise CodeSourceSyncError(
            f"{role} 挂载目录越出沙箱工作区: {raw!r}",
            error_code="CODE_SOURCE_MOUNT_INVALID",
        )
    return target


def _safe_extract_tar_strip_top(tar_path: Path, dest_dir: Path) -> Path:
    """Safely unpack a code tar into ``dest_dir``, stripping the single top-level directory prefix."""
    if not tar_path.is_file():
        raise CodeSourceSyncError(f"代码打包产物不存在: {tar_path}", error_code="CODE_TAR_MISSING")
    dest_root = dest_dir.resolve()
    if dest_root.exists():
        shutil.rmtree(dest_root, ignore_errors=True)
    dest_root.mkdir(parents=True, exist_ok=True)

    try:
        with tarfile.open(tar_path, "r:*") as tf:
            members = tf.getmembers()
            # Determine whether all entries share a single top-level directory (standard git archive / obs tar layout)
            top_components: set[str] = set()
            for member in members:
                if member.isdev() or member.isfifo():
                    raise CodeSourceSyncError(f"代码包包含非法特殊文件: {member.name}", error_code="CODE_TAR_UNSAFE")
                norm_parts = [p for p in PurePosixPath(member.name.replace("\\", "/")).parts if p not in ("", ".")]
                if not norm_parts:
                    continue
                if member.name.startswith("/") or any(p == ".." for p in norm_parts):
                    raise CodeSourceSyncError(f"代码包包含越界路径: {member.name}", error_code="CODE_TAR_UNSAFE")
                top_components.add(norm_parts[0])

            strip_prefix = len(top_components) == 1 and any(
                len([p for p in PurePosixPath(m.name.replace("\\", "/")).parts if p not in ("", ".")]) >= 1
                and m.isdir()
                for m in members
            )
            # Even when git archive omits explicit root dir entry, all files share `<content_dir>/...`
            if not strip_prefix and len(top_components) == 1:
                only_top = next(iter(top_components))
                if all(
                    len([p for p in PurePosixPath(m.name.replace("\\", "/")).parts if p not in ("", ".")]) >= 2
                    for m in members
                    if [p for p in PurePosixPath(m.name.replace("\\", "/")).parts if p not in ("", ".")]
                ) and only_top:
                    strip_prefix = True

            for member in members:
                norm_parts = [p for p in PurePosixPath(member.name.replace("\\", "/")).parts if p not in ("", ".")]
                if not norm_parts:
                    continue
                rel_parts = norm_parts[1:] if strip_prefix else norm_parts
                if not rel_parts:
                    continue
                if any(p in ("", ".", "..") for p in rel_parts):
                    raise CodeSourceSyncError(f"代码包成员路径非法: {member.name}", error_code="CODE_TAR_UNSAFE")
                target = (dest_root / Path(*rel_parts)).resolve()
                if not target.is_relative_to(dest_root):
                    raise CodeSourceSyncError(f"代码包解压越界: {member.name}", error_code="CODE_TAR_UNSAFE")

                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src_fp = tf.extractfile(member)
                    if src_fp is None:
                        continue
                    with src_fp, target.open("wb") as out_fp:
                        shutil.copyfileobj(src_fp, out_fp)
                    try:
                        os.chmod(target, member.mode & 0o755)
                    except OSError:
                        pass
                elif member.issym():
                    link_target = (target.parent / member.linkname).resolve()
                    if not link_target.is_relative_to(dest_root):
                        raise CodeSourceSyncError(
                            f"代码包软链越界: {member.name} -> {member.linkname}",
                            error_code="CODE_TAR_UNSAFE",
                        )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    os.symlink(member.linkname, target)
                elif member.islnk():
                    link_parts = [p for p in PurePosixPath(member.linkname.replace("\\", "/")).parts if p not in ("", ".")]
                    if strip_prefix and len(link_parts) > 1:
                        link_parts = link_parts[1:]
                    if not link_parts or any(p in ("", ".", "..") for p in link_parts):
                        raise CodeSourceSyncError(f"代码包硬链非法: {member.name}", error_code="CODE_TAR_UNSAFE")
                    link_target = (dest_root / Path(*link_parts)).resolve()
                    if not link_target.is_relative_to(dest_root) or not link_target.is_file():
                        raise CodeSourceSyncError(f"代码包硬链目标越界或缺失: {member.name}", error_code="CODE_TAR_UNSAFE")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(link_target, target)
    except CodeSourceSyncError:
        raise
    except (tarfile.TarError, OSError) as exc:
        raise CodeSourceSyncError(f"代码包解包失败 ({tar_path.name}): {exc}", error_code="CODE_TAR_EXTRACT_FAILED") from exc

    return dest_root


def _locate_unpacked_chain_runner(batch_dir: Path) -> Optional[Path]:
    for rel in (
        "chain_stage_runner.py",
        "modules/02-batch-run/openclaw-task/chain_stage_runner.py",
    ):
        cand = (batch_dir / rel).resolve()
        if cand.is_relative_to(batch_dir.resolve()) and cand.is_file():
            return cand
    return None


async def _prepare_stage_dual_code_sources(
    ctx: StageExecutionContext,
    sandbox_workspace: Path,
) -> dict[str, Any]:
    """Pull & unpack explicitly configured ``batch_code_source`` / ``verifier_code_source`` (Fail-Closed).

    When neither source nor ``code_repo_id`` is configured, returns ``configured=False`` so
    default local host execution stays 100% backward-compatible.
    """
    try:
        batch_src = (
            normalize_chain_code_source(ctx.batch_code_source, label="batch_code_source")
            if is_configured_code_source(ctx.batch_code_source)
            else None
        )
        verifier_src = (
            normalize_chain_code_source(ctx.verifier_code_source, label="verifier_code_source")
            if is_configured_code_source(ctx.verifier_code_source)
            else None
        )
    except ChainValidationError as exc:
        raise CodeSourceSyncError(str(exc), error_code="CODE_SOURCE_INVALID") from exc

    eff_batch_repo_id = (batch_src or {}).get("code_repo_id") or ctx.code_repo_id
    eff_verifier_repo_id = (verifier_src or {}).get("code_repo_id")
    batch_db_row = _lookup_code_repo_row(eff_batch_repo_id)
    verifier_db_row = _lookup_code_repo_row(eff_verifier_repo_id)

    if not (batch_src or verifier_src or batch_db_row or verifier_db_row):
        return {
            "configured": False,
            "batch_dir": "",
            "verifier_dir": "",
            "runner_script": None,
            "provenance": {},
        }

    lock_keys: list[str] = []
    if batch_src:
        batch_lock_spec = {**(batch_db_row or {}), **batch_src}
        if not batch_lock_spec.get("repo_url") and batch_lock_spec.get("obs_path"):
            batch_lock_spec["source_type"] = "obs"
        lock_keys.append(f"batch:{source_cache_key(batch_lock_spec, role='batch')}")
    elif batch_db_row:
        lock_keys.append(f"repo:{batch_db_row.get('name')}:{batch_db_row.get('version')}")
    if verifier_src:
        ver_lock_spec = {**(verifier_db_row or {}), **verifier_src}
        if not ver_lock_spec.get("repo_url") and ver_lock_spec.get("obs_path"):
            ver_lock_spec["source_type"] = "obs"
        lock_keys.append(f"verifier:{source_cache_key(ver_lock_spec, role='verifier')}")
    elif verifier_db_row:
        lock_keys.append(f"repo:{verifier_db_row.get('name')}:{verifier_db_row.get('version')}")

    try:
        async with AsyncExitStack() as stack:
            for key in sorted(set(lock_keys)):
                await stack.enter_async_context(_get_source_sync_lock(key))
            dual_res = await ensure_dual_code_sources_ready(
                batch_source=batch_src,
                verifier_source=verifier_src,
                batch_db_repo=batch_db_row,
                verifier_db_repo=verifier_db_row,
                workspace=str(sandbox_workspace),
                sandbox_type=ctx.sandbox_type or "linux",
            )
    except ReleaseTagAdmissionError as exc:
        raise CodeSourceSyncError(str(exc), error_code=exc.code or "RELEASE_TAG_ADMISSION_FAILED") from exc
    except HTTPException as exc:
        detail = sanitize_secret_text(str(exc.detail or exc))
        code = "RELEASE_TAG_ADMISSION_FAILED" if "release-tag" in detail.lower() else "CODE_SOURCE_SYNC_FAILED"
        raise CodeSourceSyncError(detail, error_code=code) from exc
    except Exception as exc:
        raise CodeSourceSyncError(
            sanitize_secret_text(f"双代码源拉取失败: {type(exc).__name__}: {exc}"),
            error_code="CODE_SOURCE_SYNC_FAILED",
        ) from exc

    batch_dir_str = ""
    verifier_dir_str = ""
    unpacked_runner: Optional[Path] = None
    provenance: dict[str, Any] = {"isolated": bool(dual_res.get("isolated"))}

    batch_info = dual_res.get("batch")
    if batch_info:
        batch_mount_raw = (batch_src or {}).get("mount_dir") or DEFAULT_BATCH_MOUNT_DIR
        batch_extract_dir = _resolve_sandbox_extract_dir(sandbox_workspace, batch_mount_raw, role="batch")
        await asyncio.to_thread(_safe_extract_tar_strip_top, Path(batch_info["tar_path"]), batch_extract_dir)
        batch_dir_str = str(batch_extract_dir)
        unpacked_runner = _locate_unpacked_chain_runner(batch_extract_dir)
        batch_prov: dict[str, Any] = {
            "dir": batch_dir_str,
            "commit": batch_info.get("commit") or "",
            "ref": batch_info.get("ref") or "",
            "full_ref": batch_info.get("full_ref") or "",
            "ref_kind": batch_info.get("ref_kind") or "",
            "subdir": batch_info.get("subdir") or "",
            "is_annotated_tag": bool(batch_info.get("is_annotated_tag", False)),
            "already_exists": bool(batch_info.get("already_exists", False)),
            "runner_override": str(unpacked_runner) if unpacked_runner else "",
        }
        if batch_info.get("obs_path"):
            batch_prov["obs_path"] = batch_info["obs_path"]
        if batch_info.get("obs_version"):
            batch_prov["obs_version"] = batch_info["obs_version"]
        if batch_info.get("code_repo_id") not in (None, ""):
            batch_prov["code_repo_id"] = batch_info["code_repo_id"]
        if batch_info.get("cache_key"):
            batch_prov["cache_key"] = batch_info["cache_key"]
        provenance["batch"] = batch_prov

    verifier_info = dual_res.get("verifier")
    if verifier_info:
        verifier_mount_raw = (verifier_src or {}).get("mount_dir") or DEFAULT_VERIFIER_MOUNT_DIR
        verifier_extract_dir = _resolve_sandbox_extract_dir(sandbox_workspace, verifier_mount_raw, role="verifier")
        await asyncio.to_thread(_safe_extract_tar_strip_top, Path(verifier_info["tar_path"]), verifier_extract_dir)
        verifier_dir_str = str(verifier_extract_dir)
        provenance["verifier"] = {
            "dir": verifier_dir_str,
            "commit": verifier_info.get("commit") or "",
            "ref": verifier_info.get("ref") or "",
            "full_ref": verifier_info.get("full_ref") or "",
            "ref_kind": verifier_info.get("ref_kind") or "",
            "subdir": verifier_info.get("subdir") or "",
            "is_annotated_tag": bool(verifier_info.get("is_annotated_tag", False)),
            "already_exists": bool(verifier_info.get("already_exists", False)),
        }

    return {
        "configured": True,
        "batch_dir": batch_dir_str,
        "verifier_dir": verifier_dir_str,
        "runner_script": unpacked_runner,
        "provenance": provenance,
    }


def _resolve_effective_verifier_dir(
    ctx: StageExecutionContext,
    *,
    unpacked_verifier_dir: str = "",
) -> str:
    # Unpacked remote verifier_code_source always takes highest priority over local host directories.
    if str(unpacked_verifier_dir or "").strip():
        return str(unpacked_verifier_dir).strip()
    explicit = str((ctx.verifier_config or {}).get("verifier_dir") or "").strip()
    if explicit:
        return explicit
    # Default local mode: if stage specified a verifier_script_ref/qc_script_ref or enabled inline QC steps, expose repo qc_scripts
    vcfg = ctx.verifier_config or {}
    script_ref = str(
        vcfg.get("verifier_script_ref")
        or vcfg.get("qc_script_ref")
        or ""
    ).strip()
    advanced_qc = bool(
        vcfg.get("enable_model_qc") or vcfg.get("enable_step_mask") or vcfg.get("enable_format_filter")
    )
    if script_ref or advanced_qc:
        qc_dir = qc_scripts_root_dir()
        if qc_dir is not None:
            return str(qc_dir)
    env_dir = str(os.environ.get("VERIFIER_CODE_DIR") or "").strip()
    if env_dir:
        return env_dir
    return ""


def _persist_code_sync_failure_artifacts(
    *,
    mirror_root: Path,
    ctx: StageExecutionContext,
    sandbox_id: str,
    error_code: str,
    error_message: str,
) -> tuple[dict[str, Any], str]:
    attempt_dir = format_attempt_dir(ctx.attempt)
    stage_artifact_dir = mirror_root / "tasks" / ctx.case_id / ctx.node_id / attempt_dir
    stage_artifact_dir.mkdir(parents=True, exist_ok=True)
    log_file = stage_artifact_dir / "stage.log"
    log_text = (
        f"[stage] START batch={ctx.batch_id} case={ctx.case_id} stage={ctx.stage_index}:{ctx.node_id} "
        f"attempt={ctx.attempt} sandbox_id={sandbox_id}\n"
        f"[code-sync] FAIL-CLOSED error_code={error_code}: {error_message}\n"
    )
    log_file.write_text(log_text, encoding="utf-8")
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
        "image_name": ctx.image_name,
        "status": "failed",
        "decision": "error",
        "stages": {
            "code_sync": {
                "status": "failed",
                "error_code": error_code,
                "error": error_message,
            }
        },
        "outputs": {},
        "error": error_code,
        "error_message": error_message,
        "log_file": str(log_file),
    }
    (stage_artifact_dir / "result.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return receipt, str(log_file)


async def run_stage_in_local_sandbox(ctx: StageExecutionContext) -> StageExecutionResult:
    """Execute one per-case stage in an isolated local sandbox subprocess and immediately release it."""
    short_token = uuid.uuid4().hex[:8]
    sandbox_id = f"sbx-{ctx.node_id}-s{ctx.stage_index}-a{ctx.attempt}-{short_token}"
    mirror_root = chain_local_mirror_root(ctx.batch_id)
    sandbox_dir = Path(tempfile.mkdtemp(prefix=f"hive_chain_{sandbox_id}_"))
    spec_file = sandbox_dir / "stage_spec.json"
    sandbox_workspace = sandbox_dir / "workspace"
    sandbox_workspace.mkdir(parents=True, exist_ok=True)

    timeout_sec = max(5, min(36000, int((ctx.stage_params or {}).get("timeout_seconds") or 600)))
    stdout_text = ""
    stderr_text = ""
    returncode = -1
    proc_error = ""
    code_sync_error: Optional[CodeSourceSyncError] = None
    code_provenance: dict[str, Any] = {}

    try:
        try:
            code_sync = await _prepare_stage_dual_code_sources(ctx, sandbox_workspace)
        except CodeSourceSyncError as exc:
            code_sync_error = exc
        else:
            code_provenance = dict(code_sync.get("provenance") or {})
            runner_script = code_sync["runner_script"] or openclaw_task_runner_path()
            effective_batch_dir = code_sync["batch_dir"] or str(runner_script.parent)
            verifier_dir = _resolve_effective_verifier_dir(
                ctx, unpacked_verifier_dir=code_sync["verifier_dir"]
            )
            eff_verifier_cfg = dict(ctx.verifier_config or {})
            if code_sync["verifier_dir"]:
                eff_verifier_cfg["verifier_dir"] = code_sync["verifier_dir"]
            elif verifier_dir and not eff_verifier_cfg.get("verifier_dir"):
                eff_verifier_cfg["verifier_dir"] = verifier_dir

            spec_payload = {
                "batch_id": ctx.batch_id,
                "case_id": ctx.case_id,
                "stage_index": ctx.stage_index,
                "node_id": ctx.node_id,
                "attempt": ctx.attempt,
                "execution_mode": ctx.execution_mode,
                "harness_type": ctx.harness_type,
                "specialty": ctx.specialty,
                "image_name": ctx.image_name,
                "sandbox_type": ctx.sandbox_type,
                "queue_id": ctx.queue_id,
                "sandbox_id": sandbox_id,
                "obs_root": ctx.obs_root,
                "stage_obs_uri": ctx.stage_obs_uri.rstrip("/"),
                "traj_uuid": ctx.traj_uuid,
                "local_artifact_root": str(mirror_root),
                "sandbox_workspace": str(sandbox_workspace),
                "batch_code_source": ctx.batch_code_source,
                "verifier_code_source": ctx.verifier_code_source,
                "resolved_batch_code_dir": effective_batch_dir,
                "resolved_verifier_code_dir": verifier_dir,
                "code_sources_provenance": code_provenance,
                "model_slots": ctx.model_slots,
                "verifier_config": eff_verifier_cfg,
                "stage_params": ctx.stage_params,
                "input_spec": ctx.input_spec,
                "upstream_context": ctx.upstream_context,
            }
            spec_file.write_text(json.dumps(spec_payload, ensure_ascii=False, indent=2), encoding="utf-8")

            env = os.environ.copy()
            env["BATCH_CODE_DIR"] = effective_batch_dir
            if verifier_dir:
                env["VERIFIER_CODE_DIR"] = verifier_dir
            else:
                env.pop("VERIFIER_CODE_DIR", None)
            # TEAM-296: For local_sandbox runs with Model QC enabled, resolve qc/main runtime keys into an
            # ephemeral 0600 routes file inside sandbox_dir (unconditionally wiped in finally:), zero secret leakage.
            if bool(eff_verifier_cfg.get("enable_model_qc")):
                qc_bundle = await resolve_stage_sandbox_bundle_async(ctx, sandbox_suffix=short_token)
                local_routes_file = sandbox_dir / "user_proxy_model.json"
                fd_r = os.open(local_routes_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd_r, "w", encoding="utf-8") as fp_r:
                    json.dump(qc_bundle.user_proxy_model, fp_r, ensure_ascii=False, indent=2)
                env["INLINE_QC_MODEL_ROUTES"] = str(local_routes_file)
            env["HIVE_CHAIN_SANDBOX_ID"] = sandbox_id
            env["HIVE_CHAIN_BATCH_ID"] = ctx.batch_id
            env["HIVE_CHAIN_CASE_ID"] = ctx.case_id
            env["HIVE_CHAIN_NODE_ID"] = ctx.node_id
            env["HIVE_CHAIN_STAGE_INDEX"] = str(ctx.stage_index)
            env["HIVE_CHAIN_ATTEMPT"] = str(ctx.attempt)

            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                str(runner_script),
                "--stage-spec",
                str(spec_file),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(sandbox_workspace),
                env=env,
            )
            try:
                raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
                returncode = int(proc.returncode or 0)
                stdout_text = sanitize_secret_text(raw_out.decode("utf-8", errors="replace"))
                stderr_text = sanitize_secret_text(raw_err.decode("utf-8", errors="replace"))
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                returncode = -9
                proc_error = f"阶段执行超时 ({timeout_sec}s)"
            except asyncio.CancelledError:
                proc.kill()
                await proc.communicate()
                raise
    finally:
        # HARD REQUIREMENT: release sandbox immediately after artifact flush and BEFORE returning!
        shutil.rmtree(sandbox_dir, ignore_errors=True)
        released_at = _utc_now_iso()

    if code_sync_error is not None:
        err_msg = sanitize_secret_text(str(code_sync_error))
        fail_receipt, fail_log_path = _persist_code_sync_failure_artifacts(
            mirror_root=mirror_root,
            ctx=ctx,
            sandbox_id=sandbox_id,
            error_code=code_sync_error.error_code,
            error_message=err_msg,
        )
        return StageExecutionResult(
            sandbox_id=sandbox_id,
            sandbox_released=True,
            sandbox_released_at=released_at,
            status="error",
            verdict="error",
            obs_uri=ctx.stage_obs_uri.rstrip("/") + "/",
            traj_uuid=ctx.traj_uuid,
            receipt=fail_receipt,
            logs_text=Path(fail_log_path).read_text(encoding="utf-8", errors="replace"),
            log_file_path=fail_log_path,
            error_code=code_sync_error.error_code,
            error_message=err_msg,
        )

    attempt_dir = format_attempt_dir(ctx.attempt)
    stage_artifact_dir = mirror_root / "tasks" / ctx.case_id / ctx.node_id / attempt_dir
    receipt_file = stage_artifact_dir / "result.json"
    log_file = stage_artifact_dir / "stage.log"

    receipt: dict[str, Any] = {}
    if receipt_file.is_file():
        try:
            receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            receipt = {}
    if receipt and code_provenance and not receipt.get("code_sources_provenance"):
        receipt["code_sources_provenance"] = code_provenance

    logs_text = ""
    if log_file.is_file():
        try:
            logs_text = sanitize_secret_text(log_file.read_text(encoding="utf-8", errors="replace")[-16000:])
        except OSError:
            logs_text = ""
    if stderr_text:
        logs_text = (logs_text + "\n[stderr]\n" + stderr_text[-4000:]).strip()
    if not logs_text and stdout_text:
        logs_text = stdout_text[-4000:]

    if proc_error:
        verdict = "error"
        error_code = "STAGE_TIMEOUT"
        error_message = proc_error
    elif receipt:
        raw_dec = str(receipt.get("decision") or "error").strip().lower()
        verdict = raw_dec if raw_dec in ("pass", "reject", "error") else "error"
        error_code = str(receipt.get("error") or "")
        error_message = str(receipt.get("error_message") or "")
    elif returncode != 0:
        verdict = "error"
        error_code = "RUNNER_NONZERO_EXIT"
        error_message = (stderr_text or stdout_text or f"runner exit={returncode}")[:500]
    else:
        verdict = "error"
        error_code = "RECEIPT_MISSING"
        error_message = "沙箱退出但未生成 result.json 收据"

    # Optional real OBS artifact sync when opted in for local_sandbox (CHAIN_OBS_UPLOAD=1 or stage_params.obs_upload)
    upload_mode = resolve_obs_upload_mode(
        effective_runner_mode="local_sandbox",
        stage_params=ctx.stage_params,
    )
    if upload_mode != "disabled" and stage_artifact_dir.is_dir():
        case_index_local = mirror_root / "tasks" / ctx.case_id / "case_index.json"
        case_index_obs_uri = f"{ctx.obs_root.rstrip('/')}/tasks/{ctx.case_id}/case_index.json"
        upload_report = await upload_stage_artifacts_to_obs(
            stage_artifact_dir=stage_artifact_dir,
            stage_obs_uri=ctx.stage_obs_uri,
            case_index_local_path=case_index_local if case_index_local.is_file() else None,
            case_index_obs_uri=case_index_obs_uri,
            upload_mode=upload_mode,
        )
        if receipt:
            receipt["obs_upload"] = upload_report.to_dict()
            try:
                receipt_file.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except OSError:
                pass
        if upload_mode == "required" and upload_report.status != "succeeded":
            verdict = "error"
            error_code = upload_report.error_code or "OBS_UPLOAD_FAILED"
            error_message = upload_report.error or "阶段产物上传 OBS 失败"

    return StageExecutionResult(
        sandbox_id=sandbox_id,
        sandbox_released=True,
        sandbox_released_at=released_at,
        status=verdict,
        verdict=verdict,
        obs_uri=ctx.stage_obs_uri.rstrip("/") + "/",
        traj_uuid=ctx.traj_uuid,
        receipt=receipt,
        logs_text=logs_text,
        log_file_path=str(log_file) if log_file.is_file() else "",
        error_code=error_code,
        error_message=error_message,
    )


async def run_stage_in_hive_sandbox(ctx: StageExecutionContext) -> StageExecutionResult:
    """Execute one per-case stage in a real HIVE / Omni-Env cluster sandbox (TEAM-278 / TEAM-294)."""
    mirror_root = chain_local_mirror_root(ctx.batch_id)
    openclaw_task_dir = openclaw_task_runner_path().parent
    outcome = await _run_stage_in_hive_sandbox_impl(
        ctx,
        mirror_root=mirror_root,
        prepare_dual_code_sources_fn=_prepare_stage_dual_code_sources,
        openclaw_task_dir=openclaw_task_dir,
        on_progress=ctx.progress_callback,
    )
    verdict = str(outcome.get("verdict") or "error")
    return StageExecutionResult(
        sandbox_id=str(outcome.get("sandbox_id") or ""),
        sandbox_released=bool(outcome.get("sandbox_released", True)),
        sandbox_released_at=str(outcome.get("sandbox_released_at") or _utc_now_iso()),
        status=verdict,
        verdict=verdict,
        obs_uri=ctx.stage_obs_uri.rstrip("/") + "/",
        traj_uuid=ctx.traj_uuid,
        receipt=dict(outcome.get("receipt") or {}),
        logs_text=str(outcome.get("logs_text") or ""),
        log_file_path=str(outcome.get("log_file_path") or ""),
        error_code=str(outcome.get("error_code") or ""),
        error_message=str(outcome.get("error_message") or ""),
    )


def resolve_effective_runner_mode(requested_mode: str = "auto") -> str:
    """Resolve effective stage runner mode from stage/batch mode and cluster environment.

    Precedence:
    1. Explicit ``runner_mode`` (``hive_sandbox`` / ``local_sandbox``);
    2. ``CHAIN_RUNNER_MODE`` environment variable;
    3. ``hive_sandbox`` when a cluster controlplane URL env var is configured
       (``CHAIN_CONTROLPLANE_URL`` / ``OMNI_ENV_CONTROLPLANE_URL`` / ``HIVE_CONTROLPLANE_URL``);
    4. ``local_sandbox`` (offline default).
    """
    requested = str(requested_mode or "auto").strip().lower() or "auto"
    if requested != "auto":
        return requested
    env_mode = str(os.environ.get("CHAIN_RUNNER_MODE") or "").strip().lower()
    if env_mode and env_mode != "auto":
        return env_mode
    if any(
        str(os.environ.get(var) or "").strip()
        for var in ("CHAIN_CONTROLPLANE_URL", "OMNI_ENV_CONTROLPLANE_URL", "HIVE_CONTROLPLANE_URL")
    ):
        return "hive_sandbox"
    return "local_sandbox"


async def default_stage_runner(ctx: StageExecutionContext) -> StageExecutionResult:
    """Route execution to local isolated sandbox or real HIVE cluster sandbox based on mode."""
    effective = resolve_effective_runner_mode(ctx.runner_mode)

    if effective == "hive_sandbox":
        return await run_stage_in_hive_sandbox(ctx)
    return await run_stage_in_local_sandbox(ctx)


def list_stage_local_artifacts(batch_id: str, case_id: str, node_id: str, attempt: int) -> list[dict[str, Any]]:
    """List locally persisted cross-cut artifacts for a specific (case, node, attempt)."""
    mirror_root = chain_local_mirror_root(batch_id)
    stage_dir = (mirror_root / "tasks" / case_id / node_id / format_attempt_dir(attempt)).resolve()
    if not stage_dir.is_relative_to(mirror_root.resolve()) or not stage_dir.is_dir():
        return []
    files: list[dict[str, Any]] = []
    for p in sorted(stage_dir.rglob("*")):
        if p.is_file():
            rel = p.relative_to(stage_dir).as_posix()
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            files.append({"path": rel, "size": size})
    return files


def read_local_case_index(batch_id: str, case_id: str) -> Optional[dict[str, Any]]:
    """Read locally persisted ``tasks/<case_id>/case_index.json`` if available."""
    mirror_root = chain_local_mirror_root(batch_id)
    index_file = (mirror_root / "tasks" / case_id / "case_index.json").resolve()
    if not index_file.is_relative_to(mirror_root.resolve()) or not index_file.is_file():
        return None
    try:
        return json.loads(index_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
