# -*- coding: utf-8 -*-
"""对外 API Key 的管理端点（右上角用户菜单的「API Key」弹窗用，JWT 登录态）。

与 /openapi/v1 的关系：那边是**用** key 的地方（X-API-Key），这里是**发** key 的地方
（登录态）。两者不能合并——发 key 的接口自己若用 AK 鉴权，就成了
「拿一把 key 能生出无数把 key」，吊销也就失去意义。

每人同时只有一把有效 key，自助签发（不需要管理员代发）：
  GET    /api/openapi-keys/me   查看自己那把的元信息（没有则 exists=false）
  POST   /api/openapi-keys/me   生成；已有有效的则吊旧发新（明文只回这一次）
  DELETE /api/openapi-keys/me   吊销自己那把
管理员另有 GET /api/openapi-keys 看全量（只读，含已吊销的，用于排查归属）。

「一人一把」由库里的局部唯一索引 idx_openapi_keys_owner_active 兜底，
不只靠这里的先查后插——并发点两次「重新生成」时接口层挡不住。

明文只在签发响应里出现一次，库里只有 sha256 摘要，之后任何接口都回不出原文。
吊销用 is_active=0 而不是 DELETE：留下审计痕迹，事后还能查「那把 key 当时归谁」。
"""
from __future__ import annotations

import sqlite3
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..core.database import get_connection
from ..core.security import get_current_user, require_admin
from ..services import openapi_key_auth

router = APIRouter(prefix="/api/openapi-keys", tags=["openapi-keys"])

# 自助签发的固定 scope：提交任务 + 查自己任务的状态。
# 不让用户自选——scope 是给以后细分用的，现在对外只有这两个接口，
# 给个选项只会让人选错然后来问为什么 403。
SELF_SCOPES = f"{openapi_key_auth.SCOPE_TASK_CREATE},{openapi_key_auth.SCOPE_TASK_READ}"


class ApiKeyInfo(BaseModel):
    id: int
    name: str
    key_prefix: str
    owner_username: str
    scopes: str
    is_active: bool
    expires_at: Optional[str] = None
    created_at: str = ""
    created_by: str = ""
    last_used_at: Optional[str] = None


def _active_key_of(conn, username: str):
    return conn.execute(
        "SELECT id, name, key_prefix, owner_username, scopes, is_active, expires_at, "
        "created_at, created_by, last_used_at "
        "FROM openapi_keys WHERE owner_username = ? AND is_active = 1",
        (username,),
    ).fetchone()


@router.get("/me")
def get_my_key(user: dict = Depends(get_current_user)):
    """查看自己那把 key 的元信息。明文拿不回来——库里只有哈希。"""
    with get_connection() as conn:
        row = _active_key_of(conn, user["username"])
    if row is None:
        return {"exists": False}
    d = dict(row)
    d["is_active"] = bool(d["is_active"])
    return {"exists": True, "key": ApiKeyInfo(**d)}


@router.post("/me")
def create_my_key(user: dict = Depends(get_current_user)):
    """生成自己的 key。已有有效的则吊旧发新（「重新生成」语义）。

    明文只在本次响应里返回，之后无法再取。重新生成后旧 key 立即失效，
    用旧 key 的脚本会开始收 401 —— 前端弹窗要把这句提示出来。
    """
    username = user["username"]
    with get_connection() as conn:
        old = _active_key_of(conn, username)
        if old is not None:
            # 先吊销再插入：与唯一索引配合，中间不存在两把同时有效的窗口。
            conn.execute(
                "UPDATE openapi_keys SET is_active = 0 WHERE id = ?", (old["id"],)
            )
        plain, key_hash, prefix = openapi_key_auth.generate_key()
        try:
            cur = conn.execute(
                "INSERT INTO openapi_keys (name, key_hash, key_prefix, owner_username, "
                "scopes, expires_at, created_by) VALUES (?, ?, ?, ?, ?, NULL, ?)",
                (username, key_hash, prefix, username, SELF_SCOPES, username),
            )
        except sqlite3.IntegrityError:
            # 并发点两次「重新生成」时，后一个事务会撞上局部唯一索引。
            # 这正是索引该挡住的事：告诉用户重试，而不是悄悄留下两把。
            raise HTTPException(status_code=409, detail="正在生成中，请重试")
        key_id = cur.lastrowid

    return {
        "id": key_id,
        "owner_username": username,
        "scopes": SELF_SCOPES,
        "key_prefix": prefix,
        "api_key": plain,
        "replaced": old is not None,
        "warning": "该明文只显示这一次，请立即保存"
                   + ("；旧 key 已失效" if old is not None else ""),
    }


@router.delete("/me")
def revoke_my_key(user: dict = Depends(get_current_user)):
    """吊销自己那把 key。立即生效：verify_key 每次都查库，无缓存。"""
    with get_connection() as conn:
        row = _active_key_of(conn, user["username"])
        if row is None:
            raise HTTPException(status_code=404, detail="你当前没有有效的 API Key")
        conn.execute("UPDATE openapi_keys SET is_active = 0 WHERE id = ?", (row["id"],))
    return {"message": "已吊销"}


@router.get("", response_model=List[ApiKeyInfo])
def list_openapi_keys(user: dict = Depends(require_admin)):
    """管理员视角：列出所有人的 key（含已吊销的），只读。

    用于排查「这个实例是谁的 key 建的」。只回前缀，不回明文也不回哈希。
    管理员不能在这里替别人发 key —— 发 key 是本人在右上角弹窗里自助做的。
    """
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, name, key_prefix, owner_username, scopes, is_active, "
            "expires_at, created_at, created_by, last_used_at "
            "FROM openapi_keys ORDER BY created_at DESC"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        # key_prefix 就是明文前 8 位（其中 5 位随机量），用于定位是哪把 key，
        # 不需要再打码——真正的秘密是后面那 27 位，库里根本没有。
        d["is_active"] = bool(d["is_active"])
        out.append(ApiKeyInfo(**d))
    return out
