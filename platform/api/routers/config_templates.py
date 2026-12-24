from datetime import datetime
import json
from typing import Any, Iterable, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from ..core.config import settings
from ..core.database import get_connection
from ..core.security import get_current_user
from ..models.config_template import (
    ConfigTemplateCreate,
    ConfigTemplateEnsureRequest,
    ConfigTemplateEnsureResponse,
    ConfigTemplateInfo,
    ConfigTemplateUpdate,
    ConfigTemplateValidationError,
    DEFAULT_GENERAL_AGENT_HARNESS,
    DEFAULT_GENERAL_AGENT_IMAGE,
    DEFAULT_GENERAL_AGENT_TEMPLATE_NAME,
    build_default_general_agent_template,
    canonical_template_harness,
    normalize_archive_config,
    normalize_harness_config,
    normalize_model_config,
    normalize_pipeline_config,
    normalize_qc_config,
    normalize_tags,
    serialize_template_row,
)

router = APIRouter(prefix="/api/config-templates", tags=["config-templates"])


def _row_to_info(row) -> ConfigTemplateInfo:
    return ConfigTemplateInfo(**serialize_template_row(dict(row)))


def _resolve_default_template_env_overrides(
    conn,
    *,
    harness_type: Optional[str] = None,
) -> dict[str, Any]:
    """Detect active image / harness / harness_config / queue / sandbox defaults from DB."""
    overrides: dict[str, Any] = {}
    want_harness = str(harness_type or "").strip()

    # 1. Detect active image & default harness from images / image_harness_map
    detected_image = ""
    detected_harness = want_harness
    try:
        if want_harness:
            want_canon = canonical_template_harness(want_harness)
            img_rows = conn.execute(
                """SELECT i.address, i.harness_type, COALESCE(m.is_default, 0) AS map_default
                   FROM images i
                   LEFT JOIN image_harness_map m ON m.image_id = i.id
                   WHERE COALESCE(i.enabled, 1) = 1
                   ORDER BY map_default DESC, i.id DESC"""
            ).fetchall()
            for r in img_rows:
                addr = str(r["address"] or "").strip()
                if not addr:
                    continue
                if canonical_template_harness(r["harness_type"]) == want_canon:
                    detected_image = addr
                    break
            if not detected_image and img_rows:
                detected_image = str(img_rows[0]["address"] or "").strip()
        else:
            img_row = conn.execute(
                """SELECT i.address, COALESCE(m.harness_type, i.harness_type) AS eff_harness,
                          COALESCE(m.is_default, 0) AS map_default
                   FROM images i
                   LEFT JOIN image_harness_map m ON m.image_id = i.id
                   WHERE COALESCE(i.enabled, 1) = 1
                   ORDER BY map_default DESC, i.id DESC
                   LIMIT 1"""
            ).fetchone()
            if img_row:
                detected_image = str(img_row["address"] or "").strip()
                eff_h = str(img_row["eff_harness"] or "").strip()
                if eff_h:
                    detected_harness = eff_h
    except Exception:
        pass

    eff_harness = detected_harness or DEFAULT_GENERAL_AGENT_HARNESS
    overrides["harness_type"] = eff_harness
    overrides["image_name"] = detected_image or DEFAULT_GENERAL_AGENT_IMAGE

    # 2. Detect matching default harness_config & published version
    try:
        hc_row = conn.execute(
            """SELECT id FROM harness_configs
               WHERE harness_type = ?
               ORDER BY COALESCE(is_default, 0) DESC, id ASC
               LIMIT 1""",
            (eff_harness,),
        ).fetchone()
        if hc_row:
            hc_id = int(hc_row["id"])
            overrides["harness_config_id"] = hc_id
            ver_row = conn.execute(
                """SELECT id FROM harness_config_versions
                   WHERE config_id = ? AND status = 'published'
                   ORDER BY id DESC
                   LIMIT 1""",
                (hc_id,),
            ).fetchone()
            if ver_row:
                overrides["harness_config_version_id"] = int(ver_row["id"])
    except Exception:
        pass

    # 3. Detect active non-paused queue
    try:
        q_row = conn.execute(
            """SELECT id FROM task_queues
               WHERE COALESCE(enabled, 1) = 1 AND COALESCE(paused, 0) = 0
               ORDER BY COALESCE(is_default_for_specialty, 0) DESC,
                        COALESCE(priority, 0) DESC,
                        id ASC
               LIMIT 1"""
        ).fetchone()
        if q_row and str(q_row["id"] or "").strip():
            overrides["queue_id"] = str(q_row["id"]).strip()
    except Exception:
        pass

    # 4. Detect default sandbox_config if registered
    try:
        sbx_row = conn.execute(
            """SELECT id FROM sandbox_configs
               ORDER BY COALESCE(is_default, 0) DESC, id ASC
               LIMIT 1"""
        ).fetchone()
        if sbx_row:
            overrides["sandbox_config_id"] = int(sbx_row["id"])
    except Exception:
        pass

    return overrides


