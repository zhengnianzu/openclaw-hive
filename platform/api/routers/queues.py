"""
队列管理路由

提供队列的 CRUD 操作和任务管理接口
"""
import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query

from ..core.security import get_current_user, require_operator
from ..core.database import async_query, async_query_one, async_db_execute, async_execute
from ..models.instance import (
    QueueInfo, QueueCreate, QueueUpdate, QueueRecommendResponse, QueueTaskItem,
)
from ..services.queue_scheduler import (
    compute_available_concurrency,
    effective_concurrent,
    global_max_concurrent,
    normalize_specialties,
    normalize_specialty,
    parse_max_concurrency,
    parse_queue_specialties,
    queue_matches_specialty,
    schedule_queue,
    select_recommended_queues,
)

router = APIRouter(prefix="/api/queues", tags=["queues"])

TAIL_SKIP_MIN_PERCENT = 1
TAIL_SKIP_MAX_PERCENT = 20


def _clamp_tail_percent(value: int | None) -> int:
    """长尾阈值限制在 1-20%。

    分母是任务的沙箱并发量（默认 100），所以 5% ≈ 剩余 5 个任务。上限收到 20%
    是有意的：再大就相当于「还剩五分之一轮并发就补位」，退化成常规并发。
    """
    try:
        v = int(value if value is not None else 10)
    except (TypeError, ValueError):
        v = 10
    return max(TAIL_SKIP_MIN_PERCENT, min(TAIL_SKIP_MAX_PERCENT, v))


def _duration_seconds(started_at, stopped_at) -> float | None:
    """运行时长（秒）。未开始或还没结束（运行中/排队中）返回 None。

    DB 里的时间列是 ISO 字符串（有的历史行带空格分隔），统一按 fromisoformat 解析；
    解析失败按「没有时长」处理，不抛——列表接口不该因为一行脏数据整体 500。
    """
    if not started_at or not stopped_at:
        return None
    try:
        a = datetime.fromisoformat(str(started_at).replace(' ', 'T'))
        b = datetime.fromisoformat(str(stopped_at).replace(' ', 'T'))
    except (ValueError, TypeError):
        return None
    sec = (b - a).total_seconds()
    return sec if sec >= 0 else None


def _queue_info(queue: dict, counts: dict, totals: dict,
                conc_stats: Optional[dict] = None) -> QueueInfo:
    """把队列表行 + 计数 + 实时并发占用聚合成 QueueInfo。"""
    c = counts.get(queue['id'], {})
    cs = (conc_stats or {}).get(queue['id'], {})
    name = queue.get('name') or queue['id']
    primary_specialty, specialties = parse_queue_specialties(queue)
    max_concurrency = parse_max_concurrency(queue.get('max_concurrency'))
    active_conc = int(cs.get('active_concurrency') or 0)
    queued_conc = int(cs.get('queued_concurrency') or 0)
    enabled = bool(queue.get('enabled') if queue.get('enabled') is not None else 1)
    paused = bool(queue.get('paused') or 0)
    return QueueInfo(
        id=queue['id'],
        name=name,
        max_concurrent=queue.get('max_concurrent') or 1,
        effective_concurrent=effective_concurrent(queue.get('max_concurrent')),
        description=queue.get('description') or '',
        tail_skip_enabled=bool(queue.get('tail_skip_enabled')),
        tail_skip_percent=queue.get('tail_skip_percent') or 10,
        specialty=primary_specialty,
        specialties=specialties,
        max_concurrency=max_concurrency,
        active_concurrency=active_conc,
        queued_concurrency=queued_conc,
        available_concurrency=compute_available_concurrency(queue, active_conc),
        enabled=enabled,
        paused=paused,
        priority=int(queue.get('priority') or 0),
        is_default_for_specialty=bool(queue.get('is_default_for_specialty')),
        created_by=queue.get('created_by'),
        created_at=queue['created_at'],
        # active 与调度器的「占用槽位」定义保持一致：preparing 同样占着队列，
        # 只数 running 会让正在下载的队列显示「空闲」并被筛选器误选。
        active_tasks=c.get('running', 0) + c.get('preparing', 0),
        queued_tasks=c.get('queued', 0),
        startable_tasks=c.get('created', 0) + c.get('stopped', 0),
        failed_tasks_in_queue=c.get('failed', 0),
        task_count=totals.get(queue['id'], 0),
    )


