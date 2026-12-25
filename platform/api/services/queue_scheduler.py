"""
队列调度器服务

实现事件驱动的队列任务调度逻辑：
1. 串行执行：同一队列内默认同时只有一个任务运行
2. 长尾跳过（可选）：跑着的任务进入尾部窗口（剩余量 <= 阈值）后，允许提前放行
   后续任务，同一队列最多同时占用 `TAIL_SKIP_MAX_ACTIVE` + 1 个槽位
3. 队列间并行：不同队列互不影响，各自独立调度
4. 自动调度：任务启动/停止/完成时触发调度

全局沙箱上限（原 MAX_TOTAL_SANDBOXES）已取消：队列调度只受「同队列串行」约束，
concurrent_num 仅作为实例参数透传，不再参与放行判断。
"""
import asyncio
import json
import logging
import random
import sqlite3
from typing import Iterable, Optional

from ..core.config import settings
from ..core.database import (
    async_query, async_query_one, async_db_execute, async_execute, get_connection,
)

logger = logging.getLogger(__name__)

# 占用队列槽位的状态：preparing 也算占用，因为任务在 _prepare_instance（OBS 下载、
# 打包、统计任务数）期间还没变成 running，若此刻放行下一个任务，队列就不再串行了。
OCCUPYING_STATUSES = ("preparing", "running")

# 抢占队首时遇到 `database is locked` 的重试次数与基础退避。
# 退避是指数的（0.5s / 1s / 2s）并加 30% 抖动 —— 4 个 uvicorn worker 各跑一份
# 调度器，固定退避会让它们同步重试、再次撞在一起。
_CLAIM_RETRIES = 3
_CLAIM_BACKOFF_SEC = 0.5
# 单次 schedule_queue 最多连续放行的排队任务数（软隔离多微批队列释放大额配额时可连续放行）
_MAX_CLAIMS_PER_SCHEDULE = 64

# 专项归属标签别名映射：兼容中英文与历史命名（金融/前端/搜索/通用）
SPECIALTY_ALIASES = {
    "finance": "finance",
    "fin": "finance",
    "金融": "finance",
    "财经": "finance",
    "frontend": "frontend",
    "fe": "frontend",
    "前端": "frontend",
    "search": "search",
    "搜索": "search",
    "检索": "search",
    "general": "general",
    "common": "general",
    "default": "general",
    "通用": "general",
    "生活学习": "general",
}


