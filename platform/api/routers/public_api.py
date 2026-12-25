# -*- coding: utf-8 -*-
"""对外 API（/openapi/v1）：AK 鉴权的外部调用方入口。

两套鉴权并存：
  - settings.PUBLIC_API_KEYS（.env 固定串）：老调用方的只读输出路径查询；
  - openapi_keys 表（绑用户 + scope，X-API-Key 头）：任务提交（task:create）、
    候选查询与状态/列表（task:read）。启动/停止/删除不开放，仍由页面 operator 做。

「q1」的定义：任务配置文件里 queries[0].text，即该任务的首条 query 正文。
「沙箱输出路径」：hive.py 上传轨迹时用的 OBS 目录
    os.path.join(obs_config.traj_save_path, Path(config_file).stem)
（hive.py:1106），bucket 取自实例 config.yaml 的 run_config.obs.traj_save_bucket。
"""
from __future__ import annotations

import json
import os
import secrets
import time
import unicodedata
from pathlib import Path

from fastapi import APIRouter, Depends, Header, HTTPException, Query

from ..core.config import settings

router = APIRouter(prefix="/openapi/v1", tags=["public-api"])

# ============ 鉴权 ============


def require_api_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
    """固定 AK 校验。逐个常量时间比较，避免长度/前缀泄漏。"""
    configured = settings.public_api_keys
    if not configured:
        raise HTTPException(status_code=503, detail="对外 API 未启用（服务端未配置 PUBLIC_API_KEYS）")
    if not x_api_key:
        raise HTTPException(status_code=401, detail="缺少 X-API-Key 请求头")
    ok = False
    # 不能短路：每个 key 都比较一次，避免按耗时猜中前缀
    for key in configured:
        if secrets.compare_digest(key, x_api_key):
            ok = True
    if not ok:
        raise HTTPException(status_code=401, detail="API key 无效")


# ============ 索引 ============

# text(归一化) -> [(instance_id, config_abs_path), ...]
_index: dict[str, list[tuple[str, str, str]]] = {}
_index_at: float = 0.0
_index_signature: tuple = ()
_INDEX_TTL = 60.0

_TASK_JSON_MARKER = b'"queries"'
# configs/ 下 1.5 万个 json 共约 780MB，其中真正的任务配置只有几十个、且都在 3KB 以内。
# 只读文件头做预筛，把整读量从 780MB 压到几十 MB（实测 12.5s → <1s）。
_HEAD_BYTES = 64 * 1024
_MAX_TASK_CONFIG_BYTES = 1024 * 1024
# 列表接口回显 q1 的上限。真实数据里最长 104 字，但外部语料不可控：
# 一条几百字的 query × 上千个任务会白白吃掉带宽。
Q1_MAX_CHARS = 200


def _normalize(text: str) -> str:
    """NFKC + 统一换行 + 合并连续空白 + 去首尾。"""
    t = unicodedata.normalize("NFKC", text or "")
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    return " ".join(t.split())


def _instance_signature() -> tuple:
    """各实例 configs 目录的 (路径, mtime) 快照，用于判断索引是否要重建。"""
    root = Path(settings.INSTANCE_DIR)
    if not root.is_dir():
        return ()
    sig = []
    for d in root.iterdir():
        cfg = d / "configs"
        if cfg.is_dir():
            try:
                sig.append((d.name, cfg.stat().st_mtime))
            except OSError:
                continue
    return tuple(sorted(sig))