async def _counts_and_concurrency_by_queue() -> tuple[dict, dict]:
    """一次聚合出所有队列的各状态任务数与实时已占/排队逻辑并发量。

    注意 failed 单独统计、不计入 startable：「启动队列」是批量操作，
    若把 failed 也放进去，一条配置错误（如 OBS 路径不存在）的任务会被反复
    拉起、反复失败，把整条队列卡死。failed 只允许用户手动点「启动」重试。
    """
    stats = await async_query(
        """SELECT queue_id,
                  status,
                  COUNT(*) AS count,
                  COALESCE(SUM(
                      CASE WHEN concurrent_num IS NULL OR concurrent_num < 1 THEN 1 ELSE concurrent_num END
                  ), 0) AS conc
           FROM task_instances
           WHERE queue_id IS NOT NULL
             AND status IN ('preparing', 'running', 'queued', 'created', 'stopped', 'failed')
           GROUP BY queue_id, status""",
        ()
    )
    counts: dict = {}
    conc: dict = {}
    for s in stats:
        qid = s['queue_id']
        st = s['status']
        counts.setdefault(qid, {})[st] = s['count']
        qconc = conc.setdefault(qid, {"active_concurrency": 0, "queued_concurrency": 0})
        if st in ('preparing', 'running'):
            qconc["active_concurrency"] += int(s['conc'] or 0)
        elif st == 'queued':
            qconc["queued_concurrency"] += int(s['conc'] or 0)

    # Also include active & queued native-chain stage runs so queue quota occupancy matches
    # chain_scheduler._queue_capacity_available() instead of misleadingly showing 0/128.
    try:
        chain_stats = await async_query(
            """SELECT r.queue_id, r.status, COUNT(*) AS cnt
               FROM chain_case_stage_runs r
               LEFT JOIN chain_batches b ON b.id = r.batch_id
               WHERE r.queue_id IS NOT NULL
                 AND r.queue_id != ''
                 AND (
                     r.status = 'running'
                     OR (r.status = 'queued' AND COALESCE(b.status, '') = 'running')
                 )
               GROUP BY r.queue_id, r.status""",
            (),
        )
        for cs in chain_stats:
            qid = cs['queue_id']
            st = cs['status']
            qconc = conc.setdefault(qid, {"active_concurrency": 0, "queued_concurrency": 0})
            if st == 'running':
                qconc["active_concurrency"] += int(cs['cnt'] or 0)
            elif st == 'queued':
                qconc["queued_concurrency"] += int(cs['cnt'] or 0)
    except sqlite3.OperationalError:
        pass
    return counts, conc


async def _counts_by_queue() -> dict:
    """兼容旧调用方：返回各队列各状态任务计数。"""
    counts, _ = await _counts_and_concurrency_by_queue()
    return counts


async def _totals_by_queue() -> dict:
    """一次聚合出各队列的任务总数（含所有状态），用于判断队列能否删除。"""
    rows = await async_query(
        """SELECT queue_id, COUNT(*) AS count
           FROM task_instances
           WHERE queue_id IS NOT NULL
           GROUP BY queue_id""",
        ()
    )
    return {r['queue_id']: r['count'] for r in rows}


def _validate_max_concurrency(value: Optional[int]) -> Optional[int]:
    """校验软隔离逻辑并发配额：None/0 -> None（不限制），负数抛 400，正整数保留。"""
    if value is None:
        return None
    if value < 0:
        raise HTTPException(status_code=400, detail="max_concurrency 不能为负数")
    return value if value > 0 else None


