"""配置模板：共享资源（所有人可见、可选，创建者和管理员可编辑），不存 Key。

两类：智能体模板（新建任务页四个页签的内容）和算子模板（reformat 等 reuse 步骤的高级配置 + 规则）。
内容存在 params_json；旧列同步写入，兼容只读旧列的老代码。
"""

import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException

from ..core.database import get_connection
from ..core.security import get_current_user
from ..models.config_template import ConfigTemplateCreate, ConfigTemplateInfo, ConfigTemplateUpdate
from ..services import config_template_params as ctp
from ..services import secrets

router = APIRouter(prefix="/api/config-templates", tags=["config-templates"])


def _info(row, user: dict) -> ConfigTemplateInfo:
    d = dict(row)
    d["kind"] = d.get("kind") or ctp.KIND_AGENT
    # 不带 key；invite_code 打码（能拿去申请 key），建实例时后端按 id 读原文
    d["params"] = secrets.mask_create_params(ctp.strip_secrets(ctp.load_params(d)))
    d["agents_json"] = json.dumps(d["params"].get("agents") or [], ensure_ascii=False)
    d["invite_code"] = secrets.mask_secret(d.get("invite_code"))
    d["can_edit"] = d["owner"] == user["username"] or user.get("role") == "admin"
    d["harness_type"] = d.get("harness_type") or "openclaw"
    for k in ("model_base_url", "invite_code", "model_api_type", "model_id", "image_name",
              "created_at", "updated_at"):
        d[k] = str(d.get(k) or "")
    return ConfigTemplateInfo(**{k: v for k, v in d.items() if k in ConfigTemplateInfo.model_fields})


def _params_from_request(kind: str, req, original: dict | None = None) -> dict:
    """original：编辑 / 复制时的原模板内容，用来把原样提交回来的打码 invite_code 换回原文。"""
    if req.params is not None:
        params = req.params
    else:
        legacy = {k: getattr(req, k, None) for k in ctp.LEGACY_COLUMNS}
        try:
            agents = json.loads(getattr(req, "agents_json", None) or "[]")
        except ValueError:
            agents = []
        params = {**{k: v for k, v in legacy.items() if v not in (None, "")},
                  **({"agents": agents} if agents else {})}
    if original:
        params = secrets.restore_invite_codes(params, original)
    bad = secrets.masked_invite_fields(params)
    if bad:
        raise HTTPException(status_code=400, detail=f"{'、'.join(bad)} 是打码后的值，请重新填写 Invite Code")
    try:
        return ctp.normalize(kind, params)
    except ctp.ConfigTemplateError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ValueError as e:      # 算子模板的覆盖项校验（PipelineTemplateError）
        raise HTTPException(status_code=400, detail=str(e))


def _editable(conn, template_id: int, user: dict) -> dict:
    row = conn.execute("SELECT * FROM config_templates WHERE id = ?", (template_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="模板不存在")
    row = dict(row)
    if row["owner"] != user["username"] and user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="只有创建者或管理员可以修改这个模板")
    return row


@router.get("", response_model=list[ConfigTemplateInfo])
def list_templates(default: bool = False, kind: str = "", mine: bool = False,
                   user: dict = Depends(get_current_user)):
    """default=true：只取自己的默认模板（新建任务页自动带入）；mine=true：只列自己的；kind 过滤类型。"""
    sql, args = "SELECT * FROM config_templates WHERE 1=1", []
    if default:
        sql += " AND owner = ? AND is_default = 1"
        args.append(user["username"])
    elif mine:
        sql += " AND owner = ?"
        args.append(user["username"])
    if kind:
        sql += " AND COALESCE(kind, 'agent') = ?"
        args.append(kind)
    sql += " ORDER BY (owner = ?) DESC, is_default DESC, updated_at DESC"
    args.append(user["username"])
    if default:
        sql += " LIMIT 1"
    with get_connection() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [_info(r, user) for r in rows]