def _build_index() -> tuple[dict[str, list[tuple[str, str, str]]], int]:
    """扫描 instances/*/configs/**/*.json，建「首条 query → 任务配置」索引。

    真实数据里 configs/ 下绝大多数 json 是 eval 中间产物（transcript/result/raw
    request 等），只有任务配置含 queries 数组。先做字节预筛再解析，避免
    对 1.5 万个文件逐个 json.loads。
    """
    root = Path(settings.INSTANCE_DIR)
    index: dict[str, list[tuple[str, str, str]]] = {}
    skipped = 0
    if not root.is_dir():
        return index, skipped

    for path in root.glob("*/configs/**/*.json"):
        try:
            with open(path, "rb") as f:
                head = f.read(_HEAD_BYTES)
                if _TASK_JSON_MARKER not in head:
                    continue
                # 头部命中：任务配置本身只有几 KB；超过 1MB 的一定不是，跳过
                raw = head + f.read(_MAX_TASK_CONFIG_BYTES)
        except OSError:
            continue
        if len(raw) > _MAX_TASK_CONFIG_BYTES:
            continue
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            continue
        queries = data.get("queries") if isinstance(data, dict) else None
        if not isinstance(queries, list) or not queries:
            continue
        first = queries[0]
        if not isinstance(first, dict):
            continue
        text = first.get("text")
        if not isinstance(text, str) or not text.strip():
            skipped += 1
            continue
        instance_id = path.relative_to(root).parts[0]
        # 值里存原文：列表接口要回显用户熟悉的那份文本（归一化会改全角标点）
        index.setdefault(_normalize(text), []).append((instance_id, str(path), text))
    return index, skipped


def _reset_caches() -> None:
    """清空索引与路径前缀缓存（测试用；换 INSTANCE_DIR 后必须调）。"""
    global _index, _index_at, _index_signature
    _index = {}
    _index_at = 0.0
    _index_signature = ()
    _obs_prefix_cache.clear()


def _get_index() -> dict[str, list[tuple[str, str, str]]]:
    """带 TTL + 目录 mtime 签名的进程内缓存。"""
    global _index, _index_at, _index_signature
    now = time.time()
    sig = _instance_signature()
    fresh = (now - _index_at) < _INDEX_TTL and sig == _index_signature and _index_at > 0
    if fresh:
        return _index
    _index, _ = _build_index()
    _obs_prefix_cache.clear()  # 索引重建时 config.yaml 可能已变，路径前缀不能沿用
    _index_at = now
    _index_signature = sig
    return _index


# ============ 路径推导 ============


def _instance_dir_of(config_abs_path: str) -> Path:
    """configs 下任意深度 → 实例根目录 instances/<id>。

    注意不能用 resolve()：instances/<id>/configs 常常是指向
    platform/downloads/configs/... 的符号链接，resolve 后就不在 instances 下了。
    这里只做字面路径切分。
    """
    root = Path(settings.INSTANCE_DIR).absolute()
    rel = Path(config_abs_path).absolute().relative_to(root)
    return root / rel.parts[0]


def _obs_output_path(config_abs_path: str) -> str:
    """按 hive.py 的规则拼该任务的 OBS 轨迹目录。"""
    instance_dir = _instance_dir_of(config_abs_path)
    bucket, traj_path = _obs_prefix(instance_dir, config_abs_path)
    stem = Path(config_abs_path).stem
    # 与 hive.py:1106 的 os.path.join(traj_save_path, stem) 同构；
    # os.path.join 只做字符串拼接，不会动 bucket 里的 "obs://" 前缀。
    return os.path.join(str(bucket), str(traj_path).strip("/"), stem)


# 实例根目录 -> (bucket, traj_path)。列表接口一次要算几十个任务，
# 同一实例会被反复用到，而每个都要读一遍 config.yaml。
_obs_prefix_cache: dict[str, tuple[str, str]] = {}


def _obs_prefix(instance_dir: Path, config_abs_path: str) -> tuple[str, str]:
    cache_key = str(instance_dir)
    cached = _obs_prefix_cache.get(cache_key)
    if cached is not None:
        return cached
    config_yaml = instance_dir / "config.yaml"
    if not config_yaml.is_file():
        raise HTTPException(
            status_code=404,
            detail=f"实例配置文件不存在：{config_yaml.name}（实例 {instance_dir.name}）",
        )
    from omegaconf import OmegaConf

    cfg = OmegaConf.load(str(config_yaml))
    bucket = OmegaConf.select(cfg, "run_config.obs.traj_save_bucket") or ""
    traj_path = OmegaConf.select(cfg, "run_config.obs.traj_save_path") or ""
    if not bucket or not traj_path:
        raise HTTPException(
            status_code=502,
            detail=(
                f"实例 {instance_dir.name} 的 config.yaml 缺少 "
                "run_config.obs.traj_save_bucket / traj_save_path，无法确定输出路径"
            ),
        )
    value = (str(bucket), str(traj_path))
    _obs_prefix_cache[cache_key] = value
    return value