@router.get("", response_model=List[QueueInfo])
async def list_queues(
    specialty: Optional[str] = Query(default=None, description="按专项筛选（金融/前端/搜索/通用等）"),
    domain: Optional[str] = Query(default=None, description="specialty 兼容别名"),
    enabled_only: bool = Query(default=False, description="仅返回已启用的队列"),
    current_user: dict = Depends(get_current_user),
):
    """列出队列，支持按专项与启停状态筛选，返回实时已占并发与剩余可用配额。"""
    queues = await async_query(
        "SELECT * FROM task_queues "
        "ORDER BY COALESCE(is_default_for_specialty, 0) DESC, "
        "COALESCE(priority, 0) DESC, created_at DESC",
        (),
    )
    wanted = normalize_specialty(specialty) or normalize_specialty(domain)
    if wanted:
        queues = [q for q in queues if queue_matches_specialty(q, wanted)]
    if enabled_only:
        queues = [
            q for q in queues
            if int(q.get("enabled") if q.get("enabled") is not None else 1) == 1
        ]
    counts, conc_stats = await _counts_and_concurrency_by_queue()
    totals = await _totals_by_queue()
    return [_queue_info(q, counts, totals, conc_stats) for q in queues]


@router.get("/recommend", response_model=QueueRecommendResponse)
async def recommend_queue(
    specialty: Optional[str] = Query(default=None, description="目标专项（如 finance/frontend/search/general）"),
    domain: Optional[str] = Query(default=None, description="specialty 兼容别名"),
    required_concurrency: int = Query(default=1, ge=1, description="待提交任务所需并发量"),
    include_general_fallback: bool = Query(default=True, description="无专属队列时是否回退通用队列"),
    current_user: dict = Depends(get_current_user),
):
    """按专项与实时剩余配额推荐最优队列（仅选已启用且未暂停队列）。"""
    wanted = normalize_specialty(specialty) or normalize_specialty(domain)
    queues = await async_query("SELECT * FROM task_queues ORDER BY created_at DESC", ())
    counts, conc_stats = await _counts_and_concurrency_by_queue()
    totals = await _totals_by_queue()
    ordered, fallback_used, reason = select_recommended_queues(
        queues,
        conc_stats,
        specialty=wanted,
        required_concurrency=required_concurrency,
        include_general_fallback=include_general_fallback,
    )
    items = [_queue_info(q, counts, totals, conc_stats) for q in ordered]
    return QueueRecommendResponse(
        specialty=wanted,
        required_concurrency=required_concurrency,
        fallback_used=fallback_used,
        reason=reason,
        recommended=items[0] if items else None,
        candidates=items,
    )


@router.get("/check-id/{queue_id}")
async def check_queue_id(queue_id: str, current_user: dict = Depends(get_current_user)):
    """队列名去重校验（设计图「新建队列」里的实时校验）。"""
    existing = await async_query_one(
        "SELECT id FROM task_queues WHERE id = ?", (queue_id,)
    )
    return {"id": queue_id, "available": existing is None}


@router.get("/{queue_id}", response_model=QueueInfo)
async def get_queue(queue_id: str, current_user: dict = Depends(get_current_user)):
    """查询单个队列详情及实时并发配额占用。"""
    row = await async_query_one("SELECT * FROM task_queues WHERE id = ?", (queue_id,))
    if not row:
        raise HTTPException(status_code=404, detail=f"队列 '{queue_id}' 不存在")
    counts, conc_stats = await _counts_and_concurrency_by_queue()
    totals = await _totals_by_queue()
    return _queue_info(row, counts, totals, conc_stats)


