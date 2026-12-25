"""HIVE native per-case streaming multi-stage chain orchestration router (TEAM-273).

Provides a zero-intrusion, standalone REST API under ``/api/chains``:
- Single logical HIVE batch (never floods ``task_instances``).
- Per-case streaming execution across heterogeneous linear stages
  (``produce_and_verify`` / ``produce_only`` / ``verify_only``).
- Immediate sandbox release, fail-fast short-circuit with upstream cross-cut OBS
  preservation (``tasks/<case_id>/<node_id>/attempt-<NNN>/``), and targeted rerun.
- Strict HIVE RBAC enforcement:
  - ``viewer``: read-only (list, detail, funnel, cases, logs, options)
  - ``operator``: submit, start, pause, cancel, rerun
  - ``admin``: full access including delete
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from ..core.database import get_connection
from ..core.security import get_current_user, require_admin, require_operator
from ..models.chain import (
    ChainArchiveTriggerRequest,
    ChainBatchCreate,
    ChainObsCasesPreviewRequest,
    ChainProfileCreate,
    ChainProfileUpdate,
    ChainReleaseTagValidateRequest,
    ChainRerunRequest,
)
from ..models.code_repo import ReleaseTagAdmissionResponse
from ..models.config_template import ConfigTemplateInfo, serialize_template_row
from ..services.chain_archive import (
    ArchiveAlreadyRunningError,
    archive_chain_batch,
    compute_chain_archive_summary,
    default_archive_config,
    default_archive_prefix,
    get_allowed_archive_prefixes,
    get_chain_archive_status,
    start_chain_archive_async,
)
from ..services.chain_contracts import (
    ChainValidationError,
    HARNESS_OPTIONS,
    VALID_EXECUTION_MODES,
    VALID_RUNNER_MODES,
    VALID_TOPOLOGIES,
    assert_no_plaintext_secrets,
    build_obs_browser_url,
    default_obs_root_for_batch,
    get_max_chain_cases,
    is_configured_code_source,
    list_qc_script_chains,
    sanitize_secret_text,
    validate_and_normalize_chain_profile,
    validate_and_normalize_chain_spec,
)
from ..services.chain_executor import (
    DSH_SCHEME_27_BLUEPRINT,
    list_stage_local_artifacts,
    read_local_case_index,
)
from ..services.chain_hive_sandbox import (
    RECOMMENDED_LEGO_2612_IMAGES,
    classify_lego_image_compatibility,
)
from ..services.chain_obs_loader import (
    OBS_FOUR_PATH_FIELDS,
    ObsPathValidationError,
    ObsScanError,
    build_chain_cases_from_obs_scan,
    build_obs_four_browser_urls,
    discover_sibling_obs_dirs,
    has_any_obs_four_paths,
    normalize_obs_four_paths,
    scan_obs_task_configs,
)
from ..services.chain_scheduler import (
    cancel_chain_batch,
    compute_batch_funnel,
    pause_chain_batch,
    rerun_chain_batch,
    serialize_stage_run,
    start_chain_batch,
)
from ..services.chain_template_compiler import compile_config_template_for_native_chain
from ..services.code_repo_sync import (
    ReleaseTagAdmissionError,
    check_release_tag_admission,
)

_CHAIN_PROFILE_DEPRECATION_HEADERS = {
    "Deprecation": "true",
    "X-Deprecated-Replacement": "/api/config-templates",
}

router = APIRouter(prefix="/api/chains", tags=["chains"])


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


def _gen_chain_batch_id(conn) -> str:
    day = datetime.now().strftime("%Y%m%d")
    prefix = f"Chain-{day}-"
    row = conn.execute(
        "SELECT id FROM chain_batches WHERE id LIKE ? ORDER BY id DESC LIMIT 1",
        (prefix + "%",),
    ).fetchone()
    nxt = 1
    if row:
        try:
            nxt = int(str(row["id"])[len(prefix):]) + 1
        except (ValueError, TypeError):
            nxt = 1
    return f"{prefix}{nxt:03d}"


def _next_seq(conn) -> int:
    row = conn.execute("SELECT MAX(seq) AS m FROM chain_batches").fetchone()
    return int(row["m"] or 0) + 1 if row else 1


def _serialize_profile(row: dict) -> dict[str, Any]:
    raw_arch = _json_loads(row.get("archive_config_json"), {})
    archive_cfg = {**default_archive_config(), **raw_arch} if isinstance(raw_arch, dict) and raw_arch else default_archive_config()
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row.get("description") or "",
        "specialty": row.get("specialty") or "general",
        "topology": row.get("topology") or "linear",
        "obs_root": row.get("obs_root") or "",
        "runner_mode": row.get("runner_mode") or "auto",
        "stages": _json_loads(row.get("stages_json"), []),
        "default_batch_code_source": _json_loads(row.get("default_batch_code_source_json"), {}),
        "default_verifier_code_source": _json_loads(row.get("default_verifier_code_source_json"), {}),
        "run_config": _json_loads(row.get("run_config_json"), {}),
        "archive_config": archive_cfg,
        "is_default": bool(row.get("is_default")),
        "created_by": row.get("created_by") or "",
        "updated_by": row.get("updated_by") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _gen_chain_profile_id() -> str:
    return f"cprof-{uuid.uuid4().hex[:10]}"


def _resolve_code_source_for_admission(
    conn,
    src_obj: dict[str, Any],
    *,
    fallback_repo_id: Optional[int] = None,
) -> dict[str, Any]:
    spec = dict(src_obj or {})
    if spec.get("tag") and not spec.get("release_tag"):
        spec["release_tag"] = str(spec["tag"]).strip()
    repo_id = spec.get("code_repo_id") or fallback_repo_id
    if repo_id:
        crow = conn.execute("SELECT * FROM code_repos WHERE id = ?", (int(repo_id),)).fetchone()
        if not crow:
            raise HTTPException(status_code=400, detail=f"引用的代码仓 code_repo_id={repo_id} 不存在")
        cd = dict(crow)
        if not spec.get("repo_url") and cd.get("repo_url"):
            spec["repo_url"] = cd["repo_url"]
        if not (spec.get("release_tag") or spec.get("ref") or spec.get("branch")) and cd.get("branch"):
            spec["branch"] = cd["branch"]
        if not spec.get("subdir") and cd.get("subdir"):
            spec["subdir"] = cd["subdir"]
        if not spec.get("source_type") and cd.get("source_type"):
            spec["source_type"] = cd["source_type"]
    return spec


async def _enforce_stage_code_sources_admission(
    stages: list[dict[str, Any]],
    raw_stages: list[dict[str, Any]],
) -> None:
    """Fail-closed remote release-tag admission check on non-default Git stage code sources."""
    checks: list[tuple[int, str, dict[str, Any]]] = []
    with get_connection() as conn:
        for idx, st in enumerate(stages):
            raw_st = raw_stages[idx] if idx < len(raw_stages) else {}
            for src_label, fallback_id in (
                ("batch_code_source", st.get("code_repo_id")),
                ("verifier_code_source", None),
            ):
                src_obj = st.get(src_label) or {}
                if not is_configured_code_source(src_obj):
                    continue
                if str(src_obj.get("source_type") or "git").strip().lower() != "git":
                    continue
                raw_src = raw_st.get(src_label) if isinstance(raw_st, dict) else None
                explicit_flag = (
                    raw_src.get("require_release_tag")
                    if isinstance(raw_src, dict) and "require_release_tag" in raw_src
                    else None
                )
                merged = _resolve_code_source_for_admission(conn, src_obj, fallback_repo_id=fallback_id)
                has_explicit_tag = bool((merged.get("release_tag") or merged.get("tag") or "").strip())
                if bool(merged.get("require_release_tag")) or (has_explicit_tag and explicit_flag is not False):
                    merged["require_release_tag"] = True
                checks.append((idx, src_label, merged))

    for idx, src_label, admission_spec in checks:
        try:
            await check_release_tag_admission(admission_spec)
        except ReleaseTagAdmissionError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"stages[{idx}].{src_label} release-tag 准入校验失败: {sanitize_secret_text(str(exc))}",
            ) from exc
        except HTTPException as exc:
            status = 400 if exc.status_code < 500 else exc.status_code
            raise HTTPException(
                status_code=status,
                detail=f"stages[{idx}].{src_label} release-tag 准入校验失败: {sanitize_secret_text(str(exc.detail))}",
            ) from exc


def _serialize_stage(row: dict) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "batch_id": row["batch_id"],
        "stage_index": int(row["stage_index"]),
        "node_id": row["node_id"],
        "name": row["name"],
        "execution_mode": row["execution_mode"],
        "harness_type": row["harness_type"],
        "image_id": row.get("image_id"),
        "image_name": row.get("image_name") or "",
        "sandbox_config_id": row.get("sandbox_config_id"),
        "sandbox_type": row.get("sandbox_type") or "linux",
        "code_repo_id": row.get("code_repo_id"),
        "batch_code_source": _json_loads(row.get("batch_code_source_json"), {}),
        "verifier_code_source": _json_loads(row.get("verifier_code_source_json"), {}),
        "model_slots": _json_loads(row.get("model_slots_json"), {}),
        "queue_id": row.get("queue_id") or "",
        "max_concurrency": int(row.get("max_concurrency") or 1),
        "verifier_config": _json_loads(row.get("verifier_config_json"), {}),
        "stage_params": _json_loads(row.get("stage_params_json"), {}),
    }


def _case_summary_counts(conn, batch_id: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, COUNT(*) AS c FROM chain_cases WHERE batch_id = ? GROUP BY status",
        (batch_id,),
    ).fetchall()
    counts = {
        "pending": 0,
        "running": 0,
        "completed": 0,
        "rejected": 0,
        "failed": 0,
        "cancelled": 0,
    }
    for r in rows:
        k = str(r["status"] or "")
        if k in counts:
            counts[k] = int(r["c"] or 0)
    return counts


def _serialize_batch_summary(conn, row: dict) -> dict[str, Any]:
    bid = row["id"]
    stage_rows = conn.execute(
        """SELECT stage_index, node_id, name, execution_mode, harness_type,
                  image_name, sandbox_type, sandbox_config_id, code_repo_id,
                  queue_id, max_concurrency
           FROM chain_stages WHERE batch_id = ? ORDER BY stage_index ASC""",
        (bid,),
    ).fetchall()
    stage_cnt = len(stage_rows)
    case_counts = _case_summary_counts(conn, bid)
    funnel = compute_batch_funnel(conn, bid)
    active_sandboxes = sum(int(f.get("active_sandboxes") or 0) for f in funnel)
    cfg = _json_loads(row.get("config_json"), {})
    obs_inputs = cfg.get("obs_inputs") if isinstance(cfg, dict) and isinstance(cfg.get("obs_inputs"), dict) else {}
    saved_cp = cfg.get("create_params") if isinstance(cfg, dict) and isinstance(cfg.get("create_params"), dict) else {}
    task_configs_obs = str(obs_inputs.get("task_configs_obs") or row.get("dataset_obs_path") or "")
    skills_obs = str(obs_inputs.get("skills_obs") or "")
    agents_obs = str(obs_inputs.get("agents_obs") or "")
    environments_obs = str(obs_inputs.get("environments_obs") or "")
    raw_arch = _json_loads(row.get("archive_config_json"), {})
    archive_cfg = {**default_archive_config(), **raw_arch} if isinstance(raw_arch, dict) and raw_arch else default_archive_config()
    archive_summary = compute_chain_archive_summary(conn, row)
    cfg_tpl_id = row.get("config_template_id")
    if cfg_tpl_id is None and isinstance(cfg, dict) and cfg.get("config_template_id"):
        cfg_tpl_id = cfg.get("config_template_id")
    cfg_tpl_name = str(
        row.get("config_template_name")
        or (cfg.get("config_template_name") if isinstance(cfg, dict) else "")
        or ""
    )

    stages_brief = [
        {
            "stage_index": int(sr["stage_index"]),
            "node_id": sr["node_id"],
            "name": sr["name"],
            "execution_mode": sr["execution_mode"],
            "harness_type": sr["harness_type"] or "dsh",
            "image_name": sr["image_name"] or "",
            "sandbox_type": sr["sandbox_type"] or "linux",
            "queue_id": sr["queue_id"] or "",
            "max_concurrency": int(sr["max_concurrency"] or 1),
        }
        for sr in stage_rows
    ]
    tpl_snap = cfg.get("config_template_snapshot") if isinstance(cfg, dict) and isinstance(cfg.get("config_template_snapshot"), dict) else {}
    primary_harness = (
        (stages_brief[0]["harness_type"] if stages_brief else "")
        or str(saved_cp.get("harness_type") or "")
        or str(tpl_snap.get("harness_type") or "")
        or "dsh"
    )
    max_concurrency = max((s["max_concurrency"] for s in stages_brief), default=1)
    effective_max_concurrency = max(
        (int(f.get("effective_max_concurrency") if f.get("effective_max_concurrency") is not None else f.get("max_concurrency") or 1) for f in funnel),
        default=max_concurrency,
    )
    primary_funnel = funnel[0] if funnel else {}
    queue_max_concurrency = next(
        (f.get("queue_max_concurrency") for f in funnel if f.get("queue_max_concurrency") is not None),
        None,
    )
    queue_active_concurrency = int(primary_funnel.get("queue_active_concurrency") or 0)
    queue_capped = any(bool(f.get("queue_capped")) for f in funnel)
    queue_throttled = any(bool(f.get("queue_throttled")) for f in funnel)
    queue_throttle_reason = next(
        (str(f.get("queue_throttle_reason") or "") for f in funnel if f.get("queue_throttle_reason")),
        "",
    )
    primary_queue = next((s["queue_id"] for s in stages_brief if s["queue_id"]), "")
    primary_image = next((s["image_name"] for s in stages_brief if s["image_name"]), "") or str(tpl_snap.get("image_name") or "")
    primary_sandbox_type = (stages_brief[0]["sandbox_type"] if stages_brief else "linux") or "linux"
    current_stage = None
    for f in funnel:
        if int(f.get("running") or 0) > 0 or int(f.get("queued") or 0) > 0:
            current_stage = {
                "stage_index": int(f.get("stage_index") or 0),
                "node_id": str(f.get("node_id") or ""),
                "name": str(f.get("name") or ""),
                "running": int(f.get("running") or 0),
                "queued": int(f.get("queued") or 0),
            }
            break
    first_stage_pass_count = int(funnel[0].get("pass_count") or 0) if funnel else int(case_counts.get("completed") or 0)

    return {
        "id": bid,
        "seq": row.get("seq"),
        "name": row["name"],
        "task_name": str(saved_cp.get("task_name") or ""),
        "description": row.get("description") or "",
        "config_template_id": int(cfg_tpl_id) if cfg_tpl_id not in (None, "", 0, "0") else None,
        "config_template_name": cfg_tpl_name,
        "specialty": row.get("specialty") or "general",
        "topology": row.get("topology") or "linear",
        "harness_type": primary_harness,
        "max_concurrency": max_concurrency,
        "concurrent_num": max_concurrency,
        "effective_max_concurrency": effective_max_concurrency,
        "queue_max_concurrency": queue_max_concurrency,
        "queue_active_concurrency": queue_active_concurrency,
        "queue_capped": queue_capped,
        "queue_throttled": queue_throttled,
        "queue_throttle_reason": queue_throttle_reason,
        "queue_id": primary_queue,
        "image_name": primary_image,
        "image_address": primary_image,
        "sandbox_type": primary_sandbox_type,
        "stages_brief": stages_brief,
        "current_stage": current_stage,
        "obs_root": row["obs_root"],
        "obs_browser_url": build_obs_browser_url(row["obs_root"], directory=True),
        "registration_id": row.get("registration_id"),
        "dataset_obs_path": row.get("dataset_obs_path") or task_configs_obs,
        "task_configs_obs": task_configs_obs,
        "skills_obs": skills_obs,
        "agents_obs": agents_obs,
        "environments_obs": environments_obs,
        "sample_limit": obs_inputs.get("sample_limit"),
        "obs_inputs": obs_inputs,
        "runner_mode": row.get("runner_mode") or "auto",
        "total_cases": int(row.get("total_cases") or 0),
        "stage_count": int(stage_cnt or 0),
        "status": row["status"],
        "case_counts": case_counts,
        "first_stage_pass_count": first_stage_pass_count,
        "completed_tasks": int(case_counts.get("completed") or 0),
        "failed_tasks": int(case_counts.get("failed") or 0) + int(case_counts.get("rejected") or 0),
        "active_sandboxes": active_sandboxes,
        "funnel": funnel,
        "archive_config": archive_cfg,
        "archive_summary": archive_summary,
        "error_summary": row.get("error_summary") or "",
        "created_by": row.get("created_by") or "",
        "created_at": row.get("created_at"),
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
        "updated_at": row.get("updated_at"),
    }


def _registration_summary(row: dict) -> dict[str, Any]:
    task_name = str(row.get("task_name") or row.get("name") or f"Dataset-{row['id']}")
    data_total = int(row.get("data_total") or row.get("sample_count") or 0)
    task_path = str(row.get("task_path_obs") or "")
    skill_dir = str(row.get("skill_dir_obs") or "")
    agent_dir = str(row.get("agent_dir_obs") or "")
    user_folder = str(row.get("user_folder_obs") or "")
    return {
        "id": row["id"],
        "name": task_name,
        "task_name": task_name,
        "task_path_obs": task_path,
        "task_configs_obs": task_path,
        "skill_dir_obs": skill_dir,
        "skills_obs": skill_dir,
        "agent_dir_obs": agent_dir,
        "agents_obs": agent_dir,
        "user_folder_obs": user_folder,
        "environments_obs": user_folder,
        "harness_type": str(row.get("harness_type") or ""),
        "model_name": str(row.get("model_name") or ""),
        "data_total": data_total,
        "sample_count": data_total,
    }


@router.get("/options")
def get_chain_options(user: dict = Depends(get_current_user)):
    """Return chain builder options: modes, qc_scripts manifest chains, HIVE assets, OBS config."""
    with get_connection() as conn:
        queues = [
            {
                "id": r["id"],
                "name": r["name"],
                "specialty": r["specialty"] if "specialty" in r.keys() else "",
                "max_concurrency": r["max_concurrency"] if "max_concurrency" in r.keys() else None,
                "enabled": bool(r["enabled"]) if "enabled" in r.keys() and r["enabled"] is not None else True,
                "paused": bool(r["paused"]) if "paused" in r.keys() and r["paused"] is not None else False,
            }
            for r in conn.execute("SELECT * FROM task_queues ORDER BY id ASC").fetchall()
        ]
        images = [
            {
                "id": r["id"],
                "name": r["name"],
                "address": r["address"] if "address" in r.keys() else "",
                "os": r["os"] if "os" in r.keys() else "linux",
                "enabled": bool(r["enabled"]) if "enabled" in r.keys() and r["enabled"] is not None else True,
                **classify_lego_image_compatibility(
                    (r["address"] if "address" in r.keys() and r["address"] else "") or str(r["name"] or "")
                ),
            }
            for r in conn.execute("SELECT * FROM images ORDER BY id DESC").fetchall()
        ]
        code_repos = [
            {
                "id": r["id"],
                "name": r["name"],
                "version": r["version"],
                "source_type": r["source_type"] if "source_type" in r.keys() else "obs",
                "repo_url": r["repo_url"] if "repo_url" in r.keys() else "",
                "branch": r["branch"] if "branch" in r.keys() else "",
                "subdir": r["subdir"] if "subdir" in r.keys() else "",
                "obs_path": r["obs_path"] if "obs_path" in r.keys() else "",
            }
            for r in conn.execute("SELECT * FROM code_repos ORDER BY is_default DESC, id DESC").fetchall()
        ]
        sandbox_configs = [
            {
                "id": r["id"],
                "name": r["name"],
                "type": r["sandbox_type"] if "sandbox_type" in r.keys() else (r["type"] if "type" in r.keys() else "linux"),
                "is_default": bool(r["is_default"]) if "is_default" in r.keys() else False,
            }
            for r in conn.execute("SELECT * FROM sandbox_configs ORDER BY is_default DESC, id DESC").fetchall()
        ]
        harness_configs = [
            {
                "id": r["id"],
                "name": r["name"],
                "harness_type": r["harness_type"] if "harness_type" in r.keys() else "",
                "is_default": bool(r["is_default"]) if "is_default" in r.keys() else False,
            }
            for r in conn.execute("SELECT * FROM harness_configs ORDER BY is_default DESC, id DESC").fetchall()
        ]
        registrations = [
            _registration_summary(dict(r))
            for r in conn.execute("SELECT * FROM task_registrations ORDER BY id DESC LIMIT 200").fetchall()
        ]
        config_templates_list = [
            ConfigTemplateInfo(**serialize_template_row(dict(r))).model_dump(by_alias=True)
            for r in conn.execute(
                "SELECT * FROM config_templates WHERE owner = ? ORDER BY is_default DESC, updated_at DESC",
                (user["username"],),
            ).fetchall()
        ]
        profiles = [
            _serialize_profile(dict(r))
            for r in conn.execute(
                "SELECT * FROM chain_profiles ORDER BY is_default DESC, updated_at DESC"
            ).fetchall()
        ]

    return {
        "execution_modes": [
            {"value": "produce_and_verify", "label": "生产 + 原沙箱内联 Verifier"},
            {"value": "produce_only", "label": "纯生产（无 Verifier）"},
            {"value": "verify_only", "label": "独立新沙箱 Verifier（消费上游产物）"},
        ],
        "topologies": [
            {"value": "linear", "label": "单题线性多阶段串联（首版）", "enabled": True},
            {"value": "fan_in", "label": "同题分叉并行再汇聚（Fan-in，二期预留）", "enabled": False},
        ],
        "runner_modes": list(VALID_RUNNER_MODES),
        "harness_options": list(HARNESS_OPTIONS),
        "max_chain_cases": get_max_chain_cases(),
        "qc_script_chains": list_qc_script_chains(),
        "default_obs_prefix": default_obs_root_for_batch("<batch_id>"),
        "default_archive_prefix": default_archive_prefix(),
        "allowed_archive_prefixes": list(get_allowed_archive_prefixes()),
        "archive_modes": [
            {"value": "auto_streaming", "label": "自动流式微批归档（全链通过自动写入 + 结束兜底）"},
            {"value": "manual", "label": "手动触发归档（由批次详情页一键归档）"},
        ],
        "external_obs_url": build_obs_browser_url("obs://bucket/", directory=True) and True or False,
        "queues": queues,
        "images": images,
        "lego_image_recommendation": {
            "recommended_tags": list(RECOMMENDED_LEGO_2612_IMAGES),
            "note": "Lego 12/21+ 任务包建议选用含三 provider（hermes/openclaw/pi）预编译工具树的 26.12.x 镜像（如 multiharness:26.12.03-dsh-subagent-2522），避免选用缺少 /opt/dsh/vendor 的早期 26.11.4 镜像。",
        },
        "code_repos": code_repos,
        "sandbox_configs": sandbox_configs,
        "harness_configs": harness_configs,
        "scheme_presets": [
            {
                "id": DSH_SCHEME_27_BLUEPRINT["preset_id"],
                "label": f"DSH scheme=27 ({DSH_SCHEME_27_BLUEPRINT['source_scheme_name']} v{DSH_SCHEME_27_BLUEPRINT['source_version']})",
                "harness_type": DSH_SCHEME_27_BLUEPRINT["harness_type"],
                "sandbox_namespace": DSH_SCHEME_27_BLUEPRINT["sandbox_namespace"],
                "default_image": DSH_SCHEME_27_BLUEPRINT["default_image"],
                "resources": dict(DSH_SCHEME_27_BLUEPRINT["resources"]),
            }
        ],
        "produce_drivers": [
            {"value": "auto", "label": "auto（集群沙箱自动真跑，本地保持确定性占位）"},
            {"value": "harness_automation", "label": "harness_automation（真实 DSH / Lego 生产批跑）"},
            {"value": "dsh", "label": "dsh（真实 DSH 生产批跑）"},
            {"value": "lego", "label": "lego（真实 Lego/DSH 生产批跑）"},
            {"value": "placeholder", "label": "placeholder（离线确定性占位器）"},
        ],
        "registrations": registrations,
        "config_templates": config_templates_list,
        "profiles": profiles,
        "role": user.get("role", "viewer"),
    }


@router.post("/obs-cases/preview")
async def preview_chain_obs_cases(
    req: ChainObsCasesPreviewRequest,
    user: dict = Depends(get_current_user),
):
    """Read-only preflight check: normalize 4 OBS paths and scan real ``task_configs/`` cases (TEAM-279)."""
    reg_dict: Optional[dict[str, Any]] = None
    if req.registration_id is not None:
        with get_connection() as conn:
            reg = conn.execute(
                "SELECT * FROM task_registrations WHERE id = ?",
                (req.registration_id,),
            ).fetchone()
            if not reg:
                raise HTTPException(status_code=400, detail=f"数据集登记 id={req.registration_id} 不存在")
            reg_dict = dict(reg)

    try:
        obs_paths = normalize_obs_four_paths(
            task_configs_obs=req.task_configs_obs,
            skills_obs=req.skills_obs,
            agents_obs=req.agents_obs,
            environments_obs=req.environments_obs,
            registration_row=reg_dict,
            require_task_configs=True,
        )
    except (ObsPathValidationError, ChainValidationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    max_cases = get_max_chain_cases()
    if req.sample_limit is not None and req.sample_limit > max_cases:
        raise HTTPException(
            status_code=400,
            detail=f"sample_limit ({req.sample_limit}) 超过单批次最大上限 ({max_cases})",
        )

    try:
        scan_result = await scan_obs_task_configs(obs_paths["task_configs_obs"])
    except ObsScanError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except (ObsPathValidationError, ChainValidationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    obs_paths, auto_discovered_fields = await discover_sibling_obs_dirs(obs_paths)

    total_cases = len(scan_result.cases)
    effective_cases = min(total_cases, req.sample_limit) if req.sample_limit is not None else total_cases
    sample_slice = scan_result.cases[: min(req.preview_limit, effective_cases)]

    return {
        "normalized_paths": obs_paths,
        "auto_discovered_obs_fields": auto_discovered_fields,
        "obs_browser_urls": build_obs_four_browser_urls(obs_paths),
        "registration": _registration_summary(reg_dict) if reg_dict else None,
        "total_cases": total_cases,
        "effective_cases": effective_cases,
        "sample_limit": req.sample_limit,
        "max_chain_cases": max_cases,
        "within_limit": effective_cases <= max_cases,
        "ignored_count": scan_result.ignored_count,
        "scanned_at": scan_result.scanned_at,
        "sample_cases": [c.to_preview_dict() for c in sample_slice],
    }


@router.post("/validate-release-tag", response_model=ReleaseTagAdmissionResponse)
async def validate_chain_release_tag(
    req: ChainReleaseTagValidateRequest,
    user: dict = Depends(get_current_user),
):
    """Pre-check SIT release-tag admission for /native-chains dual Git sources (Fail-Closed)."""
    spec = req.model_dump()
    if spec.get("tag") and not spec.get("release_tag"):
        spec["release_tag"] = str(spec["tag"]).strip()
    if req.code_repo_id is not None:
        with get_connection() as conn:
            spec = _resolve_code_source_for_admission(conn, spec, fallback_repo_id=req.code_repo_id)
    if not str(spec.get("repo_url") or "").strip():
        raise HTTPException(status_code=400, detail="校验 release-tag 必须提供 repo_url 或已登记的 code_repo_id")
    result = await check_release_tag_admission(spec)
    return ReleaseTagAdmissionResponse(**result)


@router.get("/profiles")
def list_chain_profiles(
    response: Response,
    specialty: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    user: dict = Depends(get_current_user),
):
    """[Deprecated] Read-only listing of legacy ``chain_profiles``. Use ``/api/config-templates`` instead (TEAM-286)."""
    response.headers.update(_CHAIN_PROFILE_DEPRECATION_HEADERS)
    where: list[str] = []
    params: list[Any] = []
    if specialty:
        where.append("specialty = ?")
        params.append(specialty.strip().lower())
    if q:
        kw = f"%{q.strip()}%"
        where.append("(id LIKE ? OR name LIKE ? OR description LIKE ?)")
        params.extend([kw, kw, kw])
    sql = "SELECT * FROM chain_profiles"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY is_default DESC, updated_at DESC, name ASC"
    with get_connection() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    items = [_serialize_profile(dict(r)) for r in rows]
    return {"total": len(items), "items": items, "deprecated": True, "replacement": "/api/config-templates"}


@router.get("/profiles/{profile_id}")
def get_chain_profile(
    profile_id: str,
    response: Response,
    user: dict = Depends(get_current_user),
):
    """[Deprecated] Read-only detail for legacy ``chain_profiles``. Use ``/api/config-templates`` instead (TEAM-286)."""
    response.headers.update(_CHAIN_PROFILE_DEPRECATION_HEADERS)
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM chain_profiles WHERE id = ?", (profile_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="链式模板不存在")
    return _serialize_profile(dict(row))


@router.post("/profiles")
def create_chain_profile(req: ChainProfileCreate, user: dict = Depends(require_operator)):
    """[Deprecated - 410 Gone] Write path disabled in TEAM-286; unify onto ``/api/config-templates``."""
    raise HTTPException(
        status_code=410,
        detail="独立 chain_profiles 模板写入已下线，请统一在「配置模板」(/api/config-templates) 维护并复用模板",
        headers=_CHAIN_PROFILE_DEPRECATION_HEADERS,
    )


@router.put("/profiles/{profile_id}")
def update_chain_profile(
    profile_id: str,
    req: ChainProfileUpdate,
    user: dict = Depends(require_operator),
):
    """[Deprecated - 410 Gone] Write path disabled in TEAM-286; unify onto ``/api/config-templates``."""
    raise HTTPException(
        status_code=410,
        detail="独立 chain_profiles 模板写入已下线，请统一在「配置模板」(/api/config-templates) 维护并复用模板",
        headers=_CHAIN_PROFILE_DEPRECATION_HEADERS,
    )


@router.delete("/profiles/{profile_id}")
def delete_chain_profile(
    profile_id: str,
    response: Response,
    user: dict = Depends(require_operator),
):
    """[Deprecated] Allow cleaning up legacy ``chain_profiles`` entries (TEAM-286)."""
    response.headers.update(_CHAIN_PROFILE_DEPRECATION_HEADERS)
    with get_connection() as conn:
        row = conn.execute("SELECT id FROM chain_profiles WHERE id = ?", (profile_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="链式模板不存在")
        conn.execute("DELETE FROM chain_profiles WHERE id = ?", (profile_id,))
    return {"deleted": True, "id": profile_id, "deprecated": True}


@router.get("")
def list_chain_batches(
    status: Optional[str] = Query(None),
    specialty: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict = Depends(get_current_user),
):
    where: list[str] = []
    params: list[Any] = []
    if status:
        where.append("status = ?")
        params.append(status.strip())
    if specialty:
        where.append("specialty = ?")
        params.append(specialty.strip().lower())
    if q:
        kw = f"%{q.strip()}%"
        where.append("(id LIKE ? OR name LIKE ? OR description LIKE ?)")
        params.extend([kw, kw, kw])

    sql = "SELECT * FROM chain_batches"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC, seq DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])

    with get_connection() as conn:
        total_sql = "SELECT COUNT(*) AS c FROM chain_batches" + (f" WHERE {' AND '.join(where)}" if where else "")
        total = int(conn.execute(total_sql, tuple(params[:-2])).fetchone()["c"] or 0)
        rows = conn.execute(sql, tuple(params)).fetchall()
        items = [_serialize_batch_summary(conn, dict(r)) for r in rows]

    return {"total": total, "items": items}


@router.post("")
async def create_chain_batch(req: ChainBatchCreate, user: dict = Depends(require_operator)):
    now = _utc_now()
    fields_set = set(req.model_fields_set)
    raw_cases: list[dict[str, Any]] = []
    dataset_obs_path = (req.dataset_obs_path or "").strip()
    eff_specialty = req.specialty
    eff_runner_mode = req.runner_mode
    eff_topology = req.topology
    eff_obs_root = req.obs_root
    eff_archive_config = dict(req.archive_config) if isinstance(req.archive_config, dict) else req.archive_config
    raw_stages = [s.model_dump() for s in req.stages]
    reg_dict: Optional[dict[str, Any]] = None
    batch_obs_inputs: dict[str, Any] = {}
    compiled_template_id: Optional[int] = None
    compiled_template_name: str = ""
    compiled_template_snapshot: Optional[dict[str, Any]] = None

    if req.config_template_id is not None and req.profile_id:
        raise HTTPException(
            status_code=400,
            detail="不能同时指定 config_template_id 与已废弃的 profile_id，请仅使用 config_template_id",
        )
    if req.config_template_id is not None and raw_stages and not req.allow_stage_overrides:
        raise HTTPException(
            status_code=400,
            detail="指定 config_template_id 时由服务端基于配置模板编译阶段，请勿重复传入 stages",
        )

    clean_create_params: dict[str, Any] = {}
    if isinstance(req.create_params, dict) and req.create_params:
        try:
            assert_no_plaintext_secrets(req.create_params, "create_params")
        except ChainValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        clean_create_params = dict(req.create_params)
    if (req.task_name or "").strip():
        clean_create_params["task_name"] = req.task_name.strip()
    if (req.default_skills or "").strip():
        clean_create_params["default_skills"] = req.default_skills.strip()
    if req.start_index:
        clean_create_params["start_index"] = int(req.start_index)

    with get_connection() as conn:
        # TEAM-286 / TEAM-329: Compile from per-owner config_templates, or attach template
        # provenance snapshot when allow_stage_overrides=True (optional prefill + full-form edit)
        if req.config_template_id is not None:
            trow = conn.execute(
                "SELECT * FROM config_templates WHERE id = ? AND owner = ?",
                (int(req.config_template_id), user["username"]),
            ).fetchone()
            if not trow:
                raise HTTPException(
                    status_code=404,
                    detail=f"配置模板 #{req.config_template_id} 不存在或无权访问",
                )
            tpl_dict = ConfigTemplateInfo(**serialize_template_row(dict(trow))).model_dump(by_alias=True)
            try:
                compiled = compile_config_template_for_native_chain(
                    tpl_dict,
                    explicit_specialty=req.specialty if "specialty" in fields_set else None,
                    explicit_runner_mode=req.runner_mode if "runner_mode" in fields_set else None,
                    explicit_archive_config=eff_archive_config if isinstance(eff_archive_config, dict) else None,
                    explicit_archive_target_obs_path=req.archive_target_obs_path,
                )
            except ChainValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            compiled_template_id = compiled["config_template_id"]
            compiled_template_name = compiled["config_template_name"]
            compiled_template_snapshot = compiled["config_template_snapshot"]
            if not raw_stages:
                raw_stages = compiled["stages"]
                eff_specialty = compiled["specialty"]
                eff_runner_mode = compiled["runner_mode"]
                eff_topology = compiled["topology"]
                eff_archive_config = compiled["archive_config"]
            else:
                if "specialty" not in fields_set:
                    eff_specialty = compiled["specialty"]
                if "runner_mode" not in fields_set:
                    eff_runner_mode = compiled["runner_mode"]
                if "topology" not in fields_set:
                    eff_topology = compiled["topology"]
                if eff_archive_config is None:
                    eff_archive_config = compiled["archive_config"]
                if req.archive_target_obs_path and str(req.archive_target_obs_path).strip():
                    eff_archive_config = dict(eff_archive_config or default_archive_config())
                    eff_archive_config["target_obs_path"] = str(req.archive_target_obs_path).strip()

        # Legacy read-only profile_id fallback for historical scripted callers (writes disabled in TEAM-286)
        elif req.profile_id:
            prow = conn.execute("SELECT * FROM chain_profiles WHERE id = ?", (req.profile_id.strip(),)).fetchone()
            if not prow:
                raise HTTPException(status_code=404, detail=f"引用的链式模板 id={req.profile_id!r} 不存在")
            prof = _serialize_profile(dict(prow))
            if not raw_stages:
                raw_stages = [dict(st) for st in (prof.get("stages") or [])]
            if not eff_specialty or eff_specialty == "general":
                eff_specialty = prof.get("specialty") or eff_specialty
            if not eff_runner_mode or eff_runner_mode == "auto":
                eff_runner_mode = prof.get("runner_mode") or eff_runner_mode
            if not eff_obs_root and prof.get("obs_root"):
                eff_obs_root = prof["obs_root"]
            if eff_archive_config is None and prof.get("archive_config"):
                eff_archive_config = dict(prof["archive_config"])
            def_batch_src = prof.get("default_batch_code_source") or {}
            def_verifier_src = prof.get("default_verifier_code_source") or {}
            for st in raw_stages:
                if def_batch_src and not is_configured_code_source(st.get("batch_code_source")):
                    st["batch_code_source"] = dict(def_batch_src)
                if def_verifier_src and not is_configured_code_source(st.get("verifier_code_source")):
                    st["verifier_code_source"] = dict(def_verifier_src)

        if req.config_template_id is None and req.archive_target_obs_path and str(req.archive_target_obs_path).strip():
            eff_archive_config = dict(eff_archive_config or default_archive_config())
            eff_archive_config["target_obs_path"] = str(req.archive_target_obs_path).strip()

        if req.registration_id is not None:
            reg = conn.execute(
                "SELECT * FROM task_registrations WHERE id = ?", (req.registration_id,)
            ).fetchone()
            if not reg:
                raise HTTPException(status_code=400, detail=f"数据集登记 id={req.registration_id} 不存在")
            reg_dict = dict(reg)

        # Enrich stage references (image_id, code_repo_id, queue_id existence check)
        for idx, st in enumerate(raw_stages):
            qid = str(st.get("queue_id") or "").strip()
            if qid:
                qrow = conn.execute("SELECT id FROM task_queues WHERE id = ?", (qid,)).fetchone()
                if not qrow:
                    raise HTTPException(status_code=400, detail=f"stages[{idx}] 指定的队列 {qid!r} 不存在")
            if st.get("image_id") and not st.get("image_name"):
                irow = conn.execute("SELECT name, address FROM images WHERE id = ?", (st["image_id"],)).fetchone()
                if irow:
                    st["image_name"] = irow["address"] or irow["name"]
            if st.get("code_repo_id") and not is_configured_code_source(st.get("batch_code_source")):
                crow = conn.execute("SELECT * FROM code_repos WHERE id = ?", (st["code_repo_id"],)).fetchone()
                if not crow:
                    raise HTTPException(status_code=400, detail=f"stages[{idx}] 引用的代码仓 code_repo_id={st['code_repo_id']} 不存在")
                cd = dict(crow)
                st["batch_code_source"] = {
                    "code_repo_id": cd["id"],
                    "source_type": cd.get("source_type") or "obs",
                    "repo_url": cd.get("repo_url") or "",
                    "branch": cd.get("branch") or "",
                    "subdir": cd.get("subdir") or "",
                    "obs_path": cd.get("obs_path") or "",
                    "version": cd.get("version") or "",
                }

        preview_batch_id = _gen_chain_batch_id(conn)

    # Normalize four OBS paths (merging optional registration_id backfill) outside DB transaction
    has_explicit_obs_fields = any(
        bool(str(v or "").strip())
        for v in (req.task_configs_obs, req.skills_obs, req.agents_obs, req.environments_obs, dataset_obs_path)
    )
    use_obs_scan = (
        not req.cases
        and not req.case_ids
        and (has_explicit_obs_fields or req.registration_id is not None)
    )
    try:
        obs_paths = normalize_obs_four_paths(
            task_configs_obs=req.task_configs_obs,
            skills_obs=req.skills_obs,
            agents_obs=req.agents_obs,
            environments_obs=req.environments_obs,
            dataset_obs_path=dataset_obs_path,
            registration_row=reg_dict,
            require_task_configs=use_obs_scan,
        )
    except (ObsPathValidationError, ChainValidationError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if obs_paths["task_configs_obs"]:
        dataset_obs_path = obs_paths["task_configs_obs"]

    # Build cases from explicit cases, case_ids, real OBS scan (4 paths / registration_id), or synthetic case_count
    if req.cases:
        raw_cases = [c.model_dump() for c in req.cases]
        if has_any_obs_four_paths(obs_paths):
            batch_obs_inputs = {**obs_paths, "source": "explicit_cases"}
            if req.registration_id is not None:
                batch_obs_inputs["registration_id"] = req.registration_id
            for rc in raw_cases:
                meta = dict(rc.get("metadata") or {})
                obs_meta = dict(rc.get("obs_inputs") or {})
                for k in OBS_FOUR_PATH_FIELDS:
                    if obs_paths[k]:
                        meta.setdefault(k, obs_paths[k])
                        obs_meta.setdefault(k, obs_paths[k])
                rc["metadata"] = meta
                rc["obs_inputs"] = obs_meta
    elif req.case_ids:
        raw_cases = [{"case_id": str(cid).strip()} for cid in req.case_ids if str(cid).strip()]
        if has_any_obs_four_paths(obs_paths):
            batch_obs_inputs = {**obs_paths, "source": "case_ids"}
            if req.registration_id is not None:
                batch_obs_inputs["registration_id"] = req.registration_id
            for rc in raw_cases:
                rc["metadata"] = {k: obs_paths[k] for k in OBS_FOUR_PATH_FIELDS if obs_paths[k]}
                rc["obs_inputs"] = dict(rc["metadata"])
    elif use_obs_scan:
        eff_sample_limit = (
            req.sample_limit
            if req.sample_limit is not None
            else (int(req.case_count) if req.case_count and int(req.case_count) > 0 else None)
        )
        try:
            scan_result = await scan_obs_task_configs(obs_paths["task_configs_obs"])
            raw_scanned_count = len(scan_result.cases)
            if req.start_index > 0:
                if req.start_index >= raw_scanned_count:
                    raise HTTPException(
                        status_code=400,
                        detail=f"起始索引 start_index={req.start_index} 超出扫描到的有效任务数 ({raw_scanned_count})",
                    )
                scan_result.cases = scan_result.cases[req.start_index:]
            obs_paths, auto_discovered_fields = await discover_sibling_obs_dirs(obs_paths)
            raw_cases, batch_obs_inputs = build_chain_cases_from_obs_scan(
                scan_result,
                obs_paths=obs_paths,
                registration_id=req.registration_id,
                sample_limit=eff_sample_limit,
            )
            if req.start_index > 0:
                batch_obs_inputs["start_index"] = int(req.start_index)
                batch_obs_inputs["raw_scanned_cases"] = raw_scanned_count
            if auto_discovered_fields:
                batch_obs_inputs["auto_discovered_obs_fields"] = auto_discovered_fields
        except ObsScanError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except (ObsPathValidationError, ChainValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        count = int(req.case_count or 0)
        if count > 0:
            max_cases = get_max_chain_cases()
            if count > max_cases:
                raise HTTPException(
                    status_code=400,
                    detail=f"单批次最多支持 {max_cases} 条任务（当前请求 {count} 条，可通过 CHAIN_MAX_CASES 调整上限）",
                )
            raw_cases = [
                {
                    "case_id": f"case-{i:03d}",
                    "prompt": f"Dataset case {i:03d}",
                    "metadata": {},
                }
                for i in range(1, count + 1)
            ]

    if clean_create_params.get("task_name") or clean_create_params.get("default_skills"):
        for st in raw_stages:
            sp = dict(st.get("stage_params") or {})
            if clean_create_params.get("task_name") and not sp.get("task_name"):
                sp["task_name"] = clean_create_params["task_name"]
            if clean_create_params.get("default_skills") and not sp.get("default_skills"):
                sp["default_skills"] = clean_create_params["default_skills"]
            st["stage_params"] = sp

    try:
        validated = validate_and_normalize_chain_spec(
            name=req.name,
            topology=eff_topology,
            specialty=eff_specialty,
            obs_root=eff_obs_root,
            runner_mode=eff_runner_mode,
            stages=raw_stages,
            cases=raw_cases,
            batch_id=preview_batch_id,
            archive_config=eff_archive_config,
        )
    except ChainValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Remote SIT release-tag admission check (Fail-Closed, outside SQLite write transaction)
    await _enforce_stage_code_sources_admission(validated["stages"], raw_stages)

    explicit_obs_root = bool(str(eff_obs_root or "").strip())
    with get_connection() as conn:
        batch_id = _gen_chain_batch_id(conn)
        seq = _next_seq(conn)
        if not explicit_obs_root and batch_id != preview_batch_id:
            # Re-bind auto-generated obs_root & case URIs without re-validating 10k+ cases
            new_obs_root = default_obs_root_for_batch(batch_id)
            validated["obs_root"] = new_obs_root
            prefix = f"{new_obs_root}/tasks/"
            for cs in validated["cases"]:
                croot = f"{prefix}{cs['case_id']}/"
                cs["case_obs_root"] = croot
                cs["case_index_obs_uri"] = f"{croot}case_index.json"

        cases_list = validated["cases"]
        # Keep cases_json lightweight for large batches (chain_cases table is authoritative)
        cases_json_ids = [c["case_id"] for c in (cases_list if len(cases_list) <= 500 else cases_list[:200])]
        batch_config_payload: dict[str, Any] = {
            "topology": validated["topology"],
            "specialty": validated["specialty"],
            "runner_mode": validated["runner_mode"],
            "stages": validated["stages"],
            "archive_config": validated["archive_config"],
        }
        if compiled_template_id is not None:
            batch_config_payload["config_template_id"] = compiled_template_id
            batch_config_payload["config_template_name"] = compiled_template_name
        if compiled_template_snapshot is not None:
            batch_config_payload["config_template_snapshot"] = compiled_template_snapshot
        if clean_create_params:
            batch_config_payload["create_params"] = clean_create_params
        if batch_obs_inputs:
            batch_config_payload["obs_inputs"] = batch_obs_inputs

        conn.execute(
            """INSERT INTO chain_batches
               (id, seq, name, description, specialty, topology, obs_root, registration_id,
                dataset_obs_path, runner_mode, cases_json, total_cases, status, config_json,
                archive_config_json, archive_state_json, config_template_id, config_template_name,
                created_by, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'created', ?, ?, '{}', ?, ?, ?, ?, ?)""",
            (
                batch_id,
                seq,
                validated["name"],
                (req.description or "").strip(),
                validated["specialty"],
                validated["topology"],
                validated["obs_root"],
                req.registration_id,
                dataset_obs_path,
                validated["runner_mode"],
                json.dumps(cases_json_ids, ensure_ascii=False),
                len(cases_list),
                json.dumps(batch_config_payload, ensure_ascii=False),
                json.dumps(validated["archive_config"], ensure_ascii=False),
                compiled_template_id,
                compiled_template_name,
                user["username"],
                now,
                now,
            ),
        )

        for st in validated["stages"]:
            conn.execute(
                """INSERT INTO chain_stages
                   (batch_id, stage_index, node_id, name, execution_mode, harness_type,
                    image_id, image_name, sandbox_config_id, sandbox_type, code_repo_id,
                    batch_code_source_json, verifier_code_source_json, model_slots_json,
                    queue_id, max_concurrency, verifier_config_json, stage_params_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    batch_id,
                    st["stage_index"],
                    st["node_id"],
                    st["name"],
                    st["execution_mode"],
                    st["harness_type"],
                    st["image_id"],
                    st["image_name"],
                    st["sandbox_config_id"],
                    st["sandbox_type"],
                    st["code_repo_id"],
                    json.dumps(st["batch_code_source"], ensure_ascii=False),
                    json.dumps(st["verifier_code_source"], ensure_ascii=False),
                    json.dumps(st["model_slots"], ensure_ascii=False),
                    st["queue_id"],
                    st["max_concurrency"],
                    json.dumps(st["verifier_config"], ensure_ascii=False),
                    json.dumps(st["stage_params"], ensure_ascii=False),
                    now,
                ),
            )

        # Chunked executemany batch insert inside one SQLite transaction for 13,620+ scale
        insert_case_sql = (
            """INSERT INTO chain_cases
               (batch_id, case_id, case_index, input_spec_json, current_stage_index,
                status, final_verdict, case_obs_root, case_index_obs_uri, updated_at)
               VALUES (?, ?, ?, ?, 0, 'pending', '', ?, ?, ?)"""
        )
        chunk_size = 1000
        for start in range(0, len(cases_list), chunk_size):
            chunk = cases_list[start : start + chunk_size]
            conn.executemany(
                insert_case_sql,
                [
                    (
                        batch_id,
                        cs["case_id"],
                        cs["case_index"],
                        json.dumps(cs["input_spec"], ensure_ascii=False),
                        cs["case_obs_root"],
                        cs["case_index_obs_uri"],
                        now,
                    )
                    for cs in chunk
                ],
            )

    if req.auto_start:
        await start_chain_batch(batch_id)

    return get_chain_batch(batch_id, user=user)