@router.get("/{template_id}", response_model=ConfigTemplateInfo)
def get_template(template_id: int, user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM config_templates WHERE id = ?", (template_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="模板不存在")
    return _info(row, user)


@router.post("", response_model=ConfigTemplateInfo)
def create_template(req: ConfigTemplateCreate, user: dict = Depends(get_current_user)):
    kind = req.kind or ctp.KIND_AGENT
    if kind not in ctp.KINDS:
        raise HTTPException(status_code=400, detail=f"模板类型只能是 {ctp.KINDS}")
    original = None
    with get_connection() as conn:
        if req.copy_from:
            src = conn.execute("SELECT * FROM config_templates WHERE id = ?", (req.copy_from,)).fetchone()
            if not src:
                raise HTTPException(status_code=404, detail="要复制的模板不存在")
            original = ctp.load_params(dict(src))
    params = _params_from_request(kind, req, original)
    cols = ctp.legacy_columns(kind, params)
    now = datetime.now().isoformat()
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT COUNT(*) AS cnt FROM config_templates WHERE owner = ? AND COALESCE(kind,'agent') = 'agent'",
            (user["username"],),
        ).fetchone()
        is_default = 1 if kind == ctp.KIND_AGENT and existing["cnt"] == 0 else 0
        cursor = conn.execute(
            """INSERT INTO config_templates
               (name, owner, is_default, kind, params_json, harness_type, model_base_url, invite_code,
                model_api_type, model_id, agents_json, image_name, code_repo_id, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (req.name, user["username"], is_default, kind, json.dumps(params, ensure_ascii=False),
             cols["harness_type"], cols["model_base_url"], cols["invite_code"], cols["model_api_type"],
             cols["model_id"], cols["agents_json"], cols["image_name"], cols["code_repo_id"], now, now),
        )
        row = conn.execute("SELECT * FROM config_templates WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return _info(row, user)


@router.put("/{template_id}", response_model=ConfigTemplateInfo)
def update_template(template_id: int, req: ConfigTemplateUpdate, user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        existing = _editable(conn, template_id, user)
        kind = existing.get("kind") or ctp.KIND_AGENT
        updates: dict = {}
        if req.name is not None:
            updates["name"] = req.name
        legacy_given = any(getattr(req, k) is not None for k in (*ctp.LEGACY_COLUMNS, "agents_json"))
        if req.params is not None or legacy_given:
            if req.params is None:
                # 旧客户端只改了旧字段：在现有 params 上覆盖
                base = ctp.load_params(existing)
                for k in ctp.LEGACY_COLUMNS:
                    if getattr(req, k) is not None:
                        base[k] = getattr(req, k)
                if req.agents_json is not None:
                    try:
                        base["agents"] = json.loads(req.agents_json or "[]")
                    except ValueError:
                        raise HTTPException(status_code=400, detail="agents_json 不是合法 JSON")
                req = req.model_copy(update={"params": base})
            params = _params_from_request(kind, req, ctp.load_params(existing))
            updates["params_json"] = json.dumps(params, ensure_ascii=False)
            updates.update(ctp.legacy_columns(kind, params))
        if updates:
            updates["updated_at"] = datetime.now().isoformat()
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            conn.execute(f"UPDATE config_templates SET {set_clause} WHERE id = ?",
                         [*updates.values(), template_id])
        row = conn.execute("SELECT * FROM config_templates WHERE id = ?", (template_id,)).fetchone()
    return _info(row, user)


@router.delete("/{template_id}")
def delete_template(template_id: int, user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        _editable(conn, template_id, user)
        conn.execute("DELETE FROM config_templates WHERE id = ?", (template_id,))
    return {"message": "模板已删除"}


@router.put("/{template_id}/set-default")
def set_default(template_id: int, user: dict = Depends(get_current_user)):
    """默认模板按人算：只能把自己的智能体模板设为默认（新建任务页自动带入）。"""
    with get_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM config_templates WHERE id = ? AND owner = ?",
            (template_id, user["username"]),
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="模板不存在或不是你创建的")
        if (dict(existing).get("kind") or ctp.KIND_AGENT) != ctp.KIND_AGENT:
            raise HTTPException(status_code=400, detail="算子模板不能设为默认")
        conn.execute("UPDATE config_templates SET is_default = 0 WHERE owner = ?", (user["username"],))
        conn.execute("UPDATE config_templates SET is_default = 1 WHERE id = ?", (template_id,))
    return {"message": "已设为默认模板"}