@router.post("", response_model=QueueInfo)
async def create_queue(
    queue: QueueCreate,
    current_user: dict = Depends(get_current_user)
):
    """
    创建新队列（支持专项归属、软隔离并发配额 max_concurrency、启停状态、优先级与专项默认标记）。

    所有用户均可创建队列，队列ID必须唯一（重复时返回 400）。
    """
    existing = await async_query_one(
        "SELECT id FROM task_queues WHERE id = ?",
        (queue.id,)
    )

    if existing:
        raise HTTPException(status_code=400, detail=f"队列名称已存在，请更换")

    max_concurrency = _validate_max_concurrency(queue.max_concurrency)
    if queue.max_concurrent is not None:
        max_concurrent = max(1, int(queue.max_concurrent))
    elif max_concurrency is not None:
        max_concurrent = max(1, global_max_concurrent())
    else:
        max_concurrent = 1

    primary_specialty, specialties = normalize_specialties(
        specialty=queue.specialty,
        specialties=queue.specialties,
        domain=queue.domain,
    )
    is_default = 1 if (queue.is_default_for_specialty and primary_specialty) else 0
    enabled = 1 if queue.enabled else 0
    priority = int(queue.priority or 0)
    tail_percent = _clamp_tail_percent(queue.tail_skip_percent)

    if is_default and primary_specialty:
        await async_db_execute(
            "UPDATE task_queues SET is_default_for_specialty = 0 WHERE specialty = ?",
            (primary_specialty,),
        )

    now = datetime.now().isoformat()
    await async_db_execute(
        """
        INSERT INTO task_queues
            (id, name, max_concurrent, description, tail_skip_enabled, tail_skip_percent,
             specialty, specialties_json, max_concurrency, enabled, priority,
             is_default_for_specialty, paused, created_by, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
        """,
        (queue.id, queue.name or queue.id, max_concurrent,
         queue.description, 1 if queue.tail_skip_enabled else 0,
         tail_percent, primary_specialty, json.dumps(specialties, ensure_ascii=False),
         max_concurrency, enabled, priority, is_default,
         current_user.get('username'), now, now)
    )

    row = {
        "id": queue.id,
        "name": queue.name or queue.id,
        "max_concurrent": max_concurrent,
        "description": queue.description,
        "tail_skip_enabled": 1 if queue.tail_skip_enabled else 0,
        "tail_skip_percent": tail_percent,
        "specialty": primary_specialty,
        "specialties_json": json.dumps(specialties, ensure_ascii=False),
        "max_concurrency": max_concurrency,
        "enabled": enabled,
        "paused": 0,
        "priority": priority,
        "is_default_for_specialty": is_default,
        "created_by": current_user.get('username'),
        "created_at": now,
    }
    return _queue_info(row, {}, {}, {})