# ============ 定位 ============


def _resolve_hits(q1: str | None, task: str | None, instance_id: str | None):
    """把查询条件收敛成命中的 [(实例, 路径, 原文)]，条件不成立时抛 400。"""
    if not q1 and not task:
        raise HTTPException(status_code=400, detail="需要提供 q1 或 task 之一")

    if task:
        # 按 task 名查：走全索引扫一遍（只有几十到几千条，够用），
        # 不另建反向索引以免多一份要失效的缓存。
        wanted = task.strip()
        hits = [
            h for hits in _get_index().values() for h in hits
            if Path(h[1]).stem == wanted
        ]
        if instance_id:
            hits = [h for h in hits if h[0] == instance_id]
        if not hits:
            raise HTTPException(status_code=404, detail=f"task={wanted} 未匹配到任何任务")
        return hits

    key = _normalize(q1)
    if not key:
        raise HTTPException(status_code=400, detail="q1 不能为空")
    hits = _get_index().get(key) or []
    if instance_id:
        hits = [h for h in hits if h[0] == instance_id]
    if not hits:
        raise HTTPException(status_code=404, detail="q1 未匹配到任何任务")
    return hits


# ============ 端点 ============


@router.get("/task-output-path")
def task_output_path(
    q1: str | None = Query(default=None, description="任务首条 query 的完整正文（config json 里 queries[0].text）"),
    task: str | None = Query(default=None, description="config 文件名去后缀，如 001（与 q1 二选一）"),
    instance_id: str | None = Query(default=None, description="同一 q1 命中多条时用它收敛"),
    _: None = Depends(require_api_key),
):
    """按 q1（或 task + instance_id）返回该任务的沙箱输出路径（OBS 轨迹目录）。

    成功：{"task": "<config 文件名去后缀>", "output_path": "obs://.../<task>"}

    列表接口的 q1 默认截断到 200 字，被截断的文本在这里匹配不上；
    那种情况下用列表返回的 task + instance_id 来查。
    """
    hits = _resolve_hits(q1=q1, task=task, instance_id=instance_id)

    if len(hits) > 1:
        # 同一道题会在多个实例里重复出现（同一批数据跑了多次），不能替调用方挑一个
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"q1 匹配到 {len(hits)} 个任务，请加 instance_id 参数收敛",
                "candidates": [
                    {"task": Path(p).stem, "instance_id": iid} for iid, p, _t in hits
                ],
            },
        )

    instance_id, config_abs_path, _raw_text = hits[0]
    return {
        "task": Path(config_abs_path).stem,
        "output_path": _obs_output_path(config_abs_path),
    }


@router.get("/list_key_tasks")
@router.get("/list_key_tasks/", include_in_schema=False)
def list_key_tasks(
    instance_id: str | None = Query(default=None, description="只看某个实例下的任务"),
    q1_max_chars: int = Query(
        default=Q1_MAX_CHARS, ge=0, le=10000,
        description="q1 回显截断长度（0 = 不截断）。只影响展示，不影响查询",
    ),
    _: None = Depends(require_api_key),
):
    """列出所有任务的首条 query（q1）及其沙箱输出路径。

    同一 q1 会在多个实例重复出现（同一批语料跑了多次），所以按 (实例, 任务) 逐个返回，
    不合并。q1 默认截断到 200 字并带 q1_truncated 标记——被截断的文本不能拿去
    /task-output-path 匹配，用返回里的 task + instance_id 查即可。
    """
    index = _get_index()
    items = []
    for _norm_text, hits in index.items():
        for iid, config_abs_path, raw_text in hits:
            if instance_id and iid != instance_id:
                continue
            # 回显原文而不是归一化文本：归一化会把全角 ？／， 改成半角，用户对照不上
            shown = raw_text
            truncated = False
            if q1_max_chars and len(raw_text) > q1_max_chars:
                shown = raw_text[:q1_max_chars] + "…"
                truncated = True
            item = {
                "task": Path(config_abs_path).stem,
                "instance_id": iid,
                "q1": shown,
                "q1_truncated": truncated,
            }
            try:
                item["output_path"] = _obs_output_path(config_abs_path)
            except HTTPException as e:
                # 单个实例的 config.yaml 有问题不该让整个列表 500
                item["output_path"] = None
                item["error"] = e.detail
            items.append(item)

    items.sort(key=lambda d: (d["instance_id"], d["task"]))
    return {"total": len(items), "items": items}