@router.get("/{batch_id}")
def get_chain_batch(batch_id: str, user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        brow = conn.execute("SELECT * FROM chain_batches WHERE id = ?", (batch_id,)).fetchone()
        if not brow:
            raise HTTPException(status_code=404, detail="链式批次不存在")
        brow_dict = dict(brow)
        summary = _serialize_batch_summary(conn, brow_dict)
        cfg = _json_loads(brow_dict.get("config_json"), {})
        if isinstance(cfg, dict) and isinstance(cfg.get("config_template_snapshot"), dict):
            summary["config_template_snapshot"] = cfg["config_template_snapshot"]
        srows = conn.execute(
            "SELECT * FROM chain_stages WHERE batch_id = ? ORDER BY stage_index ASC",
            (batch_id,),
        ).fetchall()
        summary["stages"] = [_serialize_stage(dict(r)) for r in srows]
        saved_cp = cfg.get("create_params") if isinstance(cfg, dict) and isinstance(cfg.get("create_params"), dict) else {}
        first_stage = summary["stages"][0] if summary["stages"] else {}
        first_sp = first_stage.get("stage_params") if isinstance(first_stage.get("stage_params"), dict) else {}
        first_slots = first_stage.get("model_slots") if isinstance(first_stage.get("model_slots"), dict) else {}
        main_slot = first_slots.get("main") if isinstance(first_slots.get("main"), dict) else {}
        merged_cp = {
            "task_name": saved_cp.get("task_name") or first_sp.get("task_name") or "",
            "harness_type": saved_cp.get("harness_type") or first_stage.get("harness_type") or summary.get("harness_type") or "dsh",
            "harness_config_id": saved_cp.get("harness_config_id") or first_sp.get("harness_config_id"),
            "harness_config_version_id": saved_cp.get("harness_config_version_id") or first_sp.get("harness_config_version_id"),
            "concurrent_num": saved_cp.get("concurrent_num") or first_stage.get("max_concurrency") or summary.get("max_concurrency") or 1,
            "default_skills": saved_cp.get("default_skills") or first_sp.get("default_skills") or "",
            "start_index": saved_cp.get("start_index") or (summary.get("obs_inputs") or {}).get("start_index") or 0,
            "sample_limit": summary.get("sample_limit"),
            "max_ttl_second": saved_cp.get("max_ttl_second") or first_sp.get("max_ttl_seconds") or first_sp.get("timeout_seconds"),
            "sandbox_config_id": saved_cp.get("sandbox_config_id") if saved_cp.get("sandbox_config_id") is not None else first_stage.get("sandbox_config_id"),
            "sandbox_type": first_stage.get("sandbox_type") or summary.get("sandbox_type") or "linux",
            "image_name": saved_cp.get("image_name") or first_stage.get("image_name") or "",
            "code_repo_id": saved_cp.get("code_repo_id") if saved_cp.get("code_repo_id") is not None else first_stage.get("code_repo_id"),
            "queue_id": saved_cp.get("queue_id") or first_stage.get("queue_id") or "",
            "suffix_api_keys": saved_cp.get("suffix_api_keys") if saved_cp.get("suffix_api_keys") is not None else first_sp.get("suffix_api_keys"),
            "proxy_enable": saved_cp.get("proxy_enable") if saved_cp.get("proxy_enable") is not None else first_sp.get("proxy_enable"),
            "model_base_url": saved_cp.get("model_base_url") or main_slot.get("base_url") or "",
            "model_id": saved_cp.get("model_id") or main_slot.get("id") or "",
            "model_api_type": saved_cp.get("model_api_type") or main_slot.get("api_type") or first_sp.get("model_api_type") or "",
            "invite_code": saved_cp.get("invite_code") or main_slot.get("invite_code") or "",
            "model_secret_ref": saved_cp.get("model_secret_ref") or main_slot.get("secret_ref") or "",
            "produce_driver": saved_cp.get("produce_driver") or first_sp.get("produce_driver") or "auto",
            "obs_upload": saved_cp.get("obs_upload") or first_sp.get("obs_upload_mode") or "auto",
            **{k: v for k, v in saved_cp.items() if k not in ("api_key", "model_api_key")},
        }
        summary["create_params"] = merged_cp
    return summary


@router.get("/{batch_id}/funnel")
def get_chain_funnel(batch_id: str, user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        brow = conn.execute("SELECT id, status, total_cases FROM chain_batches WHERE id = ?", (batch_id,)).fetchone()
        if not brow:
            raise HTTPException(status_code=404, detail="链式批次不存在")
        funnel = compute_batch_funnel(conn, batch_id)
        case_counts = _case_summary_counts(conn, batch_id)
    return {
        "batch_id": batch_id,
        "status": brow["status"],
        "total_cases": int(brow["total_cases"] or 0),
        "case_counts": case_counts,
        "funnel": funnel,
    }


def _list_chain_cases_data(
    batch_id: str,
    *,
    status: Optional[str] = None,
    verdict: Optional[str] = None,
    q: Optional[str] = None,
    case_id: Optional[str] = None,
    limit: Optional[int] = None,
    offset: int = 0,
) -> dict[str, Any]:
    with get_connection() as conn:
        brow = conn.execute("SELECT id FROM chain_batches WHERE id = ?", (batch_id,)).fetchone()
        if not brow:
            raise HTTPException(status_code=404, detail="链式批次不存在")
        srows = conn.execute(
            "SELECT * FROM chain_stages WHERE batch_id = ? ORDER BY stage_index ASC", (batch_id,)
        ).fetchall()
        stages = [dict(r) for r in srows]

        where = ["batch_id = ?"]
        params: list[Any] = [batch_id]
        if case_id is not None:
            where.append("case_id = ?")
            params.append(case_id)
        if status:
            where.append("status = ?")
            params.append(status.strip())
        if verdict:
            where.append("final_verdict = ?")
            params.append(verdict.strip())
        if q:
            where.append("case_id LIKE ?")
            params.append(f"%{q.strip()}%")

        where_sql = " AND ".join(where)
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS c FROM chain_cases WHERE {where_sql}",
                tuple(params),
            ).fetchone()["c"]
            or 0
        )

        sql = f"SELECT * FROM chain_cases WHERE {where_sql} ORDER BY case_index ASC"
        query_params = list(params)
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            query_params.extend([int(limit), max(0, int(offset))])

        crows = conn.execute(sql, tuple(query_params)).fetchall()
        case_ids = [r["case_id"] for r in crows]

        runs_by_case: dict[str, dict[int, list[dict]]] = {}
        # Chunk IN (...) queries to stay well below SQLite's variable limit (999)
        for start in range(0, len(case_ids), 400):
            chunk_ids = case_ids[start : start + 400]
            marks = ",".join("?" * len(chunk_ids))
            rrows = conn.execute(
                "SELECT id, batch_id, case_id, stage_index, node_id, attempt, execution_mode, "
                "status, verdict, sandbox_id, sandbox_released, sandbox_released_at, queue_id, "
                "traj_uuid, obs_uri, upstream_obs_uri, receipt_json, error_code, error_message, "
                f"started_at, finished_at, updated_at FROM chain_case_stage_runs WHERE batch_id = ? AND case_id IN ({marks}) "
                "ORDER BY case_id ASC, stage_index ASC, attempt ASC",
                (batch_id, *chunk_ids),
            ).fetchall()
            for rr in rrows:
                item = serialize_stage_run(dict(rr))
                runs_by_case.setdefault(item["case_id"], {}).setdefault(item["stage_index"], []).append(item)

        items = []
        for cr in crows:
            cd = dict(cr)
            cid = cd["case_id"]
            input_spec = _json_loads(cd.get("input_spec_json"), {})
            input_meta = input_spec.get("metadata") if isinstance(input_spec.get("metadata"), dict) else {}
            obs_inputs = input_spec.get("obs_inputs") if isinstance(input_spec.get("obs_inputs"), dict) else {}
            task_config_obs = str(
                obs_inputs.get("task_config_obs")
                or input_meta.get("task_config_obs")
                or input_spec.get("task_config_path")
                or ""
            )

            stage_timeline = []
            for st in stages:
                sidx = int(st["stage_index"])
                attempts = runs_by_case.get(cid, {}).get(sidx, [])
                latest = attempts[-1] if attempts else None
                stage_timeline.append({
                    "stage_index": sidx,
                    "node_id": st["node_id"],
                    "name": st["name"],
                    "execution_mode": st["execution_mode"],
                    "status": latest["status"] if latest else "pending",
                    "verdict": latest["verdict"] if latest else "",
                    "attempt": latest["attempt"] if latest else 0,
                    "attempt_count": len(attempts),
                    "sandbox_id": latest["sandbox_id"] if latest else "",
                    "sandbox_released": latest["sandbox_released"] if latest else False,
                    "queue_id": latest["queue_id"] if latest else (st.get("queue_id") or ""),
                    "obs_uri": latest["obs_uri"] if latest else "",
                    "obs_browser_url": latest["obs_browser_url"] if latest else None,
                    "error_code": latest["error_code"] if latest else "",
                    "error_message": latest["error_message"] if latest else "",
                    "started_at": latest["started_at"] if latest else None,
                    "finished_at": latest["finished_at"] if latest else None,
                    "attempts": attempts,
                })

            items.append({
                "case_id": cid,
                "case_index": int(cd["case_index"]),
                "status": cd["status"],
                "final_verdict": cd.get("final_verdict") or "",
                "current_stage_index": int(cd.get("current_stage_index") or 0),
                "short_circuit_stage_index": cd.get("short_circuit_stage_index"),
                "short_circuit_reason": cd.get("short_circuit_reason") or "",
                "case_obs_root": cd.get("case_obs_root") or "",
                "case_obs_browser_url": build_obs_browser_url(cd.get("case_obs_root"), directory=True),
                "case_index_obs_uri": cd.get("case_index_obs_uri") or "",
                "task_config_obs": task_config_obs,
                "obs_inputs": obs_inputs,
                "input_spec": input_spec,
                "started_at": cd.get("started_at"),
                "finished_at": cd.get("finished_at"),
                "stages": stage_timeline,
            })

    eff_limit = int(limit) if limit is not None else len(items)
    eff_offset = max(0, int(offset))
    return {
        "batch_id": batch_id,
        "total": total,
        "limit": eff_limit,
        "offset": eff_offset,
        "page": (eff_offset // eff_limit) + 1 if eff_limit > 0 else 1,
        "items": items,
    }


@router.get("/{batch_id}/cases")
def list_chain_cases(
    batch_id: str,
    status: Optional[str] = Query(None),
    verdict: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    page: Optional[int] = Query(None, ge=1),
    user: dict = Depends(get_current_user),
):
    eff_offset = (page - 1) * limit if (page is not None and offset == 0) else offset
    return _list_chain_cases_data(
        batch_id,
        status=status,
        verdict=verdict,
        q=q,
        limit=limit,
        offset=eff_offset,
    )


@router.get("/{batch_id}/cases/{case_id}")
def get_chain_case_detail(batch_id: str, case_id: str, user: dict = Depends(get_current_user)):
    res = _list_chain_cases_data(batch_id, case_id=case_id, limit=1, offset=0)
    matched = res["items"][0] if res["items"] else None
    if not matched:
        raise HTTPException(status_code=404, detail=f"单题 {case_id} 不存在")
    case_index = read_local_case_index(batch_id, case_id)
    matched["case_index"] = case_index
    return matched


@router.get("/{batch_id}/cases/{case_id}/stages/{stage_index}/logs")
def get_chain_stage_logs(
    batch_id: str,
    case_id: str,
    stage_index: int,
    attempt: Optional[int] = Query(None, ge=1),
    user: dict = Depends(get_current_user),
):
    with get_connection() as conn:
        if attempt is not None:
            row = conn.execute(
                "SELECT * FROM chain_case_stage_runs WHERE batch_id=? AND case_id=? AND stage_index=? AND attempt=?",
                (batch_id, case_id, stage_index, attempt),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM chain_case_stage_runs WHERE batch_id=? AND case_id=? AND stage_index=? "
                "ORDER BY attempt DESC LIMIT 1",
                (batch_id, case_id, stage_index),
            ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="该阶段尚无运行记录")

    d = dict(row)
    logs_text = d.get("logs_text") or ""
    log_path = d.get("log_file_path") or ""
    if not logs_text and log_path and Path(log_path).is_file():
        try:
            logs_text = Path(log_path).read_text(encoding="utf-8", errors="replace")[-16000:]
        except OSError:
            pass

    artifacts = list_stage_local_artifacts(batch_id, case_id, d["node_id"], int(d["attempt"]))
    return {
        "run": serialize_stage_run(d),
        "logs": logs_text,
        "artifacts": artifacts,
    }


@router.post("/{batch_id}/start")
async def start_chain(batch_id: str, user: dict = Depends(require_operator)):
    try:
        await start_chain_batch(batch_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="链式批次不存在")
    except ChainValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return get_chain_batch(batch_id, user=user)


@router.post("/{batch_id}/pause")
async def pause_chain(batch_id: str, user: dict = Depends(require_operator)):
    try:
        await pause_chain_batch(batch_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="链式批次不存在")
    except ChainValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return get_chain_batch(batch_id, user=user)


@router.post("/{batch_id}/resume")
async def resume_chain(batch_id: str, user: dict = Depends(require_operator)):
    try:
        await start_chain_batch(batch_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="链式批次不存在")
    except ChainValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return get_chain_batch(batch_id, user=user)


@router.post("/{batch_id}/cancel")
async def cancel_chain(batch_id: str, user: dict = Depends(require_operator)):
    try:
        await cancel_chain_batch(batch_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="链式批次不存在")
    except ChainValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return get_chain_batch(batch_id, user=user)


@router.post("/{batch_id}/rerun")
async def rerun_chain(batch_id: str, req: ChainRerunRequest, user: dict = Depends(require_operator)):
    try:
        result = await rerun_chain_batch(
            batch_id,
            case_ids=req.case_ids,
            stage_index=req.stage_index,
            node_id=req.node_id,
            only_failed_or_rejected=req.only_failed_or_rejected,
            continue_downstream=req.continue_downstream,
            allow_without_upstream_pass=req.allow_without_upstream_pass,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="链式批次不存在")
    except ChainValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


@router.get("/{batch_id}/archive")
def get_chain_archive(
    batch_id: str,
    target_obs_path: Optional[str] = Query(None),
    user: dict = Depends(get_current_user),
):
    """Get final archive configuration, status, counters, ``uuid_map`` paths, and recent runs."""
    try:
        return get_chain_archive_status(batch_id, target_obs_path=target_obs_path)
    except KeyError:
        raise HTTPException(status_code=404, detail="链式批次不存在")
    except ChainValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/{batch_id}/archive")
def trigger_chain_archive(
    batch_id: str,
    req: Optional[ChainArchiveTriggerRequest] = None,
    async_mode: Optional[bool] = Query(None),
    user: dict = Depends(require_operator),
):
    """Trigger or retry final ``uuid_map`` archiving with optional dynamic target OBS override.

    Pass ``async_mode=true`` (body or query) to launch archiving in the background and return
    immediately with ``status='running'`` + live progress metadata (prevents HTTP timeouts on
    large batches and idempotently attaches to an existing in-flight run on the same target).
    """
    body = req or ChainArchiveTriggerRequest()
    eff_target = body.target_obs_path or body.target_obs_uri or body.archive_target
    eff_async = body.async_mode if async_mode is None else bool(async_mode)
    trigger_src = "retry" if body.retry_failed else "manual"
    try:
        if eff_async:
            return start_chain_archive_async(
                batch_id,
                target_obs_path=eff_target,
                target_subdir=body.archive_subdir,
                case_ids=body.case_ids,
                trigger_source=trigger_src,
                only_final_passed=body.only_final_passed,
                upload_to_obs=body.upload_to_obs,
                triggered_by=user.get("username") or "",
            )
        return archive_chain_batch(
            batch_id,
            target_obs_path=eff_target,
            target_subdir=body.archive_subdir,
            case_ids=body.case_ids,
            trigger_source=trigger_src,
            only_final_passed=body.only_final_passed,
            upload_to_obs=body.upload_to_obs,
            triggered_by=user.get("username") or "",
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="链式批次不存在")
    except ArchiveAlreadyRunningError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ChainValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{batch_id}")
async def delete_chain_batch(batch_id: str, user: dict = Depends(require_admin)):
    with get_connection() as conn:
        brow = conn.execute("SELECT status FROM chain_batches WHERE id = ?", (batch_id,)).fetchone()
        if not brow:
            raise HTTPException(status_code=404, detail="链式批次不存在")
        if brow["status"] == "running":
            raise HTTPException(status_code=400, detail="运行中的链式批次不可直接删除，请先取消或等待完成")
        conn.execute("DELETE FROM chain_archive_entries WHERE batch_id = ?", (batch_id,))
        conn.execute("DELETE FROM chain_archive_runs WHERE batch_id = ?", (batch_id,))
        conn.execute("DELETE FROM chain_case_stage_runs WHERE batch_id = ?", (batch_id,))
        conn.execute("DELETE FROM chain_cases WHERE batch_id = ?", (batch_id,))
        conn.execute("DELETE FROM chain_stages WHERE batch_id = ?", (batch_id,))
        conn.execute("DELETE FROM chain_batches WHERE id = ?", (batch_id,))
    return {"deleted": True, "batch_id": batch_id}