@router.patch("/{queue_id}", response_model=QueueInfo)
async def update_queue(
    queue_id: str,
    patch: QueueUpdate,
    current_user: dict = Depends(require_operator),
):
    """更新队列设置（长尾跳过、专项归属、软隔离配额、启停状态、优先级、专项默认标记等）。

    只允许更新已存在的队列；字段为 None 表示不改。改完立即生效——
    若本次变更可能解除排队阻塞（提高配额、启用队列、取消暂停等），自动触发一次调度。
    """
    row = await async_query_one("SELECT * FROM task_queues WHERE id = ?", (queue_id,))
    if not row:
        raise HTTPException(status_code=404, detail=f"队列 '{queue_id}' 不存在")

    fields = {}
    should_reschedule = False
    if patch.name is not None:
        fields["name"] = patch.name or queue_id
    if patch.max_concurrent is not None:
        new_slots = max(1, int(patch.max_concurrent))
        fields["max_concurrent"] = new_slots
        if new_slots > int(row.get("max_concurrent") or 1):
            should_reschedule = True
    if patch.description is not None:
        fields["description"] = patch.description
    if patch.tail_skip_enabled is not None:
        fields["tail_skip_enabled"] = 1 if patch.tail_skip_enabled else 0
        if patch.tail_skip_enabled:
            should_reschedule = True
    if patch.tail_skip_percent is not None:
        fields["tail_skip_percent"] = _clamp_tail_percent(patch.tail_skip_percent)

    if patch.max_concurrency is not None:
        new_cap = _validate_max_concurrency(patch.max_concurrency)
        old_cap = parse_max_concurrency(row.get("max_concurrency"))
        fields["max_concurrency"] = new_cap
        if new_cap is None or old_cap is None or new_cap > old_cap:
            should_reschedule = True

    if patch.enabled is not None:
        new_enabled = 1 if patch.enabled else 0
        fields["enabled"] = new_enabled
        if new_enabled == 1 and int(row.get("enabled") if row.get("enabled") is not None else 1) == 0:
            should_reschedule = True

    if patch.paused is not None:
        new_paused = 1 if patch.paused else 0
        fields["paused"] = new_paused
        if new_paused == 0 and int(row.get("paused") or 0) == 1:
            should_reschedule = True

    if patch.priority is not None:
        fields["priority"] = int(patch.priority)

    cur_primary, cur_specs = parse_queue_specialties(row)
    if patch.specialty is not None or patch.domain is not None or patch.specialties is not None:
        eff_specialty = (
            patch.specialty if patch.specialty is not None
            else (patch.domain if patch.domain is not None else cur_primary)
        )
        eff_specialties = patch.specialties if patch.specialties is not None else (
            [] if (patch.specialty is not None and not patch.specialty.strip() and not patch.domain)
            else cur_specs
        )
        # 若调用方显式更新了主专项且未传 specialties，保证新主专项排在列表首位
        if patch.specialties is None and (patch.specialty is not None or patch.domain is not None):
            new_primary = normalize_specialty(eff_specialty)
            eff_specialties = [s for s in eff_specialties if s != cur_primary] if cur_primary else eff_specialties
            if new_primary:
                eff_specialties = [new_primary] + [s for s in eff_specialties if s != new_primary]
            primary_specialty, specialties = normalize_specialties(
                specialty=new_primary, specialties=eff_specialties
            )
        else:
            primary_specialty, specialties = normalize_specialties(
                specialty=eff_specialty,
                specialties=eff_specialties,
                domain=patch.domain,
            )
        fields["specialty"] = primary_specialty
        fields["specialties_json"] = json.dumps(specialties, ensure_ascii=False)
    else:
        primary_specialty = cur_primary

    if patch.is_default_for_specialty is not None:
        is_def = 1 if (patch.is_default_for_specialty and primary_specialty) else 0
        fields["is_default_for_specialty"] = is_def
        if is_def and primary_specialty:
            await async_db_execute(
                "UPDATE task_queues SET is_default_for_specialty = 0 "
                "WHERE specialty = ? AND id != ?",
                (primary_specialty, queue_id),
            )

    if fields:
        fields["updated_at"] = datetime.now().isoformat()
        cols = ", ".join(f"{k} = ?" for k in fields)
        await async_db_execute(
            f"UPDATE task_queues SET {cols} WHERE id = ?",
            (*fields.values(), queue_id),
        )

    merged = dict(row)
    merged.update(fields)
    if (
        should_reschedule
        and int(merged.get("enabled") if merged.get("enabled") is not None else 1) == 1
        and int(merged.get("paused") or 0) == 0
    ):
        asyncio.create_task(schedule_queue(queue_id))
        try:
            from ..services.chain_scheduler import wake_batches_for_queue
            wake_batches_for_queue(queue_id)
        except Exception:
            pass

    counts, conc_stats = await _counts_and_concurrency_by_queue()
    totals = await _totals_by_queue()
    return _queue_info(merged, counts, totals, conc_stats)