# ============ 任务提交 / 状态（入库 AK，不是 PUBLIC_API_KEYS）============
#
# 上面两个接口用的是 settings.PUBLIC_API_KEYS —— .env 里的全局固定串，
# 只读、无主体。下面的写入口与归因查询走 openapi_keys 表
# （services/openapi_key_auth.py）——绑定用户、可单独吊销，两套并存：
# 老调用方的固定 AK 继续只开那两个只读接口，开不了下面这些。
#
# 这里原有「提交」和「查状态」，后放开候选查询与自己的任务列表（task:read）。
import logging  # noqa: E402  （放在分区内：本段是后加的对外写接口，与上面的只读索引无关）

from ..models.instance import InstanceCreate, InstanceInfo  # noqa: E402
from ..services import openapi_key_auth  # noqa: E402
from ..core.database import get_connection  # noqa: E402

logger = logging.getLogger(__name__)


@router.post("/tasks", response_model=InstanceInfo)
async def submit_task(
    req: InstanceCreate,
    key_row: dict = Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_CREATE)),
):
    """提交一个任务（创建实例），等价于前端的 POST /api/instances。

    created_by 取 key 绑定的 owner_username，**不信任请求体里的任何身份字段**；
    另外把 key 名记进日志，这样「谁的哪把 key 提交了什么」可追溯。

    只创建、不启动：实例落到 created 状态，由平台页面或队列拉起。
    """
    # 延迟导入：routers 之间在模块级互相 import 会形成环（instances 也要 import
    # 本模块所在包的东西），函数内导入是这份代码库里既有的规避手法。
    from .instances import create_instance_impl

    owner = key_row["owner_username"]
    info = await create_instance_impl(req, created_by=owner)
    logger.info(
        "[openapi] 任务提交: instance=%s owner=%s key=%s(%s)",
        info.id, owner, key_row["name"], key_row["key_prefix"],
    )
    return info


# ============ 候选项查询（入库 AK，scope: task:read）============
#
# 提交任务前要选测试集登记 / Harness 版本 / 沙箱 / 镜像 / code repo / 队列，
# 这些候选原先只在登录态 /api/* 里开放，导致外部脚本被迫再要一把 JWT。
# 现在在 /openapi/v1 下镜像出**只读列表**，鉴权走 openapi_keys（task:read），
# 实现直接复用 /api/* 对应路由函数：owner 的可见口径与其登录时一致——
# registrations 的 api_key、sandbox 的 controlplane_api_key 仍按 owner 的
# role 脱敏（_mask_api_key / _can_see_secrets），这里不做任何「AK 放宽」。

def _owner_user(owner: str) -> dict:
    """取 key 绑定用户的 users 行，传给复用的 /api/* 实现函数做口径判断。

    用户行没了（被删）时按 viewer 合成——脱敏逻辑宁可多打码不漏原文。
    """
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?", (owner,)
        ).fetchone()
    if row is not None:
        return dict(row)
    return {"username": owner, "role": "viewer"}


@router.get("/registrations")
def openapi_list_registrations(
    key_row: dict = Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_READ)),
):
    """测试集登记列表（等价 GET /api/registrations）。scope: task:read"""
    from .registrations import list_registrations

    return list_registrations(user=_owner_user(key_row["owner_username"]))


