"""问题单（Issue）—— 基本信息 / 定性 / 分派 / 跟踪状态 / 闭环复盘 / 值班排班。

设计要点：
  - 全部存在 platform.db（issues / issue_comments / issue_status_histories / oncall_schedules）。
  - 关联任务/实例只是文本字段，不做外键，实例清理后问题单仍保留。
  - 权限：所有登录用户可看、可提单、可评论；分派、状态流转、编辑限 operator+；
    值班排班限 admin。
  - 状态流转用 models/issue.py 的 TRANSITIONS 白名单；进入 resolved 必填根因+解决说明，
    进入 closed 必须已完成复盘（retro_completed_at 非空）。
"""
import json
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from ..services.issue_store import get_issue_connection as get_connection, ensure_issue_db
from ..core.security import get_current_user, require_admin, require_operator
from ..models.issue import (
    CATEGORIES,
    ROOT_CAUSE_CATEGORIES,
    SEVERITIES,
    SOURCE_LABELS,
    STATUS_LABELS,
    TRANSITIONS,
    IssueAssign,
    IssueCommentCreate,
    IssueCommentInfo,
    IssueCreate,
    IssueDetail,
    IssueFromInstance,
    IssueHistoryInfo,
    IssueInfo,
    IssueList,
    IssueListItem,
    IssueRetrospective,
    IssueTransition,
    IssueUpdate,
    OncallCreate,
    OncallInfo,
)

router = APIRouter(prefix="/api/issues", tags=["issues"])

_JSON_FIELDS = ("collaborators", "action_items")


def _row_to_dict(row: dict) -> dict:
    d = dict(row)
    for f in _JSON_FIELDS:
        raw = d.get(f)
        try:
            d[f] = json.loads(raw) if raw else []
        except Exception:
            d[f] = []
    return d


def _fetch_issue(conn, issue_id: int) -> dict:
    row = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="问题单不存在")
    return _row_to_dict(dict(row))


def _current_oncall(conn) -> list[dict]:
    today = date.today().isoformat()
    rows = conn.execute(
        """SELECT * FROM oncall_schedules
           WHERE start_date <= ? AND end_date >= ?
           ORDER BY start_date, id""",
        (today, today),
    ).fetchall()
    return [dict(r) for r in rows]


def _validate_severity(sev: str):
    if sev not in SEVERITIES:
        raise HTTPException(status_code=400, detail=f"非法级别: {sev}")


def _validate_category(cat: str):
    if cat not in CATEGORIES:
        raise HTTPException(status_code=400, detail=f"非法分类: {cat}")


def _next_code(conn, day: str) -> str:
    prefix = f"ISS-{day.replace('-', '')}-"
    row = conn.execute(
        "SELECT code FROM issues WHERE code LIKE ? ORDER BY code DESC LIMIT 1",
        (prefix + "%",),
    ).fetchone()
    seq = 1
    if row:
        try:
            seq = int(row["code"].rsplit("-", 1)[1]) + 1
        except Exception:
            seq = 1
    return f"{prefix}{seq:04d}"