@router.get("/{queue_id}/tasks", response_model=List[QueueTaskItem])
async def list_queue_tasks(
    queue_id: str,
    current_user: dict = Depends(get_current_user)
):
    """
    队列详情：按实际运行顺序（queue_position）返回任务，
    并给出「队列位置」「预计开始时间」。
    """
    queue = await async_query_one(
        "SELECT * FROM task_queues WHERE id = ?", (queue_id,)
    )
    if not queue:
        raise HTTPException(status_code=404, detail=f"队列 '{queue_id}' 不存在")

    rows = await async_query(
        """SELECT * FROM task_instances
           WHERE queue_id = ?
           ORDER BY queue_priority DESC, queue_position ASC""",
        (queue_id,)
    )

    # 预计开始时间：在当前占用者之后，按剩余任务的估算耗时逐个顺推。
    # 用队列内已完成任务的平均耗时作为单任务估算；没有历史数据则不给预计时间
    # （avg_sec 为 None 时 est 一律为 None，避免显示成「立即开始」）。
    # 平均耗时只取正常跑完的实例：被 stop 中断的行 started_at/stopped_at 也有值，
    # 但时长没有参考意义。
    avg = await async_query_one(
        """SELECT AVG((julianday(stopped_at) - julianday(started_at)) * 86400.0) AS sec
           FROM task_instances
           WHERE queue_id = ?
             AND status IN ('completed','finished')
             AND started_at IS NOT NULL AND stopped_at IS NOT NULL""",
        (queue_id,)
    )
    avg_sec = (avg or {}).get('sec') if avg else None

    items = []
    rank = 0            # 排队名次：只统计 queued 任务，按 queue_position 升序递增
    # 当前占用者（preparing/running）的已用时长先从估算里扣掉；没有占用者则为 0。
    now = datetime.now()
    wait_offset = 0.0
    for r in rows:
        if r['status'] not in ('preparing', 'running'):
            continue
        if avg_sec is None:
            wait_offset = 0.0
            break
        started = r['started_at'] or r['prepare_started_at']
        if started:
            try:
                elapsed = (now - datetime.fromisoformat(str(started).replace(' ', 'T'))).total_seconds()
            except (ValueError, TypeError):
                elapsed = 0.0
            wait_offset += max(0.0, avg_sec - elapsed)
        else:
            wait_offset += avg_sec
        break  # 串行队列最多一个占用者

    for r in rows:
        status = r['status']
        if status == 'running':
            # 运行中的任务不占「等待」名次
            label, est = '-', None
        elif status == 'queued':
            # 名次而非绝对序号：queue_position 只增不减（每次「启动」重新入队 +1），
            # 会有空洞，直接显示绝对序号会误导（第 4 个排队的任务可能显示 9）。
            rank += 1
            label = f"{rank} (等待中)"
            if avg_sec is None:
                est = None
            else:
                est = (now + timedelta(seconds=wait_offset + avg_sec)).isoformat()
                wait_offset += avg_sec
        else:
            label, est = '-', None

        items.append(QueueTaskItem(
            id=r['id'],
            name=r['name'],
            status=status,
            queue_position=r['queue_position'] or 0,
            queue_priority=r.get('queue_priority') or 0,
            is_jumped=(r.get('queue_priority') or 0) > 0,
            position_label=label,
            created_at=r['created_at'],
            estimated_start_at=est,
            created_by=r['created_by'],
            started_at=r['started_at'],
            stopped_at=r['stopped_at'],
            duration_seconds=_duration_seconds(r['started_at'], r['stopped_at']),
            completed_tasks=r['completed_tasks'] or 0,
            failed_tasks=r['failed_tasks'] or 0,
            total_tasks=r['total_tasks'] or 0,
        ))

    return items


@router.post("/{queue_id}/tasks/{task_id}/jump")
async def jump_queue_task(
    queue_id: str,
    task_id: str,
    current_user: dict = Depends(require_operator),
):
    """插队：把排队中的任务提到本队列最优先的放行顺序。

    只调整**顺序**，不突破并发额度：队列槽位已满时插队任务照样得等，
    只是下一个空出来的槽位会归它。语义上要和「立即运行」区分开——后者会
    让 active_tasks 超过 effective_concurrent，看板资源估算和「已满」判断都会失真。

    改完立即生效：调度器每次抢占都重新读 priority，不需要重新入队或重启。
    若此刻队列正好有空槽位，主动触发一次调度，让插队立即被放行。
    """
    from ..services.queue_scheduler import jump_task, schedule_queue

    task = await async_query_one(
        "SELECT id, queue_id, status FROM task_instances WHERE id = ?", (task_id,)
    )
    if not task:
        raise HTTPException(status_code=404, detail=f"任务 '{task_id}' 不存在")
    if task["queue_id"] != queue_id:
        raise HTTPException(
            status_code=400,
            detail=f"任务 '{task_id}' 不属于队列 '{queue_id}'（当前队列: {task['queue_id']}）",
        )

    updated = await async_execute(jump_task, task_id)
    if not updated:
        # 状态不是 queued：可能已被调度器领走（preparing/running），也可能是终态/已停止
        cur = await async_query_one(
            "SELECT status FROM task_instances WHERE id = ?", (task_id,)
        )
        raise HTTPException(
            status_code=400,
            detail=f"只有「排队中」的任务可以插队，当前状态: {(cur or {}).get('status') or '未知'}",
        )

    asyncio.create_task(schedule_queue(queue_id))

    return {
        "message": f"任务 '{task_id}' 已插队，将优先放行",
        "id": task_id,
        "queue_priority": updated["queue_priority"],
    }