def normalize_specialty(raw: Optional[str]) -> str:
    """规范化专项标识；空串返回 ''，未知自定义专项去空白并小写英文保留。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if lowered in SPECIALTY_ALIASES:
        return SPECIALTY_ALIASES[lowered]
    if text in SPECIALTY_ALIASES:
        return SPECIALTY_ALIASES[text]
    return lowered


def normalize_specialties(
    specialty: Optional[str] = None,
    specialties: Optional[Iterable[str]] = None,
    domain: Optional[str] = None,
) -> tuple[str, list[str]]:
    """合并并归一化主专项与多专项列表，保证两者一致且无重复。"""
    primary = normalize_specialty(specialty) or normalize_specialty(domain)
    items: list[str] = []
    seen: set[str] = set()

    def _add(val: Optional[str]) -> None:
        norm = normalize_specialty(val)
        if norm and norm not in seen:
            seen.add(norm)
            items.append(norm)

    if primary:
        _add(primary)
    if specialties is not None:
        for item in specialties:
            _add(item)
    if domain:
        _add(domain)
    if not primary and items:
        primary = items[0]
    return primary, items


def parse_queue_specialties(queue_row: dict) -> tuple[str, list[str]]:
    """从数据库行解析 (primary_specialty, specialties_list)。"""
    raw_list: list[str] = []
    raw_json = queue_row.get("specialties_json")
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                raw_list = [str(x) for x in parsed if str(x or "").strip()]
        except (ValueError, TypeError):
            raw_list = []
    elif isinstance(raw_json, list):
        raw_list = [str(x) for x in raw_json if str(x or "").strip()]
    return normalize_specialties(
        specialty=queue_row.get("specialty"),
        specialties=raw_list,
    )


def queue_matches_specialty(queue_row: dict, target_specialty: Optional[str]) -> bool:
    """判断队列是否归属于目标专项（支持别名归一化与多专项匹配）。"""
    wanted = normalize_specialty(target_specialty)
    if not wanted:
        return True
    primary, all_specs = parse_queue_specialties(queue_row)
    return wanted == primary or wanted in all_specs


def parse_max_concurrency(value) -> Optional[int]:
    """解析软隔离并发配额上限：None / 0 表示不限制；正整数表示软隔离上限。"""
    if value is None:
        return None
    v = int(value)
    return v if v > 0 else None


def compute_available_concurrency(queue_row: dict, active_concurrency: int) -> Optional[int]:
    """计算队列实时剩余可用软隔离并发配额。

    未设置 max_concurrency 时返回 None；停用/暂停时剩余可用配额恒为 0。
    """
    cap = parse_max_concurrency(queue_row.get("max_concurrency"))
    if cap is None:
        return None
    enabled = int(queue_row.get("enabled") if queue_row.get("enabled") is not None else 1)
    paused = int(queue_row.get("paused") or 0)
    if not enabled or paused:
        return 0
    return max(0, cap - max(0, int(active_concurrency or 0)))


def select_recommended_queues(
    queues: list[dict],
    concurrency_stats: dict[str, dict],
    specialty: Optional[str] = None,
    required_concurrency: int = 1,
    include_general_fallback: bool = True,
) -> tuple[list[dict], bool, str]:
    """按专项筛选并排序可用队列，返回 (排序后的候选列表, fallback_used, reason)。

    仅选择 enabled=1 且 paused=0 的队列；若指定专项无命中且允许回退，依次回退
    general 通用队列与任意可用队列。
    """
    wanted = normalize_specialty(specialty)
    req = max(1, int(required_concurrency or 1))
    usable = [
        q for q in queues
        if int(q.get("enabled") if q.get("enabled") is not None else 1) == 1
        and int(q.get("paused") or 0) == 0
    ]
    if not usable:
        return [], False, "没有已启用且未暂停的队列"

    fallback_used = False
    reason = ""
    if wanted:
        matched = [q for q in usable if queue_matches_specialty(q, wanted)]
        if matched:
            candidates = matched
            reason = f"命中专项 '{wanted}' 专属队列"
        elif include_general_fallback:
            general = [q for q in usable if queue_matches_specialty(q, "general")]
            if general:
                candidates = general
                fallback_used = True
                reason = f"专项 '{wanted}' 无专属可用队列，已回退到通用队列"
            else:
                candidates = usable
                fallback_used = True
                reason = f"专项 '{wanted}' 与通用专项均无匹配队列，已回退到全部可用队列"
        else:
            return [], False, f"专项 '{wanted}' 无可用队列"
    else:
        candidates = usable
        reason = "按全局优先级与负载推荐可用队列"

    def _sort_key(q: dict):
        qid = q["id"]
        st = concurrency_stats.get(qid) or {}
        active_conc = int(st.get("active_concurrency") or 0)
        queued_conc = int(st.get("queued_concurrency") or 0)
        cap = parse_max_concurrency(q.get("max_concurrency"))
        avail = compute_available_concurrency(q, active_conc)
        can_fit = 0 if (avail is None or avail >= req) else 1
        is_def = 0 if int(q.get("is_default_for_specialty") or 0) == 1 else 1
        prio = -int(q.get("priority") or 0)
        util = (active_conc / cap) if (cap and cap > 0) else 0.0
        return (can_fit, is_def, prio, queued_conc, util, str(q.get("id") or ""))

    ordered = sorted(candidates, key=_sort_key)
    return ordered, fallback_used, reason


def global_max_concurrent() -> int:
    """全局并发上限（QUEUE_MAX_CONCURRENT，默认 10）。

    任何队列的实际并发都不会超过它。设为 1 则所有队列严格串行。
    """
    try:
        n = int(settings.QUEUE_MAX_CONCURRENT)
    except (TypeError, ValueError):
        n = 2
    return max(1, n)


def effective_concurrent(queue_max_concurrent) -> int:
    """队列的实际并发 = min(全局上限, 队列自己的 max_concurrent)。

    队列的 max_concurrent 是「这个队列想要多少」，全局值是「整个平台最多多少」，
    取较小者。创建队列时的默认值是 1。
    """
    try:
        q = int(queue_max_concurrent or 1)
    except (TypeError, ValueError):
        q = 1
    return max(1, min(global_max_concurrent(), q))


def slot_condition_sql(placeholders: str) -> str:
    """构造「本队列还有可用槽位 / 软隔离并发配额」的 SQL 条件。

    三处入口共用这一份条件，避免规则分叉：
      - `_try_claim_next`（队列自动放行）
      - `instances.start_instance`（用户手动点「启动」）
      - `find_schedulable_queues`（后台兜底唤醒）

    额度规则（全部在 SQL 内完成，保持单语句原子性）：
      1. 停用（q.enabled=0）或暂停（q.paused=1）：额度直接归零，不再放行新任务，
         已经 preparing/running 的任务不受影响。
      2. 软隔离并发配额模式（q.max_concurrency > 0，TEAM-245 / A5）：
         - 按队列累计活跃运行并发（preparing + running 实例的 concurrent_num 之和，
           含同一管线多微批共享该队列）+ 待放行实例 concurrent_num <= q.max_concurrency；
         - 严格有序排队（no_earlier_queued）：前方存在更高优先级或更早位置的 queued
           任务时，后到的低并发任务不跳过队首插队，防止饿死。
      3. 传统槽位模式（q.max_concurrency IS NULL 或 <= 0，100% 兼容存量队列）：
         - 基础额度 = min(QUEUE_MAX_CONCURRENT, 队列的 max_concurrent)
         - 长尾额度 = 基础额度 + 1（仅当队列开启长尾跳过且有 running 任务进入尾部窗口）
    """
    global_max = global_max_concurrent()
    window = """EXISTS (
        SELECT 1 FROM task_instances t
         WHERE t.queue_id = task_instances.queue_id
           AND t.status = 'running'
           AND t.total_tasks > 0
           AND (t.total_tasks - (t.completed_tasks + t.failed_tasks))
               < max(1.0, max(1, COALESCE(t.concurrent_num, 1)) * q.tail_skip_percent / 100.0)
    )"""
    no_earlier_queued = """NOT EXISTS (
        SELECT 1 FROM task_instances p
         WHERE p.queue_id = task_instances.queue_id
           AND p.status = 'queued'
           AND p.id != task_instances.id
           AND (
               COALESCE(p.queue_priority, 0) > COALESCE(task_instances.queue_priority, 0)
               OR (
                   COALESCE(p.queue_priority, 0) = COALESCE(task_instances.queue_priority, 0)
                   AND COALESCE(p.queue_position, 0) < COALESCE(task_instances.queue_position, 0)
               )
           )
    )"""
    return f"""(
        SELECT CASE
            WHEN COALESCE(q.enabled, 1) = 0 OR COALESCE(q.paused, 0) = 1 THEN 0
            WHEN COALESCE(q.max_concurrency, 0) > 0 THEN
                CASE WHEN {no_earlier_queued}
                      AND COALESCE((
                          SELECT SUM(max(1, COALESCE(o.concurrent_num, 1)))
                            FROM task_instances o
                           WHERE o.queue_id = task_instances.queue_id
                             AND o.status IN ({placeholders})
                      ), 0) + max(1, COALESCE(task_instances.concurrent_num, 1)) <= q.max_concurrency
                     THEN 1 ELSE 0 END
            ELSE
                CASE WHEN (
                    SELECT COUNT(*) FROM task_instances o
                     WHERE o.queue_id = task_instances.queue_id
                       AND o.status IN ({placeholders})
                ) < (
                    min({global_max}, max(1, COALESCE(q.max_concurrent, 1)))
                    + (
                        CASE
                          WHEN COALESCE(q.tail_skip_enabled, 0) = 1 AND {window}
                          THEN 1
                          ELSE 0
                        END
                    )
                ) THEN 1 ELSE 0 END
        END
        FROM (SELECT 1) _slot_anchor
        LEFT JOIN task_queues q ON q.id = task_instances.queue_id
    ) = 1"""


def slot_condition_params() -> list:
    """`slot_condition_sql` 的绑定参数（与 SQL 中两组 OCCUPYING_STATUSES 占位符对应）。"""
    return list(OCCUPYING_STATUSES) * 2


def _try_claim_next(queue_id: str) -> dict | None:
    """原子地「选出队首排队任务并占住它」。

    必须做成单条语句：生产是 --workers 4，多个 worker 会同时调度同一队列。
    如果拆成「先查占用、再选任务、再 UPDATE」（各自都是独立语句），两个 worker 会
    同时通过占用检查，然后各自领走一个不同的任务，串行就被破坏（实测可复现）。
    这里把「队列是否还有可用槽位」当成 UPDATE 的 WHERE 条件，由 SQLite 的写锁保证
    原子：只有 rowcount 命中一行的调用才是赢家，其余拿不到结果直接放弃。

    槽位规则（读取任务队列行与全局配置，全部在 SQL 内判定以保持原子性）：
      基础额度 = min(QUEUE_MAX_CONCURRENT, 队列的 max_concurrent)
                 —— 全局上限封顶，队列自己的 max_concurrent 决定它想要多少
      长尾额度 = 基础额度 + 1
                 —— 仅当队列开启长尾跳过、且已有一个 running 任务进入尾部窗口
                 窗口不存在时回落到基础额度。

    队首口径：`ORDER BY queue_priority DESC, queue_position ASC`。插队任务
    （priority > 0）一律排在普通任务（priority = 0）前面，插队任务之间仍按
    queue_position 先来后到。插队只改放行顺序，不改额度——槽位满了照样排队。

    Returns:
        抢到的任务行（dict），未抢到返回 None。
    """
    occ = ",".join("?" * len(OCCUPYING_STATUSES))
    with get_connection() as conn:
        row = conn.execute(
            f"""UPDATE task_instances
                   SET status = 'preparing', pid = NULL, started_at = NULL,
                       error_summary = NULL,
                       prepare_started_at = datetime('now')
                 WHERE id = (
                     SELECT id FROM task_instances
                      WHERE queue_id = ? AND status = 'queued'
                      ORDER BY queue_priority DESC, queue_position ASC
                      LIMIT 1
                 )
                   AND {slot_condition_sql(occ)}
             RETURNING *""",
            (queue_id, *slot_condition_params())
        ).fetchone()
        return dict(row) if row else None


def jump_task(task_id: str) -> dict | None:
    """把排队中的任务插到队首（调度顺序上最优先）。

    只对 `queued` 生效：已经 preparing/running 的任务无队可插（它已经在跑了），
    终态任务也不该被插队。原子地「校验状态 + 提高优先级」放在同一条 UPDATE 里，
    避免与调度器抢占赛跑：若此刻它刚好被 _try_claim_next 领走，这里的
    `status='queued'` 条件就会落空，返回 None 让调用方提示用户。

    priority 取「本队列当前最大 priority + 1」，于是后插队的排在前插队的前面
    （最新的一次插队最优先），符合「刚才那个我现在就要」。

    Returns:
        更新后的任务行（dict）；任务不存在、不在排队中、或已被调度器领走时返回 None。
    """
    with get_connection() as conn:
        row = conn.execute(
            """UPDATE task_instances
                  SET queue_priority = COALESCE((
                          SELECT MAX(queue_priority) FROM task_instances o
                           WHERE o.queue_id = task_instances.queue_id
                      ), 0) + 1
                WHERE id = ? AND status = 'queued'
            RETURNING *""",
            (task_id,),
        ).fetchone()
        return dict(row) if row else None


def cancel_jump(task_id: str) -> dict | None:
    """取消插队：priority 置回 0，任务回到普通队列里它原来的位置。

    position 从未被插队改动（插队只动 priority），所以取消后不需要重排，
    直接落回它加入队列时的名次。

    同样只认 queued：已经放行的任务不能「退回」排队——那会把一个正在下载或
    正在跑的任务重新标成 queued，破坏槽位统计。
    """
    with get_connection() as conn:
        row = conn.execute(
            """UPDATE task_instances SET queue_priority = 0
                WHERE id = ? AND status = 'queued' AND queue_priority > 0
            RETURNING *""",
            (task_id,),
        ).fetchone()
        return dict(row) if row else None


async def schedule_queue(queue_id: str):
    """
    队列调度核心逻辑（支持传统槽位模式与软隔离逻辑并发配额模式）

    当队列中有任务状态变化或配额配置变更时调用，按队列顺序连续放行满足
    槽位 / 软隔离并发配额上限的排队任务，直到配额耗尽或队列清空。

    Args:
        queue_id: 队列ID
    """
    logger.info(f"Scheduling queue: {queue_id}")

    claimed_count = 0
    for _ in range(_MAX_CLAIMS_PER_SCHEDULE):
        # 原子抢占队首排队任务（内含槽位/软隔离并发配额判断，多 worker 安全）
        # 必须兜住 `database is locked`：避免异常逃逸导致本次调度静默丢失。
        queued_task = None
        for attempt in range(_CLAIM_RETRIES):
            try:
                queued_task = await async_execute(_try_claim_next, queue_id)
                break
            except sqlite3.OperationalError as e:
                if "locked" not in str(e).lower() and "busy" not in str(e).lower():
                    raise
                if attempt == _CLAIM_RETRIES - 1:
                    logger.warning(
                        f"Queue {queue_id}: 抢占队首时数据库持续被锁（{_CLAIM_RETRIES} 次重试均失败），"
                        f"本次调度跳过，任务仍在队列中: {e}")
                    return
                delay = _CLAIM_BACKOFF_SEC * (2 ** attempt) * (1 + random.random() * 0.3)
                logger.info(f"Queue {queue_id}: 数据库被锁，{delay:.1f}s 后重试 "
                            f"({attempt + 1}/{_CLAIM_RETRIES})")
                await asyncio.sleep(delay)

        if not queued_task:
            if claimed_count == 0:
                logger.info(f"Queue {queue_id}: no claimable task (occupied, quota full, disabled, or empty)")
            return

        claimed_count += 1
        task_id = queued_task['id']
        logger.info(f"Starting queued task {task_id} (queue_position: {queued_task['queue_position']})")

        try:
            from ..routers.instances import _prepare_and_launch

            task = asyncio.create_task(_prepare_and_launch(task_id, queued_task))
            task.add_done_callback(_log_task_failure(task_id))
            logger.info(f"Task {task_id} handed to _prepare_and_launch from queue {queue_id}")

        except Exception as e:
            logger.error(f"Failed to start task {task_id}: {e}")
            await async_db_execute(
                "UPDATE task_instances SET status = 'queued' WHERE id = ?",
                (task_id,)
            )
            return


def _log_task_failure(task_id: str):
    """create_task 的异常兜底：记录 + 把实例标为 failed。

    协程内部异常不会传给 create_task 的调用方，只会留下
    "Task exception was never retrieved"。置为 failed 后同队列不再被它占住，
    find_schedulable_queues 的兜底扫描会放行下一个任务。
    """
    def _cb(task: asyncio.Task):
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        logger.error(f"Background launch of task {task_id} crashed: {exc}", exc_info=exc)
        try:
            with get_connection() as conn:
                conn.execute(
                    "UPDATE task_instances SET status='failed', error_summary=? "
                    "WHERE id=? AND status='preparing'",
                    (f"后台启动协程异常: {str(exc)[:400]}", task_id),
                )
        except Exception as e:
            logger.error(f"Failed to reset crashed task {task_id}: {e}")
    return _cb


def find_schedulable_queues() -> list[str]:
    """找出「队首排队任务满足槽位 / 软隔离并发配额放行条件」的队列。

    复用与 `_try_claim_next` 完全同源的 `slot_condition_sql`：
      - 覆盖传统槽位队列空闲 / 多槽位有余量；
      - 覆盖软隔离并发配额队列（已有运行任务但剩余并发配额足以容纳队首微批）；
      - 自动跳过已停用（enabled=0）或已暂停（paused=1）队列。
    """
    occ = ",".join("?" * len(OCCUPYING_STATUSES))
    try:
        with get_connection() as conn:
            rows = conn.execute(
                f"""SELECT DISTINCT task_instances.queue_id
                      FROM task_instances
                     WHERE task_instances.status = 'queued'
                       AND task_instances.queue_id IS NOT NULL
                       AND task_instances.id = (
                           SELECT h.id FROM task_instances h
                            WHERE h.queue_id = task_instances.queue_id
                              AND h.status = 'queued'
                            ORDER BY COALESCE(h.queue_priority, 0) DESC,
                                     COALESCE(h.queue_position, 0) ASC
                            LIMIT 1
                       )
                       AND {slot_condition_sql(occ)}""",
                tuple(slot_condition_params()),
            ).fetchall()
        return [r["queue_id"] for r in rows]
    except Exception as e:
        logger.error(f"find_schedulable_queues failed: {e}")
        return []


def recover_stuck_preparing(timeout_seconds: int | None = None) -> set[str]:
    """回收「卡住的 preparing」实例，返回需要重新调度的队列 id 集合。

    与 recover_orphan_preparing 的区别：
      - 那个只在**后端启动时**跑一次，且只认 pid/started_at 都为 NULL；
      - 这个挂在后台 refresher 的每轮里持续跑，覆盖「协程中途消失」的场景
        （worker 被 reload、事件循环异常、外部下载永久挂起）。

    判定：status='preparing' 且 pid IS NULL（本次准备还没拉起进程），
    且 prepare_started_at 距现在超过阈值。

    prepare_started_at 由进入 preparing 的 UPDATE 用 SQLite 的 datetime('now')（UTC）写入，
    与本函数的 datetime('now') 基准一致。**不能**用 created_at：它是任务创建时间（且由
    Python 以本地时间写入），排队久的任务一进 preparing 就会被判超时，真正卡住的实例
    反而要等 8 小时以上。

    旧数据没有 prepare_started_at 时退回 created_at（这类行只可能是升级前遗留的卡住实例）。

    幂等、多 worker 安全：UPDATE 带 status='preparing' 条件，重复执行只会命中一次。
    """
    from ..core.config import settings

    limit = timeout_seconds if timeout_seconds is not None else settings.PREPARE_TIMEOUT_SECONDS
    queues: set[str] = set()
    try:
        with get_connection() as conn:
            rows = conn.execute(
                """SELECT id, queue_id, prepare_started_at FROM task_instances
                    WHERE status='preparing' AND pid IS NULL
                      AND julianday(COALESCE(prepare_started_at, created_at))
                          < julianday('now', ?)""",
                (f"-{int(limit)} seconds",),
            ).fetchall()
            for r in rows:
                cur = conn.execute(
                    "UPDATE task_instances SET status='failed', error_summary=? "
                    "WHERE id=? AND status='preparing' AND pid IS NULL",
                    (f"准备阶段超过 {limit}s 未完成（判定为卡住），已标记为失败", r["id"]),
                )
                if cur.rowcount and r["queue_id"]:
                    queues.add(r["queue_id"])
                if cur.rowcount:
                    logger.warning(f"回收卡住的 preparing 实例 {r['id']} -> failed")
    except Exception as e:
        logger.error(f"recover_stuck_preparing failed: {e}")
    return queues


async def resume_all_queues():
    """
    启动时对所有「有排队任务」的队列做一次调度。

    必要性：调度是事件驱动的（启动/停止/完成时触发）。若后端在「整条队列都处于
    queued、没有任何 running/preparing 兄弟任务」时重启，就没有任何事件会再触发
    调度——后台 refresher 只扫 running/preparing/终态行，看不到这些 queued 任务，
    它们会被永久搁死。这里在 startup 时兜底补一次。

    返回触发的队列数。
    """
    try:
        rows = await async_query(
            "SELECT DISTINCT ti.queue_id "
            "FROM task_instances ti "
            "LEFT JOIN task_queues tq ON tq.id = ti.queue_id "
            "WHERE ti.status = 'queued' AND ti.queue_id IS NOT NULL "
            "  AND COALESCE(tq.enabled, 1) = 1 AND COALESCE(tq.paused, 0) = 0",
            ()
        )
    except Exception as e:
        logger.error(f"resume_all_queues query failed: {e}")
        return 0

    for row in rows:
        qid = row["queue_id"]
        logger.info(f"Resuming queue with queued tasks: {qid}")
        asyncio.create_task(schedule_queue(qid))

    return len(rows)
