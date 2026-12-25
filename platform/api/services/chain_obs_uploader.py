"""Real OBS artifact uploader & verifier for HIVE native chains (TEAM-278).

Uploads cross-cut stage artifacts written to the local mirror directory:
- ``tasks/<case_id>/<node_id>/attempt-<NNN>/`` (Checkpoint 1 ``checkpoint-rollout.json``,
  ``rollout/trajectory.json``, ``rollout/workspace/...``, ``qc_report.json``,
  ``result.json``, ``node_meta.json``, ``stage_context.json``, ``stage.log``)
- ``tasks/<case_id>/case_index.json``

Security & reliability guarantees:
- ZERO credentials in CLI argv (never passes ``-i=...`` or ``-k=...`` to ``obsutil``);
  runtime credentials from env/settings are written strictly to a ``0600`` ephemeral
  config file inside a temp directory and removed unconditionally in ``finally:``.
- Redacts Huawei OBS AK/SK and bearer/API tokens from all command outputs and errors.
- Verifies uploaded objects via ``obsutil ls`` and returns structured upload metadata.
- Cleanly injectable async command runner for 100% offline unit testing.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from typing import Any, Awaitable, Callable, Iterator, Mapping, Optional, Sequence
import weakref

from ..core.config import settings
from .chain_contracts import sanitize_secret_text, validate_obs_uri

DEFAULT_OBS_UPLOAD_TIMEOUT = 300
DEFAULT_OBS_VERIFY_TIMEOUT = 60
DEFAULT_OBS_UPLOAD_CONCURRENCY = 16

_OBS_SEM_LOCK = threading.Lock()
_OBS_LOOP_SEMS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[int, asyncio.Semaphore]]" = (
    weakref.WeakKeyDictionary()
)


def _get_obs_upload_semaphore() -> Optional[asyncio.Semaphore]:
    raw = str(os.environ.get("CHAIN_OBS_UPLOAD_CONCURRENCY") or "").strip()
    if raw:
        try:
            limit = int(raw)
        except ValueError:
            limit = DEFAULT_OBS_UPLOAD_CONCURRENCY
    else:
        limit = DEFAULT_OBS_UPLOAD_CONCURRENCY
    if limit <= 0:
        return None
    loop = asyncio.get_running_loop()
    with _OBS_SEM_LOCK:
        per_loop = _OBS_LOOP_SEMS.get(loop)
        if per_loop is None:
            per_loop = {}
            _OBS_LOOP_SEMS[loop] = per_loop
        sem = per_loop.get(limit)
        if sem is None:
            sem = asyncio.Semaphore(limit)
            per_loop[limit] = sem
        return sem

# Async runner signature: (args_without_binary, timeout_seconds) -> (returncode, stdout, stderr)
ObsCmdRunner = Callable[[Sequence[str], int], Awaitable[tuple[int, str, str]]]

_OBS_CMD_RUNNER: Optional[ObsCmdRunner] = None

_EXTRA_OBS_SECRET_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9])HPUA[0-9A-Za-z]{10,}"),
    re.compile(r"(?i)(?:^|\s)-[ik]=\S+"),
    re.compile(r"(?i)\b(ak|sk|access_key|secret_key|obs_ak|obs_sk)\s*[:=]\s*\S+"),
)


@dataclass
class ObsRuntimeCredentials:
    ak: str = ""
    sk: str = ""
    endpoint: str = ""
    config_file: str = ""

    @property
    def has_inline_ak_sk(self) -> bool:
        return bool(self.ak and self.sk)

    @property
    def is_configured(self) -> bool:
        return bool(self.config_file or self.has_inline_ak_sk)


@dataclass
class ObsUploadReport:
    enabled: bool
    status: str  # succeeded | failed | skipped
    mode: str  # required | best_effort | disabled
    stage_obs_uri: str
    case_index_obs_uri: str = ""
    uploaded_files: list[str] = field(default_factory=list)
    verified_objects: list[str] = field(default_factory=list)
    verified_count: int = 0
    missing_expected: list[str] = field(default_factory=list)
    elapsed_ms: int = 0
    uploaded_at: str = ""
    error_code: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "status": self.status,
            "mode": self.mode,
            "stage_obs_uri": self.stage_obs_uri,
            "case_index_obs_uri": self.case_index_obs_uri,
            "uploaded_files": list(self.uploaded_files),
            "verified_objects": list(self.verified_objects),
            "verified_count": int(self.verified_count),
            "missing_expected": list(self.missing_expected),
            "elapsed_ms": int(self.elapsed_ms),
            "uploaded_at": self.uploaded_at,
            "error_code": self.error_code,
            "error": self.error,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def redact_obs_text(text: str) -> str:
    """Redact OBS AK/SK, CLI credential flags, and generic tokens before logging/persisting."""
    cleaned = sanitize_secret_text(str(text or ""))
    for pat in _EXTRA_OBS_SECRET_PATTERNS:
        cleaned = pat.sub("[REDACTED]", cleaned)
    return cleaned


def set_obs_cmd_runner(runner: Optional[ObsCmdRunner]) -> None:
    """Override the async ``obsutil`` command runner (pass None to restore default)."""
    global _OBS_CMD_RUNNER
    _OBS_CMD_RUNNER = runner


def get_obs_cmd_runner() -> ObsCmdRunner:
    return _OBS_CMD_RUNNER if _OBS_CMD_RUNNER is not None else default_obs_cmd_runner


def resolve_obsutil_binary(override: Optional[str] = None) -> str:
    """Locate an executable ``obsutil`` binary without exposing credentials."""
    candidates = [
        override,
        os.environ.get("CHAIN_OBSUTIL_PATH"),
        os.environ.get("OBSUTIL_PATH"),
        getattr(settings, "OBSUTIL_PATH", ""),
        shutil.which("obsutil"),
        "/usr/local/bin/obsutil",
        os.path.expanduser("~/.local/opt/obsutil/obsutil"),
        os.path.expanduser("~/.local/bin/obsutil"),
        os.path.expanduser("~/obsutil/obsutil"),
    ]
    for cand in candidates:
        text = str(cand or "").strip()
        if not text:
            continue
        if os.path.isfile(text) and os.access(text, os.X_OK):
            return text
    return ""


def resolve_obs_runtime_credentials(
    *,
    endpoint_override: str = "",
    config_file_override: str = "",
) -> ObsRuntimeCredentials:
    """Resolve OBS runtime credentials from environment or HIVE settings (never persisted)."""
    cfg_path = (
        str(config_file_override or "").strip()
        or str(os.environ.get("CHAIN_OBSUTIL_CONFIG_PATH") or "").strip()
        or str(os.environ.get("OBSUTIL_CONFIG_PATH") or "").strip()
    )
    if cfg_path and os.path.isfile(cfg_path):
        return ObsRuntimeCredentials(
            endpoint=str(endpoint_override or os.environ.get("OBS_ENDPOINT") or getattr(settings, "EK", "") or "").strip(),
            config_file=cfg_path,
        )

    ak = (
        str(os.environ.get("CHAIN_OBS_AK") or "").strip()
        or str(os.environ.get("OBS_AK") or "").strip()
        or str(os.environ.get("HIVE_OBS_AK") or "").strip()
        or str(os.environ.get("OBS_ACCESS_KEY_ID") or "").strip()
        or str(os.environ.get("IK") or "").strip()
        or str(getattr(settings, "IK", "") or "").strip()
    )
    sk = (
        str(os.environ.get("CHAIN_OBS_SK") or "").strip()
        or str(os.environ.get("OBS_SK") or "").strip()
        or str(os.environ.get("HIVE_OBS_SK") or "").strip()
        or str(os.environ.get("OBS_SECRET_ACCESS_KEY") or "").strip()
        or str(os.environ.get("KK") or "").strip()
        or str(getattr(settings, "KK", "") or "").strip()
    )
    endpoint = (
        str(endpoint_override or "").strip()
        or str(os.environ.get("CHAIN_OBS_ENDPOINT") or "").strip()
        or str(os.environ.get("OBS_ENDPOINT") or "").strip()
        or str(os.environ.get("HIVE_OBS_ENDPOINT") or "").strip()
        or str(os.environ.get("EK") or "").strip()
        or str(getattr(settings, "EK", "") or "").strip()
    )
    return ObsRuntimeCredentials(ak=ak, sk=sk, endpoint=endpoint)


@contextmanager
def ephemeral_obsutil_config_file(creds: ObsRuntimeCredentials) -> Iterator[Optional[str]]:
    """Materialize a ``0600`` temporary obsutil config file when AK/SK come from env vars.

    Guarantees:
    - Never passes AK/SK on CLI argv.
    - Enforces ``0600`` permissions from creation via ``os.open``.
    - Removes the temp directory unconditionally on exit.
    """
    if creds.config_file and os.path.isfile(creds.config_file):
        yield creds.config_file
        return

    if not creds.has_inline_ak_sk:
        yield None
        return

    tmp_dir = tempfile.mkdtemp(prefix="hive_chain_obs_cfg_")
    cfg_path = os.path.join(tmp_dir, "obsutilconfig")
    try:
        os.chmod(tmp_dir, 0o700)
        fd = os.open(cfg_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                if creds.endpoint:
                    fp.write(f"endpoint={creds.endpoint}\n")
                fp.write(f"ak={creds.ak}\n")
                fp.write(f"sk={creds.sk}\n")
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.chmod(cfg_path, 0o600)
        yield cfg_path
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def default_obs_cmd_runner(
    args: Sequence[str],
    timeout: int = DEFAULT_OBS_UPLOAD_TIMEOUT,
) -> tuple[int, str, str]:
    """Execute ``obsutil <args...>`` asynchronously with strict secret redaction on errors."""
    binary = resolve_obsutil_binary()
    if not binary:
        return (127, "", "obsutil executable not found (check CHAIN_OBSUTIL_PATH / OBSUTIL_PATH / PATH)")

    proc = await asyncio.create_subprocess_exec(
        binary,
        *[str(a) for a in args],
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=max(5, int(timeout)))
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.communicate()
        except Exception:
            pass
        return (124, "", f"obsutil command timed out after {timeout}s")

    return (
        int(proc.returncode or 0),
        redact_obs_text(raw_out.decode("utf-8", errors="replace")),
        redact_obs_text(raw_err.decode("utf-8", errors="replace")),
    )


def resolve_obs_upload_mode(
    *,
    effective_runner_mode: str,
    stage_params: Mapping[str, Any] | None = None,
) -> str:
    """Decide OBS upload mode: ``required``, ``best_effort``, or ``disabled``.

    Precedence:
    1. Explicit ``stage_params.obs_upload`` / ``stage_params.obs_upload_mode``
    2. Explicit env ``CHAIN_OBS_UPLOAD`` (``0/false/off/disabled``, ``required/strict``, ``1/true/best_effort``)
    3. Default by runner mode:
       - ``hive_sandbox`` -> ``required`` (real cluster runs must persist to OBS)
       - ``local_sandbox`` -> ``disabled`` (keeps offline tests & local dev hermetic unless opted in)
    """
    params = dict(stage_params or {})
    raw_param = params.get("obs_upload_mode")
    if raw_param is None:
        raw_param = params.get("obs_upload")

    def _parse_flag(val: Any) -> Optional[str]:
        if val is None or val == "":
            return None
        if isinstance(val, bool):
            return "required" if val else "disabled"
        text = str(val).strip().lower()
        if text in {"0", "false", "off", "no", "disabled", "none"}:
            return "disabled"
        if text in {"required", "strict", "fail_closed", "force"}:
            return "required"
        if text in {"1", "true", "on", "yes", "enabled", "best_effort", "optional"}:
            return "best_effort"
        return None

    parsed_param = _parse_flag(raw_param)
    if parsed_param is not None:
        return parsed_param

    parsed_env = _parse_flag(os.environ.get("CHAIN_OBS_UPLOAD"))
    if parsed_env is not None:
        return parsed_env

    if str(effective_runner_mode or "").strip().lower() == "hive_sandbox":
        return "required"
    return "disabled"


def _parse_obsutil_ls_keys(output: str, stage_prefix: str) -> list[str]:
    """Extract relative object keys listed under ``stage_prefix`` from ``obsutil ls`` output."""
    norm_prefix = stage_prefix.rstrip("/") + "/"
    keys: list[str] = []
    seen: set[str] = set()
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("obs://"):
            continue
        uri = line.split()[0]
        if uri == norm_prefix or uri.endswith("/") or not uri.startswith(norm_prefix):
            continue
        rel = uri[len(norm_prefix):]
        if rel and rel not in seen:
            seen.add(rel)
            keys.append(rel)
    return sorted(keys)


def _list_local_relative_files(root_dir: Path) -> list[str]:
    if not root_dir.is_dir():
        return []
    out: list[str] = []
    for p in sorted(root_dir.rglob("*")):
        if p.is_file():
            out.append(p.relative_to(root_dir).as_posix())
    return out


async def upload_stage_artifacts_to_obs(
    *,
    stage_artifact_dir: Path,
    stage_obs_uri: str,
    case_index_local_path: Optional[Path] = None,
    case_index_obs_uri: str = "",
    upload_mode: str = "required",
    endpoint: str = "",
    config_file: str = "",
    upload_timeout: int = DEFAULT_OBS_UPLOAD_TIMEOUT,
    verify_timeout: int = DEFAULT_OBS_VERIFY_TIMEOUT,
    verify_after_upload: bool = True,
    runner: Optional[ObsCmdRunner] = None,
) -> ObsUploadReport:
    """Upload all cross-cut stage artifacts and ``case_index.json`` to real OBS and verify them."""
    norm_stage_uri = validate_obs_uri(stage_obs_uri, field="stage_obs_uri", allow_bucket_root=False)
    stage_uri_slash = norm_stage_uri + "/"
    norm_case_index_uri = (
        validate_obs_uri(case_index_obs_uri, field="case_index_obs_uri", allow_bucket_root=False)
        if str(case_index_obs_uri or "").strip()
        else ""
    )

    if upload_mode == "disabled":
        return ObsUploadReport(
            enabled=False,
            status="skipped",
            mode="disabled",
            stage_obs_uri=stage_uri_slash,
            case_index_obs_uri=norm_case_index_uri,
            uploaded_at=_utc_now_iso(),
        )

    if not stage_artifact_dir.is_dir():
        return ObsUploadReport(
            enabled=True,
            status="failed",
            mode=upload_mode,
            stage_obs_uri=stage_uri_slash,
            case_index_obs_uri=norm_case_index_uri,
            uploaded_at=_utc_now_iso(),
            error_code="OBS_LOCAL_ARTIFACTS_MISSING",
            error=f"本地阶段产物目录不存在: {stage_artifact_dir}",
        )

    local_files = _list_local_relative_files(stage_artifact_dir)
    if not local_files:
        return ObsUploadReport(
            enabled=True,
            status="failed",
            mode=upload_mode,
            stage_obs_uri=stage_uri_slash,
            case_index_obs_uri=norm_case_index_uri,
            uploaded_at=_utc_now_iso(),
            error_code="OBS_LOCAL_ARTIFACTS_EMPTY",
            error=f"本地阶段产物目录为空: {stage_artifact_dir}",
        )

    t0 = time.monotonic()
    cmd_runner = runner if runner is not None else get_obs_cmd_runner()
    obs_sem = _get_obs_upload_semaphore()
    if obs_sem is not None:
        async with obs_sem:
            return await _upload_stage_artifacts_to_obs_inner(
                stage_artifact_dir=stage_artifact_dir,
                norm_stage_uri=norm_stage_uri,
                stage_uri_slash=stage_uri_slash,
                case_index_local_path=case_index_local_path,
                norm_case_index_uri=norm_case_index_uri,
                local_files=local_files,
                upload_mode=upload_mode,
                endpoint=endpoint,
                config_file=config_file,
                upload_timeout=upload_timeout,
                verify_timeout=verify_timeout,
                verify_after_upload=verify_after_upload,
                cmd_runner=cmd_runner,
                t0=t0,
            )
    return await _upload_stage_artifacts_to_obs_inner(
        stage_artifact_dir=stage_artifact_dir,
        norm_stage_uri=norm_stage_uri,
        stage_uri_slash=stage_uri_slash,
        case_index_local_path=case_index_local_path,
        norm_case_index_uri=norm_case_index_uri,
        local_files=local_files,
        upload_mode=upload_mode,
        endpoint=endpoint,
        config_file=config_file,
        upload_timeout=upload_timeout,
        verify_timeout=verify_timeout,
        verify_after_upload=verify_after_upload,
        cmd_runner=cmd_runner,
        t0=t0,
    )


async def _upload_stage_artifacts_to_obs_inner(
    *,
    stage_artifact_dir: Path,
    norm_stage_uri: str,
    stage_uri_slash: str,
    case_index_local_path: Optional[Path],
    norm_case_index_uri: str,
    local_files: list[str],
    upload_mode: str,
    endpoint: str,
    config_file: str,
    upload_timeout: int,
    verify_timeout: int,
    verify_after_upload: bool,
    cmd_runner: ObsCmdRunner,
    t0: float,
) -> ObsUploadReport:
    creds = resolve_obs_runtime_credentials(
        endpoint_override=endpoint,
        config_file_override=config_file,
    )

    def _with_cfg(base_args: list[str], cfg_path: Optional[str]) -> list[str]:
        out = list(base_args)
        if cfg_path:
            out.append(f"-config={cfg_path}")
        elif creds.endpoint:
            out.append(f"-e={creds.endpoint}")
        return out

    with ephemeral_obsutil_config_file(creds) as cfg_path:
        # 1) Upload the stage attempt directory.
        # obsutil cp <local_dir> <obs_parent>/ -r -u -f appends basename(<local_dir>) onto <obs_parent>/.
        parent_obs, leaf_name = norm_stage_uri.rsplit("/", 1)
        if stage_artifact_dir.name == leaf_name:
            cp_args = _with_cfg(["cp", str(stage_artifact_dir), f"{parent_obs}/", "-r", "-u", "-f"], cfg_path)
            rc, stdout, stderr = await cmd_runner(cp_args, upload_timeout)
            if rc != 0:
                detail = redact_obs_text((stderr or stdout or f"obsutil cp exit={rc}").strip())[:500]
                return ObsUploadReport(
                    enabled=True,
                    status="failed",
                    mode=upload_mode,
                    stage_obs_uri=stage_uri_slash,
                    case_index_obs_uri=norm_case_index_uri,
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    uploaded_at=_utc_now_iso(),
                    error_code="OBS_UPLOAD_FAILED",
                    error=f"阶段产物上传 OBS 失败 (exit={rc}): {detail}",
                )
        else:
            # Fallback when local directory name differs from leaf_name: upload file-by-file preserving exact keys
            for rel in local_files:
                src_f = stage_artifact_dir / rel
                dst_u = f"{norm_stage_uri}/{rel}"
                cp_args = _with_cfg(["cp", str(src_f), dst_u, "-u", "-f"], cfg_path)
                rc, stdout, stderr = await cmd_runner(cp_args, upload_timeout)
                if rc != 0:
                    detail = redact_obs_text((stderr or stdout or f"obsutil cp exit={rc}").strip())[:500]
                    return ObsUploadReport(
                        enabled=True,
                        status="failed",
                        mode=upload_mode,
                        stage_obs_uri=stage_uri_slash,
                        case_index_obs_uri=norm_case_index_uri,
                        elapsed_ms=int((time.monotonic() - t0) * 1000),
                        uploaded_at=_utc_now_iso(),
                        error_code="OBS_UPLOAD_FAILED",
                        error=f"上传 {rel} 到 OBS 失败 (exit={rc}): {detail}",
                    )

        uploaded_files = list(local_files)

        # 2) Upload case_index.json if present locally
        if case_index_local_path is not None and case_index_local_path.is_file() and norm_case_index_uri:
            idx_args = _with_cfg(["cp", str(case_index_local_path), norm_case_index_uri, "-u", "-f"], cfg_path)
            rc_idx, out_idx, err_idx = await cmd_runner(idx_args, upload_timeout)
            if rc_idx != 0:
                detail = redact_obs_text((err_idx or out_idx or f"obsutil cp exit={rc_idx}").strip())[:500]
                return ObsUploadReport(
                    enabled=True,
                    status="failed",
                    mode=upload_mode,
                    stage_obs_uri=stage_uri_slash,
                    case_index_obs_uri=norm_case_index_uri,
                    uploaded_files=uploaded_files,
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    uploaded_at=_utc_now_iso(),
                    error_code="OBS_CASE_INDEX_UPLOAD_FAILED",
                    error=f"上传 case_index.json 到 OBS 失败 (exit={rc_idx}): {detail}",
                )

        # 3) Verify uploaded objects via obsutil ls
        verified_objects: list[str] = []
        missing_expected: list[str] = []
        if verify_after_upload:
            ls_args = _with_cfg(["ls", stage_uri_slash, "-limit=500"], cfg_path)
            rc_ls, out_ls, err_ls = await cmd_runner(ls_args, verify_timeout)
            if rc_ls != 0:
                detail = redact_obs_text((err_ls or out_ls or f"obsutil ls exit={rc_ls}").strip())[:500]
                return ObsUploadReport(
                    enabled=True,
                    status="failed",
                    mode=upload_mode,
                    stage_obs_uri=stage_uri_slash,
                    case_index_obs_uri=norm_case_index_uri,
                    uploaded_files=uploaded_files,
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    uploaded_at=_utc_now_iso(),
                    error_code="OBS_UPLOAD_VERIFY_FAILED",
                    error=f"OBS 产物回查校验失败 (exit={rc_ls}): {detail}",
                )
            verified_objects = _parse_obsutil_ls_keys(out_ls, stage_uri_slash)
            verified_set = set(verified_objects)
            # Check critical checkpoint / receipt files that exist locally actually landed in OBS
            critical_candidates = (
                "result.json",
                "node_meta.json",
                "checkpoint-rollout.json",
                "rollout/trajectory.json",
                "qc_report.json",
            )
            expected_critical = [f for f in critical_candidates if f in set(local_files)]
            missing_expected = [f for f in expected_critical if f not in verified_set]
            if missing_expected:
                return ObsUploadReport(
                    enabled=True,
                    status="failed",
                    mode=upload_mode,
                    stage_obs_uri=stage_uri_slash,
                    case_index_obs_uri=norm_case_index_uri,
                    uploaded_files=uploaded_files,
                    verified_objects=verified_objects,
                    verified_count=len(verified_objects),
                    missing_expected=missing_expected,
                    elapsed_ms=int((time.monotonic() - t0) * 1000),
                    uploaded_at=_utc_now_iso(),
                    error_code="OBS_UPLOAD_INCOMPLETE",
                    error=f"OBS 产物校验缺项: {missing_expected}",
                )

    return ObsUploadReport(
        enabled=True,
        status="succeeded",
        mode=upload_mode,
        stage_obs_uri=stage_uri_slash,
        case_index_obs_uri=norm_case_index_uri,
        uploaded_files=uploaded_files,
        verified_objects=verified_objects,
        verified_count=len(verified_objects),
        missing_expected=[],
        elapsed_ms=int((time.monotonic() - t0) * 1000),
        uploaded_at=_utc_now_iso(),
    )