@router.post("/{queue_id}/tasks/{task_id}/cancel-jump")
async def cancel_queue_task_jump(
    queue_id: str,
    task_id: str,
    current_user: dict = Depends(require_operator),
):
    """取消插队：priority 置回 0，任务回到它原本的排队名次。

    插队只改 priority、不动 queue_position，所以取消后无需重排，
    任务直接落回加入队列时的位置。
    """
    from ..services.queue_scheduler import cancel_jump

    task = await async_query_one(
        "SELECT id, queue_id, status FROM task_instances WHERE id = ?", (task_id,)
    )
    if not task:
        raise HTTPException(status_code=404, detail=f"任务 '{task_id}' 不存在")
    if task["queue_id"] != queue_id:
        raise HTTPException(
            status_code=400,
            detail=f"任务 '{task_id}' 不属于队列 '{queue_id}'",
        )

    updated = await async_execute(cancel_jump, task_id)
    if not updated:
        raise HTTPException(
            status_code=400,
            detail="该任务当前没有插队（或已不在排队中），无法取消",
        )

    return {"message": f"任务 '{task_id}' 已取消插队", "id": task_id}


@router.post("/{queue_id}/stop-all")
async def stop_all_queue_tasks(
    queue_id: str,
    current_user: dict = Depends(get_current_user)
):
    """
    停止队列：把队列中「排队中」的任务全部重置为「待启动」。

    不影响正在运行的任务，也不删除任务 —— 只是让它们退出排队，
    之后可以再通过「启动队列」或单个「启动」重新入队。
    """
    queue = await async_query_one("SELECT id, enabled FROM task_queues WHERE id = ?", (queue_id,))
    if not queue:
        raise HTTPException(status_code=404, detail=f"队列 '{queue_id}' 不存在")
    if int(queue.get("enabled") if queue.get("enabled") is not None else 1) == 0:
        raise HTTPException(status_code=400, detail=f"队列 '{queue_id}' 已停用，请先启用后再启动")

    pending = await async_query(
        "SELECT id FROM task_instances WHERE queue_id = ? AND status = 'queued'",
        (queue_id,)
    )

    if pending:
        await async_db_execute(
            "UPDATE task_instances SET status = 'created' "
            "WHERE queue_id = ? AND status = 'queued'",
            (queue_id,)
        )

    return {
        "message": f"已停止队列 '{queue_id}'：{len(pending)} 个排队任务已重置为待启动",
        "stopped_count": len(pending),
    }