def _insert_issue(conn, data: dict, user: dict) -> int:
    """写 issues 行；code 冲突时重算重试。"""
    for _ in range(5):
        day = conn.execute("SELECT date('now','localtime') AS d").fetchone()["d"]
        code = _next_code(conn, day)
        cur = conn.execute(
            """INSERT INTO issues
               (code, title, description, source, task_id, instance_id, reporter,
                severity, category, impact, assignee, owner, collaborators, oncall_username)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                code, data["title"], data.get("description") or "",
                data.get("source") or "manual", data.get("task_id") or "",
                data.get("instance_id") or "", user["username"],
                data["severity"], data["category"], data.get("impact") or "",
                data.get("assignee") or "", data.get("owner") or "",
                json.dumps(data.get("collaborators") or [], ensure_ascii=False),
                data.get("oncall_username") or "",
            ),
        )
        issue_id = cur.lastrowid
        conn.execute(
            """INSERT INTO issue_status_histories (issue_id, from_status, to_status, operator, note)
               VALUES (?, '', 'open', ?, '创建问题单')""",
            (issue_id, user["username"]),
        )
        return issue_id
    raise HTTPException(status_code=500, detail="生成问题单元号失败，请重试")


# ── 元数据 / 值班（静态段需在 /{issue_id} 之前） ──

@router.get("/meta")
def get_meta(user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        oncall = _current_oncall(conn)
    return {
        "severities": list(SEVERITIES),
        "categories": list(CATEGORIES),
        "root_cause_categories": list(ROOT_CAUSE_CATEGORIES),
        "status_labels": STATUS_LABELS,
        "source_labels": SOURCE_LABELS,
        "transitions": TRANSITIONS,
        "oncall_now": [r["username"] for r in oncall],
    }


@router.get("/oncall/current", response_model=list[OncallInfo])
def oncall_current(user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        return [OncallInfo(**r) for r in _current_oncall(conn)]


@router.get("/oncall", response_model=list[OncallInfo])
def list_oncall(user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM oncall_schedules ORDER BY start_date DESC, id DESC LIMIT 200"
        ).fetchall()
    return [OncallInfo(**dict(r)) for r in rows]


@router.post("/oncall", response_model=OncallInfo)
def create_oncall(req: OncallCreate, user: dict = Depends(require_admin)):
    if not req.username.strip():
        raise HTTPException(status_code=400, detail="值班人不能为空")
    if req.start_date > req.end_date:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
    with get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO oncall_schedules (username, role, start_date, end_date, note, created_by)
               VALUES (?,?,?,?,?,?)""",
            (req.username.strip(), req.role, req.start_date, req.end_date, req.note, user["username"]),
        )
        row = conn.execute("SELECT * FROM oncall_schedules WHERE id = ?", (cur.lastrowid,)).fetchone()
    return OncallInfo(**dict(row))


@router.delete("/oncall/{schedule_id}")
def delete_oncall(schedule_id: int, user: dict = Depends(require_admin)):
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM oncall_schedules WHERE id = ?", (schedule_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="排班不存在")
    return {"ok": True}


@router.get("/by-entity")
def by_entity(
    task_id: str = "",
    instance_id: str = "",
    user: dict = Depends(get_current_user),
):
    if not task_id and not instance_id:
        raise HTTPException(status_code=400, detail="需要 task_id 或 instance_id")
    clauses, params = [], []
    if task_id:
        clauses.append("task_id = ?")
        params.append(task_id)
    if instance_id:
        clauses.append("instance_id = ?")
        params.append(instance_id)
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT * FROM issues WHERE {' OR '.join(clauses)} ORDER BY created_at DESC, id DESC LIMIT 100",
            params,
        ).fetchall()
    return [IssueListItem(**_to_list_item(r)) for r in rows]


def _to_list_item(row) -> dict:
    d = dict(row)
    d["retro_completed"] = bool(d.get("retro_completed_at"))
    return d


@router.post("/from-instance")
def from_instance(req: IssueFromInstance, user: dict = Depends(require_operator)):
    _validate_severity(req.severity)
    _validate_category(req.category)
    with get_connection() as conn:
        inst = conn.execute(
            "SELECT * FROM task_instances WHERE id = ?", (req.instance_id,)
        ).fetchone()
        if not inst:
            raise HTTPException(status_code=404, detail="实例不存在")
        inst = dict(inst)
        title = req.title.strip() or f"实例 {inst['id']} 异常: {inst.get('name') or inst['id']}"
        err = (inst.get("error_summary") or "").strip()
        desc = req.description.strip()
        if not desc:
            desc = f"来源实例: {inst['id']}（{inst.get('name') or ''}）\n状态: {inst.get('status') or ''}\n"
            if err:
                desc += f"\n错误摘要:\n```\n{err[:4000]}\n```\n"
        oncall = [r["username"] for r in _current_oncall(conn)]
        issue_id = _insert_issue(
            conn,
            {
                "title": title,
                "description": desc,
                "source": "instance",
                "instance_id": str(inst["id"]),
                "task_id": inst.get("task_id") or "",
                "severity": req.severity,
                "category": req.category,
                "impact": req.impact,
                "assignee": req.assignee.strip() or (oncall[0] if oncall else ""),
                "oncall_username": ",".join(oncall),
            },
            user,
        )
        conn.commit()
        detail = _build_detail(conn, issue_id)
    return detail


# ── 问题单 CRUD ──

