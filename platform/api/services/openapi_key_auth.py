# -*- coding: utf-8 -*-
"""对外 API Key（openapi_keys 表）的签发与校验。

表名是 openapi_keys 而不是 api_keys：实例配置里的 agents[].api_keys、
model_api_keys、suffix_api_keys、settings.PUBLIC_API_KEYS 已经占着这个名字，
同名会让「哪把 key」在阅读时完全分辨不出来。

与 `routers/public_api.py::require_api_key` 的关系：
  - 那个校验的是 settings.PUBLIC_API_KEYS —— .env 里的全局固定串，不入库、
    无主体、无法单独吊销，只服务 /openapi/v1 下两个**只读**查询接口。保持原样。
  - 本模块校验的是入库的 key：绑定用户、带 scope、可吊销可过期，用于
    /openapi/v1 的**写**接口（创建任务）与按 key 归因的查询。

拒绝口径与 public_api.require_api_key 对齐，只多一档 scope：
    缺 X-API-Key 头  → 401
    key 无效/已吊销/已过期 → 401（统一文案，不区分，避免探测 key 是否存在）
    scope 不足       → 403

没有「未配置 key 就放行」的退化路径：查不到行就是 401。
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import sqlite3
from datetime import datetime, timezone

from fastapi import Header, HTTPException

from ..core.database import get_connection

logger = logging.getLogger(__name__)

# 明文前缀：让 key 在日志/配置里一眼可辨，也便于以后做 secret scanning 规则。
KEY_PREFIX = "hk_"
# key_prefix 列存明文的前 N 位（含 "hk_"），列表页用它定位是哪把 key。
# 8 位里只有 5 位是随机量（32^5 ≈ 3.3e7），不足以反推完整 key。
PREFIX_LEN = 8

# 可用的权限范围。写接口与读接口分开，这样一把只许提交的 key 泄漏后
# 也拉不走任务配置里的信息。
SCOPE_TASK_CREATE = "task:create"
SCOPE_TASK_READ = "task:read"
VALID_SCOPES = (SCOPE_TASK_CREATE, SCOPE_TASK_READ)

_INVALID = HTTPException(status_code=401, detail="API key 无效")


def hash_key(plain: str) -> str:
    """sha256 十六进制摘要。见本表 DDL 注释里不用 bcrypt 的理由。"""
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def generate_key() -> tuple[str, str, str]:
    """生成一把新 key，返回 (明文, 哈希, 前缀)。

    明文只在签发响应里出现一次，不入库、不写日志。
    """
    plain = KEY_PREFIX + secrets.token_urlsafe(32)
    return plain, hash_key(plain), plain[:PREFIX_LEN]


def normalize_scopes(scopes) -> str:
    """把 scope 列表/字符串规整成入库形态（逗号分隔、去重、按固定顺序）。

    未知 scope 直接拒绝而不是静默丢弃：签发时写错一个字母，
    静默丢弃会得到一把「看起来有权限、用起来 403」的 key。
    """
    if isinstance(scopes, str):
        items = [s.strip() for s in scopes.split(",")]
    else:
        items = [str(s).strip() for s in (scopes or [])]
    items = [s for s in items if s]
    unknown = sorted(set(items) - set(VALID_SCOPES))
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"未知的 scope: {', '.join(unknown)}；可用: {', '.join(VALID_SCOPES)}",
        )
    if not items:
        raise HTTPException(status_code=400, detail="scopes 不能为空")
    # 按 VALID_SCOPES 的顺序排，入库形态稳定，便于比对与展示
    return ",".join(s for s in VALID_SCOPES if s in set(items))


def _is_expired(expires_at) -> bool:
    """expires_at 是否已过。NULL/空 = 不过期。

    库里存的是 SQLite 的 'YYYY-MM-DD HH:MM:SS'（naive，UTC 口径，与
    CURRENT_TIMESTAMP 一致），所以这里也拿 UTC 的 naive 时间比。
    解析失败按**已过期**处理：一个读不懂的过期时间，当作有效更危险。
    """
    if not expires_at:
        return False
    raw = str(expires_at).strip().replace("T", " ").replace("Z", "")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            exp = datetime.strptime(raw.split(".")[0], fmt)
            break
        except ValueError:
            continue
    else:
        logger.warning("openapi_keys.expires_at 无法解析，按已过期处理: %r", expires_at)
        return True
    return exp <= datetime.now(timezone.utc).replace(tzinfo=None)


def _touch_last_used(key_id: int) -> None:
    """更新 last_used_at。失败不影响请求——这是审计信息，不是鉴权依据。"""
    try:
        with get_connection() as conn:
            conn.execute(
                "UPDATE openapi_keys SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?",
                (key_id,),
            )
    except sqlite3.Error as e:
        logger.warning("更新 openapi_keys.last_used_at 失败（已忽略）: %s", str(e)[:150])


def verify_key(plain: str) -> dict | None:
    """校验明文 key，通过则返回该行 dict，否则 None。

    按 key_hash 等值查询，不做逐行比较：哈希命中与否只取决于索引查找，
    不随 key 内容的「相似程度」变化，因此不存在 public_api.require_api_key
    那里需要手工规避的计时侧信道（那边比的是明文，必须不短路地逐个比完）。
    """
    if not plain:
        return None
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM openapi_keys WHERE key_hash = ?", (hash_key(plain),)
        ).fetchone()
    if row is None:
        return None
    row = dict(row)
    if not row.get("is_active"):
        return None
    if _is_expired(row.get("expires_at")):
        return None
    _touch_last_used(row["id"])
    return row


def require_scope(scope: str):
    """FastAPI 依赖工厂：要求请求带一把含指定 scope 的有效 key，返回该 key 行。

    端点拿到行后用 row["owner_username"] 填 created_by，用 row["name"] 记日志，
    这样「谁的哪把 key 提交了什么」可追溯 —— 这正是密码式调用做不到的。
    """

    def checker(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> dict:
        if not x_api_key:
            raise HTTPException(status_code=401, detail="缺少 X-API-Key 请求头")
        row = verify_key(x_api_key)
        if row is None:
            # 无效 / 已吊销 / 已过期统一文案：区分开等于告诉调用方
            # 「这把 key 存在过」，对爆破方有信息增益。
            raise _INVALID
        if scope not in {s.strip() for s in (row.get("scopes") or "").split(",")}:
            raise HTTPException(
                status_code=403,
                detail=f"该 API key 没有 {scope} 权限",
            )
        return row

    return checker