@router.post("/{queue_id}/start-all")
async def start_all_queue_tasks(
    queue_id: str,
    current_user: dict = Depends(get_current_user)
):
    """
    启动队列：把队列中「待启动 / 已停止」的任务全部重新入队，
    由调度器按 queue_position 依次放行（第一个运行，其余排队）。
    """
    from ..services.queue_scheduler import schedule_queue

    queue = await async_query_one("SELECT id, enabled FROM task_queues WHERE id = ?", (queue_id,))
    if not queue:
        raise HTTPException(status_code=404, detail=f"队列 '{queue_id}' 不存在")
    if int(queue.get("enabled") if queue.get("enabled") is not None else 1) == 0:
        raise HTTPException(status_code=400, detail=f"队列 '{queue_id}' 已停用，请先启用后再启动")

    starters = await async_query(
        "SELECT id FROM task_instances "
        "WHERE queue_id = ? AND status IN ('created', 'stopped') "
        "ORDER BY queue_position ASC",
        (queue_id,)
    )
    if not starters:
        return {"message": f"队列 '{queue_id}' 没有可启动的任务", "started_count": 0}

    # 队列若处于暂停态（批量实验的「暂停调度」置的位），调度器额度恒为 0，
    # 任务转成 queued 也一个都放行不了 —— 看起来就像「启动按钮没反应」。
    # 这里顺手清掉暂停位：用户点「启动队列」的意图就是让它跑起来。
    await async_db_execute(
        "UPDATE task_queues SET paused = 0 WHERE id = ?", (queue_id,)
    )

    # 统一置为 queued，再交给调度器 —— 调度器本身会保证串行（只放行队首）。
    # 这样启动路径与单个「启动」完全一致，不需要两套逻辑。
    await async_db_execute(
        "UPDATE task_instances SET status = 'queued' "
        "WHERE queue_id = ? AND status IN ('created', 'stopped')",
        (queue_id,)
    )

    asyncio.create_task(schedule_queue(queue_id))

    return {
        "message": f"已启动队列 '{queue_id}'：{len(starters)} 个任务已加入执行",
        "started_count": len(starters),
    }


@router.post("/{queue_id}/cancel-all")
async def cancel_all_queue_tasks(
    queue_id: str,
    current_user: dict = Depends(get_current_user)
):
    """
    （保留）一键取消队列中所有排队任务，状态改为 stopped。
    UI 已改用 stop-all；此接口保留兼容旧调用。
    """
    # 验证队列是否存在
    queue = await async_query_one(
        "SELECT id FROM task_queues WHERE id = ?",
        (queue_id,)
    )

    if not queue:
        raise HTTPException(status_code=404, detail=f"队列 '{queue_id}' 不存在")

    # 先查出待取消的任务（用于回传数量）；changes() 是连接级的，不能另开连接读取
    pending = await async_query(
        "SELECT id FROM task_instances WHERE queue_id = ? AND status = 'queued'",
        (queue_id,)
    )

    if pending:
        await async_db_execute(
            """UPDATE task_instances
               SET status = 'stopped', stopped_at = ?
               WHERE queue_id = ? AND status = 'queued'""",
            (datetime.now().isoformat(), queue_id)
        )

    return {
        "message": f"已取消队列 '{queue_id}' 中 {len(pending)} 个排队任务",
        "cancelled_count": len(pending)
    }


@router.delete("/{queue_id}")
async def delete_queue(
    queue_id: str,
    current_user: dict = Depends(get_current_user)
):
    """
    删除队列（仅允许删除空队列）。

    队列是可复用的容器，有任务关联时不该被删掉 —— 否则任务会带着一个
    已不存在的 queue_id，在筛选里变成「幽灵队列」。只允许删除一个任务都没有的队列。
    """
    queue = await async_query_one(
        "SELECT id FROM task_queues WHERE id = ?",
        (queue_id,)
    )

    if not queue:
        raise HTTPException(status_code=404, detail=f"队列 '{queue_id}' 不存在")

    # 只有空队列才能删除
    used = await async_query_one(
        "SELECT COUNT(*) AS n FROM task_instances WHERE queue_id = ?",
        (queue_id,)
    )
    if (used or {}).get("n", 0) > 0:
        raise HTTPException(
            status_code=400,
            detail=f"队列 '{queue_id}' 下还有 {used['n']} 个任务，无法删除。"
                   f"请先移除这些任务，或直接保留该队列。"
        )

    await async_db_execute("DELETE FROM task_queues WHERE id = ?", (queue_id,))

    return {"message": f"队列 '{queue_id}' 已删除"}