@router.get("", response_model=IssueList)
def list_issues(
    status: str = "",
    severity: str = "",
    assignee: str = "",
    category: str = "",
    keyword: str = "",
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: dict = Depends(get_current_user),
):
    where, params = [], []
    if status:
        where.append("status = ?")
        params.append(status)
    if severity:
        where.append("severity = ?")
        params.append(severity)
    if assignee:
        where.append("assignee = ?")
        params.append(assignee)
    if category:
        where.append("category = ?")
        params.append(category)
    if keyword:
        where.append("(title LIKE ? OR code LIKE ? OR description LIKE ?)")
        like = f"%{keyword}%"
        params.extend([like, like, like])
    w = ("WHERE " + " AND ".join(where)) if where else ""
    with get_connection() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS cnt FROM issues {w}", params).fetchone()["cnt"]
        rows = conn.execute(
            f"SELECT * FROM issues {w} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            params + [page_size, (page - 1) * page_size],
        ).fetchall()
    return IssueList(
        items=[IssueListItem(**_to_list_item(r)) for r in rows],
        total=total, page=page, page_size=page_size,
    )


@router.post("", response_model=IssueDetail)
def create_issue(req: IssueCreate, user: dict = Depends(get_current_user)):
    if not req.title.strip():
        raise HTTPException(status_code=400, detail="标题不能为空")
    _validate_severity(req.severity)
    _validate_category(req.category)
    with get_connection() as conn:
        oncall = [r["username"] for r in _current_oncall(conn)]
        assignee = req.assignee.strip()
        if not assignee and req.use_oncall and oncall:
            assignee = oncall[0]
        issue_id = _insert_issue(
            conn,
            {
                "title": req.title.strip(),
                "description": req.description,
                "source": req.source or "manual",
                "task_id": req.task_id,
                "instance_id": req.instance_id,
                "severity": req.severity,
                "category": req.category,
                "impact": req.impact,
                "assignee": assignee,
                "owner": req.owner,
                "collaborators": req.collaborators,
                "oncall_username": ",".join(oncall),
            },
            user,
        )
        conn.commit()
        detail = _build_detail(conn, issue_id)
    return detail


def _build_detail(conn, issue_id: int) -> dict:
    issue = _fetch_issue(conn, issue_id)
    comments = conn.execute(
        "SELECT * FROM issue_comments WHERE issue_id = ? ORDER BY created_at, id", (issue_id,)
    ).fetchall()
    histories = conn.execute(
        "SELECT * FROM issue_status_histories WHERE issue_id = ? ORDER BY created_at, id", (issue_id,)
    ).fetchall()
    issue["comments"] = [dict(r) for r in comments]
    issue["histories"] = [dict(r) for r in histories]
    return issue