@router.get("/harness-configs")
def openapi_list_harness_configs(
    harness_type: str | None = Query(default=None),
    key_row: dict = Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_READ)),
):
    """Harness 配置方案列表（等价 GET /api/harness-configs）。scope: task:read"""
    from .harness_configs import list_harness_configs

    return list_harness_configs(harness_type=harness_type, user=_owner_user(key_row["owner_username"]))


@router.get("/harness-configs/{config_id}/versions")
def openapi_list_harness_versions(
    config_id: int,
    key_row: dict = Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_READ)),
):
    """某方案的全部版本（等价 GET /api/harness-configs/{id}/versions）。scope: task:read"""
    from .harness_configs import list_versions

    return list_versions(config_id, user=_owner_user(key_row["owner_username"]))


@router.get("/sandbox-configs")
def openapi_list_sandbox_configs(
    sandbox_type: str | None = Query(default=None),
    enabled_only: bool = Query(default=False),
    key_row: dict = Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_READ)),
):
    """沙箱配置列表（等价 GET /api/sandbox-configs）。scope: task:read"""
    from .sandbox_configs import list_sandbox_configs

    return list_sandbox_configs(
        sandbox_type=sandbox_type, enabled_only=enabled_only,
        user=_owner_user(key_row["owner_username"]),
    )


@router.get("/images")
def openapi_list_images(
    harness_type: str | None = Query(default=None),
    os: str | None = Query(default=None),
    key_row: dict = Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_READ)),
):
    """镜像列表（等价 GET /api/images）。scope: task:read"""
    from .images import list_images

    return list_images(harness_type=harness_type, os=os, user=_owner_user(key_row["owner_username"]))


@router.get("/code-repos")
def openapi_list_code_repos(
    tag: str | None = Query(default=None),
    version: str | None = Query(default=None),
    id: str | None = Query(default=None),
    key_row: dict = Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_READ)),
):
    """代码仓列表（等价 GET /api/code-repos）。scope: task:read"""
    from .code_repos import list_code_repos

    return list_code_repos(
        tag=tag,
        version=version,
        id=id,
        user=_owner_user(key_row["owner_username"]),
    )


@router.get("/queues")
async def openapi_list_queues(
    specialty: str | None = Query(default=None),
    domain: str | None = Query(default=None),
    enabled_only: bool = Query(default=False),
    key_row: dict = Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_READ)),
):
    """队列列表（等价 GET /api/queues）。scope: task:read"""
    from .queues import list_queues

    return await list_queues(
        specialty=specialty,
        domain=domain,
        enabled_only=enabled_only,
        current_user=_owner_user(key_row["owner_username"]),
    )


# ============ 自己的任务列表（scope: task:read）============

_TASK_LIST_FIELDS = (
    "id, name, status, created_by, created_at, started_at, stopped_at, "
    "total_tasks, completed_tasks, failed_tasks, error_summary, queue_id"
)


@router.get("/tasks")
def openapi_list_tasks(
    key_row: dict = Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_READ)),
):
    """列出 key 绑定用户创建的全部任务（倒序），供外部脚本自查已提交的任务。

    列有意与 GET /tasks/{instance_id} 的进度口径一致：不带 config_snapshot /
    create_params（含模型 key 原文，脱敏也不如不发）。
    """
    owner = key_row["owner_username"]
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT {_TASK_LIST_FIELDS} FROM task_instances "
            "WHERE created_by = ? ORDER BY created_at DESC, id DESC",
            (owner,),
        ).fetchall()
    return {"owner": owner, "total": len(rows), "items": [dict(r) for r in rows]}


@router.get("/tasks/{instance_id}")
def get_task_status(
    instance_id: str,
    key_row: dict = Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_READ)),
):
    """查询任务进度，供外部脚本轮询到完成。

    只回进度与状态，不回 config_snapshot / create_params ——
    那两列里有模型 key 的原文，脱敏也不如不发。
    """
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, name, status, created_by, created_at, started_at, stopped_at, "
            "total_tasks, completed_tasks, failed_tasks, error_summary, queue_id "
            "FROM task_instances WHERE id = ?",
            (instance_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {instance_id}")
    return dict(row)