def build_default_general_agent_template_for_env(
    conn=None,
    **overrides: Any,
) -> dict[str, Any]:
    """Build the ``general-agent`` default template enriched with current DB environment assets."""
    clean_overrides = {k: v for k, v in overrides.items() if v is not None}

    def _build(c) -> dict[str, Any]:
        env_defaults = _resolve_default_template_env_overrides(
            c,
            harness_type=clean_overrides.get("harness_type"),
        )
        merged = {**env_defaults, **clean_overrides}
        return build_default_general_agent_template(**merged)

    if conn is not None:
        return _build(conn)
    with get_connection() as c:
        return _build(c)


def ensure_default_general_agent_template(
    owner: str,
    *,
    conn=None,
    only_if_empty: bool = False,
    make_default_if_none: bool = True,
    **overrides: Any,
) -> tuple[dict[str, Any], bool]:
    """Idempotently seed ``默认配置模板（general-agent）`` for ``owner``.

    Never overwrites an existing template with the same name or any user-modified template.
    When ``only_if_empty=True`` and the owner already has any template, returns the existing
    default/oldest template with ``created=False``.
    """
    clean_owner = str(owner or "").strip()
    if not clean_owner:
        raise ConfigTemplateValidationError("owner 不能为空")

    target_name = str(overrides.get("name") or DEFAULT_GENERAL_AGENT_TEMPLATE_NAME).strip() or DEFAULT_GENERAL_AGENT_TEMPLATE_NAME

    def _run(c) -> tuple[dict[str, Any], bool]:
        existing_named = c.execute(
            "SELECT * FROM config_templates WHERE owner = ? AND name = ? ORDER BY id ASC LIMIT 1",
            (clean_owner, target_name),
        ).fetchone()
        if existing_named:
            return serialize_template_row(dict(existing_named)), False

        if only_if_empty:
            existing_any = c.execute(
                "SELECT * FROM config_templates WHERE owner = ? ORDER BY is_default DESC, id ASC LIMIT 1",
                (clean_owner,),
            ).fetchone()
            if existing_any:
                return serialize_template_row(dict(existing_any)), False

        tpl_payload = build_default_general_agent_template_for_env(conn=c, **overrides)
        has_default = c.execute(
            "SELECT 1 FROM config_templates WHERE owner = ? AND is_default = 1 LIMIT 1",
            (clean_owner,),
        ).fetchone()
        is_default = 1 if (make_default_if_none and not has_default) else 0
        now = datetime.now().isoformat()

        cursor = c.execute(
            """INSERT INTO config_templates
               (name, description, owner, is_default, harness_type, model_base_url, invite_code,
                model_api_type, model_id, agents_json, image_name, code_repo_id,
                pipeline_config_json, qc_config_json, tags_json, model_config_json,
                harness_config_json, archive_config_json,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                tpl_payload["name"],
                tpl_payload["description"],
                clean_owner,
                is_default,
                tpl_payload["harness_type"],
                tpl_payload["model_base_url"],
                tpl_payload["invite_code"],
                tpl_payload["model_api_type"],
                tpl_payload["model_id"],
                tpl_payload["agents_json"],
                tpl_payload["image_name"],
                tpl_payload["code_repo_id"],
                json.dumps(tpl_payload["pipeline_config"], ensure_ascii=False),
                json.dumps(tpl_payload["qc_config"], ensure_ascii=False),
                json.dumps(tpl_payload["tags"], ensure_ascii=False),
                json.dumps(tpl_payload["model_config"], ensure_ascii=False),
                json.dumps(tpl_payload["harness_config"], ensure_ascii=False),
                json.dumps(tpl_payload.get("archive_config") or normalize_archive_config({}), ensure_ascii=False),
                now,
                now,
            ),
        )
        row = c.execute("SELECT * FROM config_templates WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return serialize_template_row(dict(row)), True

    if conn is not None:
        return _run(conn)
    with get_connection() as c:
        return _run(c)


def ensure_defaults(
    owners: Optional[Iterable[str]] = None,
    *,
    only_if_empty: bool = True,
) -> list[dict[str, Any]]:
    """Startup / bootstrap idempotent seeder for ``general-agent`` default config templates."""
    seeded: list[dict[str, Any]] = []
    with get_connection() as conn:
        target_owners: list[str] = []
        if owners is not None:
            for item in owners:
                uname = str(item or "").strip()
                if uname and uname not in target_owners:
                    target_owners.append(uname)
        else:
            try:
                rows = conn.execute(
                    "SELECT username FROM users WHERE COALESCE(is_active, 1) = 1 AND role = 'admin' ORDER BY id ASC"
                ).fetchall()
                for r in rows:
                    uname = str(r["username"] or "").strip()
                    if uname and uname not in target_owners:
                        target_owners.append(uname)
            except Exception:
                pass
            if not target_owners and getattr(settings, "ADMIN_USERNAME", ""):
                target_owners.append(str(settings.ADMIN_USERNAME).strip())

        for uname in target_owners:
            tpl, created = ensure_default_general_agent_template(
                uname,
                conn=conn,
                only_if_empty=only_if_empty,
            )
            seeded.append({"owner": uname, "created": created, "id": tpl["id"], "name": tpl["name"]})
    return seeded


@router.get("/default-preset/general-agent")
def get_default_general_agent_preset(
    harness_type: Optional[str] = Query(None),
    release_tag: Optional[str] = Query(None),
    user: dict = Depends(get_current_user),
):
    """Return a read-only, environment-adapted ``general-agent`` default config template JSON."""
    try:
        return build_default_general_agent_template_for_env(
            harness_type=harness_type,
            release_tag=release_tag,
        )
    except ConfigTemplateValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/ensure-default", response_model=ConfigTemplateEnsureResponse)
def ensure_my_default_template(
    req: Optional[ConfigTemplateEnsureRequest] = Body(default=None),
    user: dict = Depends(get_current_user),
):
    """Idempotently initialize ``默认配置模板（general-agent）`` for the current user."""
    body = req or ConfigTemplateEnsureRequest()
    try:
        tpl_dict, created = ensure_default_general_agent_template(
            user["username"],
            only_if_empty=bool(body.only_if_empty),
            harness_type=body.harness_type,
            release_tag=body.release_tag,
        )
    except ConfigTemplateValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ConfigTemplateEnsureResponse(created=created, template=ConfigTemplateInfo(**tpl_dict))


@router.get("", response_model=list[ConfigTemplateInfo])
def list_templates(
    default: bool = False,
    harness_type: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    user: dict = Depends(get_current_user),
):
    with get_connection() as conn:
        if default:
            rows = conn.execute(
                "SELECT * FROM config_templates WHERE owner = ? AND is_default = 1 LIMIT 1",
                (user["username"],),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM config_templates WHERE owner = ? ORDER BY is_default DESC, updated_at DESC",
                (user["username"],),
            ).fetchall()
    items = [_row_to_info(r) for r in rows]
    if harness_type:
        want = canonical_template_harness(harness_type)
        items = [
            item
            for item in items
            if canonical_template_harness(item.harness_type) in (want, "common", "")
        ]
    if q:
        kw = q.strip().lower()
        items = [
            item
            for item in items
            if (
                kw in str(item.id)
                or kw in (item.name or "").lower()
                or kw in (item.description or "").lower()
                or any(kw in t.lower() for t in (item.tags or []))
            )
        ]
    return items


@router.get("/{template_id}", response_model=ConfigTemplateInfo)
def get_template(template_id: int, user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM config_templates WHERE id = ? AND owner = ?",
            (template_id, user["username"]),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="模板不存在")
    return _row_to_info(row)


@router.post("", response_model=ConfigTemplateInfo)
def create_template(req: ConfigTemplateCreate, user: dict = Depends(get_current_user)):
    fields_set = set(req.model_fields_set)
    try:
        pipeline_cfg = normalize_pipeline_config(req.pipeline_config)
        qc_cfg = normalize_qc_config(req.qc_config)
        tags = normalize_tags(req.tags)
        archive_cfg = normalize_archive_config(req.archive_config)
        models_cfg = normalize_model_config(
            req.models_config,
            legacy_model_id=req.model_id,
            legacy_base_url=req.model_base_url,
            legacy_invite_code=req.invite_code if "invite_code" in fields_set else "",
            legacy_agents_json=req.agents_json,
        )
        eff_harness_in = (
            (req.harness_config or {}).get("harness_type")
            if ("harness_config" in fields_set and "harness_type" not in fields_set and isinstance(req.harness_config, dict))
            else req.harness_type
        )
        harness_cfg = normalize_harness_config(
            req.harness_config,
            legacy_harness_type=eff_harness_in or req.harness_type,
            legacy_model_api_type=req.model_api_type,
        )
        # Keep top-level harness_type and harness_config.harness_type synchronized
        if "harness_type" in fields_set and req.harness_type:
            harness_cfg["harness_type"] = req.harness_type.strip()
        final_harness_type = harness_cfg["harness_type"]
        final_model_api_type = harness_cfg.get("model_api_type") or req.model_api_type
        final_model_id = models_cfg["main"]["model_name"] or req.model_id
        final_model_base_url = models_cfg["main"]["url"] or req.model_base_url
        final_invite_code = models_cfg["main"]["invite_code"] or req.invite_code or "pangu"
        if not models_cfg["main"]["invite_code"]:
            models_cfg["main"]["invite_code"] = final_invite_code
    except ConfigTemplateValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    now = datetime.now().isoformat()
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT COUNT(*) as cnt FROM config_templates WHERE owner = ?",
            (user["username"],),
        ).fetchone()
        is_default = 1 if existing["cnt"] == 0 else 0

        cursor = conn.execute(
            """INSERT INTO config_templates
               (name, description, owner, is_default, harness_type, model_base_url, invite_code,
                model_api_type, model_id, agents_json, image_name, code_repo_id,
                pipeline_config_json, qc_config_json, tags_json, model_config_json,
                harness_config_json, archive_config_json,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                req.name.strip() or "默认配置",
                (req.description or "").strip(),
                user["username"],
                is_default,
                final_harness_type,
                final_model_base_url,
                final_invite_code,
                final_model_api_type,
                final_model_id,
                req.agents_json,
                req.image_name,
                req.code_repo_id,
                json.dumps(pipeline_cfg, ensure_ascii=False),
                json.dumps(qc_cfg, ensure_ascii=False),
                json.dumps(tags, ensure_ascii=False),
                json.dumps(models_cfg, ensure_ascii=False),
                json.dumps(harness_cfg, ensure_ascii=False),
                json.dumps(archive_cfg, ensure_ascii=False),
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM config_templates WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return _row_to_info(row)


@router.put("/{template_id}", response_model=ConfigTemplateInfo)
def update_template(template_id: int, req: ConfigTemplateUpdate, user: dict = Depends(get_current_user)):
    fields_set = set(req.model_fields_set)
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM config_templates WHERE id = ? AND owner = ?",
            (template_id, user["username"]),
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="模板不存在")

        cur = serialize_template_row(dict(existing))
        updates: dict = {}

        if req.name is not None:
            updates["name"] = req.name.strip() or cur["name"]
        if req.description is not None:
            updates["description"] = req.description.strip()
        if req.agents_json is not None:
            updates["agents_json"] = req.agents_json
        if req.image_name is not None:
            updates["image_name"] = req.image_name
        if "code_repo_id" in fields_set:
            updates["code_repo_id"] = req.code_repo_id

        try:
            if req.pipeline_config is not None:
                pipeline_cfg = normalize_pipeline_config(req.pipeline_config)
                updates["pipeline_config_json"] = json.dumps(pipeline_cfg, ensure_ascii=False)
            if req.qc_config is not None:
                qc_cfg = normalize_qc_config(req.qc_config)
                updates["qc_config_json"] = json.dumps(qc_cfg, ensure_ascii=False)
            if req.tags is not None:
                tags = normalize_tags(req.tags)
                updates["tags_json"] = json.dumps(tags, ensure_ascii=False)
            if req.archive_config is not None:
                archive_cfg = normalize_archive_config(req.archive_config)
                updates["archive_config_json"] = json.dumps(archive_cfg, ensure_ascii=False)

            # Sync model_config <-> legacy flat fields
            if req.models_config is not None or any(
                k in fields_set for k in ("model_id", "model_base_url", "invite_code", "agents_json")
            ):
                base_models = req.models_config if req.models_config is not None else cur["models_config"]
                merged_models = normalize_model_config(
                    base_models,
                    legacy_model_id=req.model_id if req.model_id is not None else cur["model_id"],
                    legacy_base_url=req.model_base_url if req.model_base_url is not None else cur["model_base_url"],
                    legacy_invite_code=req.invite_code if req.invite_code is not None else cur["invite_code"],
                    legacy_agents_json=req.agents_json if req.agents_json is not None else cur["agents_json"],
                )
                # Explicit legacy flat updates override main when models_config itself was not sent
                if req.models_config is None:
                    if req.model_id is not None:
                        merged_models["main"]["model_name"] = req.model_id.strip()
                    if req.model_base_url is not None:
                        merged_models["main"]["url"] = req.model_base_url.strip()
                    if req.invite_code is not None:
                        merged_models["main"]["invite_code"] = req.invite_code.strip()
                updates["model_config_json"] = json.dumps(merged_models, ensure_ascii=False)
                updates["model_id"] = merged_models["main"]["model_name"]
                updates["model_base_url"] = merged_models["main"]["url"]
                updates["invite_code"] = merged_models["main"]["invite_code"] or cur["invite_code"] or "pangu"

            # Sync harness_config <-> harness_type / model_api_type
            if req.harness_config is not None or req.harness_type is not None or req.model_api_type is not None:
                raw_hcfg = dict(req.harness_config) if req.harness_config is not None else dict(cur["harness_config"])
                if req.harness_type is not None:
                    raw_hcfg["harness_type"] = req.harness_type.strip()
                if req.model_api_type is not None:
                    raw_hcfg["model_api_type"] = req.model_api_type.strip()
                merged_hcfg = normalize_harness_config(
                    raw_hcfg,
                    legacy_harness_type=cur["harness_type"],
                    legacy_model_api_type=cur["model_api_type"],
                )
                updates["harness_config_json"] = json.dumps(merged_hcfg, ensure_ascii=False)
                updates["harness_type"] = merged_hcfg["harness_type"]
                updates["model_api_type"] = merged_hcfg.get("model_api_type") or ""
        except ConfigTemplateValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if not updates:
            return _row_to_info(existing)

        updates["updated_at"] = datetime.now().isoformat()
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [template_id, user["username"]]
        conn.execute(
            f"UPDATE config_templates SET {set_clause} WHERE id = ? AND owner = ?",
            values,
        )
        row = conn.execute("SELECT * FROM config_templates WHERE id = ?", (template_id,)).fetchone()
    return _row_to_info(row)


@router.delete("/{template_id}")
def delete_template(template_id: int, user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM config_templates WHERE id = ? AND owner = ?",
            (template_id, user["username"]),
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="模板不存在")
        conn.execute("DELETE FROM config_templates WHERE id = ?", (template_id,))
    return {"message": "模板已删除"}


@router.put("/{template_id}/set-default")
def set_default(template_id: int, user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM config_templates WHERE id = ? AND owner = ?",
            (template_id, user["username"]),
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="模板不存在")
        conn.execute(
            "UPDATE config_templates SET is_default = 0 WHERE owner = ?",
            (user["username"],),
        )
        conn.execute(
            "UPDATE config_templates SET is_default = 1 WHERE id = ?",
            (template_id,),
        )
    return {"message": "已设为默认模板"}