@router.get("/{issue_id}", response_model=IssueDetail)
def get_issue(issue_id: int, user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        return IssueDetail(**_build_detail(conn, issue_id))


@router.patch("/{issue_id}", response_model=IssueDetail)
def update_issue(issue_id: int, req: IssueUpdate, user: dict = Depends(require_operator)):
    fields = req.model_dump(exclude_unset=True)
    if "severity" in fields:
        _validate_severity(fields["severity"])
    if "category" in fields:
        _validate_category(fields["category"])
    if "title" in fields and not (fields["title"] or "").strip():
        raise HTTPException(status_code=400, detail="标题不能为空")
    with get_connection() as conn:
        _fetch_issue(conn, issue_id)
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(
                f"UPDATE issues SET {sets}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                list(fields.values()) + [issue_id],
            )
        detail = _build_detail(conn, issue_id)
    return IssueDetail(**detail)


@router.post("/{issue_id}/assign", response_model=IssueDetail)
def assign_issue(issue_id: int, req: IssueAssign, user: dict = Depends(require_operator)):
    fields = req.model_dump(exclude_unset=True)
    with get_connection() as conn:
        _fetch_issue(conn, issue_id)
        sets, vals = [], []
        if "assignee" in fields:
            sets.append("assignee = ?")
            vals.append((fields["assignee"] or "").strip())
        if "owner" in fields:
            sets.append("owner = ?")
            vals.append((fields["owner"] or "").strip())
        if "collaborators" in fields:
            sets.append("collaborators = ?")
            vals.append(json.dumps(fields["collaborators"] or [], ensure_ascii=False))
        if sets:
            conn.execute(
                f"UPDATE issues SET {', '.join(sets)}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                vals + [issue_id],
            )
        detail = _build_detail(conn, issue_id)
    return IssueDetail(**detail)


@router.post("/{issue_id}/transition", response_model=IssueDetail)
def transition_issue(issue_id: int, req: IssueTransition, user: dict = Depends(require_operator)):
    if req.to_status not in STATUS_LABELS:
        raise HTTPException(status_code=400, detail=f"非法状态: {req.to_status}")
    with get_connection() as conn:
        issue = _fetch_issue(conn, issue_id)
        cur = issue["status"]
        if req.to_status not in TRANSITIONS.get(cur, []):
            raise HTTPException(
                status_code=400,
                detail=f"不允许从 {STATUS_LABELS.get(cur, cur)} 流转到 {STATUS_LABELS.get(req.to_status, req.to_status)}",
            )
        root_cause = req.root_cause.strip() or issue["root_cause"]
        resolution = req.resolution.strip() or issue["resolution"]
        if req.to_status == "resolved" and (not root_cause or not resolution):
            raise HTTPException(status_code=400, detail="标记为待验证前必须填写根因和解决说明")
        if req.to_status == "closed" and not issue["retro_completed_at"]:
            raise HTTPException(status_code=400, detail="关闭前必须完成闭环复盘")
        sets = ["status = ?", "updated_at = CURRENT_TIMESTAMP"]
        vals = [req.to_status]
        if req.root_cause.strip():
            sets.append("root_cause = ?")
            vals.append(root_cause)
        if req.resolution.strip():
            sets.append("resolution = ?")
            vals.append(resolution)
        if req.to_status == "resolved":
            sets.append("resolved_at = CURRENT_TIMESTAMP")
        elif req.to_status == "verified":
            sets.append("resolved_at = COALESCE(resolved_at, CURRENT_TIMESTAMP)")
            sets.append("verified_at = CURRENT_TIMESTAMP")
        elif req.to_status == "closed":
            sets.append("closed_at = CURRENT_TIMESTAMP")
        # 条件更新：只有当前状态仍是读取时的 cur 才写入，防止连点/并发重复记录历史。
        cur_row = conn.execute(
            f"UPDATE issues SET {', '.join(sets)} WHERE id = ? AND status = ?",
            vals + [issue_id, cur],
        )
        if cur_row.rowcount == 0:
            raise HTTPException(status_code=409, detail="问题单状态已变化，请刷新后重试")
        conn.execute(
            """INSERT INTO issue_status_histories (issue_id, from_status, to_status, operator, note)
               VALUES (?,?,?,?,?)""",
            (issue_id, cur, req.to_status, user["username"], req.note),
        )
        detail = _build_detail(conn, issue_id)
    return IssueDetail(**detail)


@router.post("/{issue_id}/comments", response_model=IssueCommentInfo)
def add_comment(issue_id: int, req: IssueCommentCreate, user: dict = Depends(get_current_user)):
    if not req.content.strip():
        raise HTTPException(status_code=400, detail="评论内容不能为空")
    with get_connection() as conn:
        _fetch_issue(conn, issue_id)
        cur = conn.execute(
            "INSERT INTO issue_comments (issue_id, author, content, is_internal) VALUES (?,?,?,?)",
            (issue_id, user["username"], req.content, 1 if req.is_internal else 0),
        )
        conn.execute("UPDATE issues SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (issue_id,))
        row = conn.execute("SELECT * FROM issue_comments WHERE id = ?", (cur.lastrowid,)).fetchone()
    return IssueCommentInfo(**dict(row))


@router.post("/{issue_id}/retrospective", response_model=IssueDetail)
def save_retrospective(issue_id: int, req: IssueRetrospective, user: dict = Depends(require_operator)):
    with get_connection() as conn:
        _fetch_issue(conn, issue_id)
        if req.root_cause_category and req.root_cause_category not in ROOT_CAUSE_CATEGORIES:
            raise HTTPException(status_code=400, detail="非法根因分类")
        complete = 1 if req.complete else 0
        if complete and not (req.root_cause or req.resolution):
            raise HTTPException(status_code=400, detail="完成复盘前至少填写根因和解决说明")
        conn.execute(
            """UPDATE issues SET
                 root_cause_category = ?, root_cause = ?, resolution = ?, prevention = ?,
                 retrospective = ?, action_items = ?,
                 retro_completed_at = CASE WHEN ? = 1 THEN CURRENT_TIMESTAMP ELSE retro_completed_at END,
                 updated_at = CURRENT_TIMESTAMP
               WHERE id = ?""",
            (
                req.root_cause_category,
                req.root_cause,
                req.resolution,
                req.prevention,
                req.retrospective,
                json.dumps(req.action_items or [], ensure_ascii=False),
                1 if req.complete else 0,
                issue_id,
            ),
        )
        detail = _build_detail(conn, issue_id)
    return IssueDetail(**detail)
