# -*- coding: utf-8 -*-
"""资源看板聚合端点。

一次请求返回看板全部数据集，避免前端为了几张图重复拉全量 /api/instances。

口径与首页「当前资源使用情况」完全一致：
- used_*  = status ∈ {running, preparing}，单实例占用 = concurrent_num × 单沙箱资源
- queued_* 单列，不计入已用
- 沙箱 OS / 资源池 / harness 都复用 instances 的解析链路（含 _RES_CACHE）

趋势没有历史采样表，用实例的 started_at/stopped_at 扫描线重建，响应标注
source="estimated"。
"""
import asyncio
import json
import time
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query

from ..core.database import async_execute, async_query, get_connection
from ..core.security import require_operator
from ..models.stats import (
    StatsResponse, StatsSummary, StatusCount, HarnessCount, SandboxTypeCount,
    SandboxSpecCount,
    OsComparison, UserUsage, PoolUsageItem, ProxyUsageItem, Trend, TrendPoint,
    TaskStatsResponse, TaskStatsSummary, TaskDailyStat,
    TaskHourlyStat, TaskFailureStat, TaskOwnerStat, TaskStatsOptions,
)
from ..services import stats as stats_service
from ..services import proxy as proxy_service
from . import instances, resource_pools

router = APIRouter(prefix="/api/stats", tags=["stats"])

# 趋势重建的行数上限：每行要解析一次 config_snapshot，行数过多会拖慢请求。
# 超出时只取最近 N 条，并在响应里标记 truncated。
TREND_MAX_ROWS = 5000


def _enrich(rows: list) -> list:
    """与 /api/instances 同一套派生：状态同步 + harness_type + 资源/池/OS。"""
    return [
        instances._with_resources(
            instances._with_harness_type(instances._sync_instance_status(dict(r), persist=False))
        )
        for r in rows
    ]


@router.get("", response_model=StatsResponse)
async def get_stats(
    hours: int = Query(24, ge=1, le=720),
    user: dict = Depends(require_operator),
):
    # 1) 全量状态计数：纯 SQL 聚合，不把整表读进 Python
    status_rows = await async_query(
        "SELECT status, COUNT(*) AS c FROM task_instances GROUP BY status"
    )
    status_counts = {r["status"]: r["c"] for r in status_rows}
    total = sum(status_counts.values())

    # 2) 活跃集合：只有这些行会占资源/排队，行数很少
    placeholders = ",".join("?" * len(stats_service.OCCUPYING))
    active_rows = await async_query(
        f"SELECT * FROM task_instances WHERE status IN ({placeholders}, 'queued') "
        "ORDER BY created_at DESC",
        (*stats_service.OCCUPYING,),
    )
    active = _enrich(active_rows)

    # 2.5) 代理名映射：导出服务 /export/proxy_list 实时取（60s 缓存），
    # 远端不可达时回退本地 settings/proxy_name.json
    proxy_map = await proxy_service.load_proxy_map_async()

    # 3) 趋势重建窗口内启动过的实例（只取需要的列）
    now = datetime.now()
    start_ts = now.timestamp() - hours * 3600
    start_text = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d %H:%M:%S")
    # created_at 早于窗口但仍在跑的实例也必须带上，否则曲线会平白少一截
    trend_rows = await async_query(
        "SELECT id, status, started_at, stopped_at, prepare_started_at, "
        "       concurrent_num, config_snapshot, create_params "
        "FROM task_instances "
        "WHERE (started_at IS NOT NULL OR prepare_started_at IS NOT NULL) "
        "  AND (created_at >= ? OR status IN ('running', 'preparing')) "
        "ORDER BY COALESCE(started_at, prepare_started_at) DESC LIMIT ?",
        (start_text, TREND_MAX_ROWS + 1),
    )
    truncated = len(trend_rows) > TREND_MAX_ROWS
    trend_rows = trend_rows[:TREND_MAX_ROWS]
    # 只需要资源字段；不做状态同步（裁剪后的行缺 pid/total_tasks，且趋势只认时间戳）
    trend_enriched = [instances._with_resources(dict(r)) for r in trend_rows]

    step = stats_service.bucket_seconds(hours)
    points = stats_service.reconstruct_trend(
        trend_enriched, start_ts, now.timestamp(), step
    )

    summary = stats_service.aggregate_summary(active)
    summary["instances_total"] = total
    summary["active_users"] = sum(
        1 for u in stats_service.user_leaderboard(active) if u["instances"] or u["queued"]
    )
    pools = stats_service.pool_usage(active, resource_pools.load_pools())
    summary["total_cpu"] = sum(p["total_cpu"] for p in pools if p["configured"])
    summary["total_memory_gb"] = sum(
        p["total_memory_gb"] for p in pools if p["configured"]
    )
    summary["max_sandboxes"] = sum(
        p["max_sandboxes"] for p in pools if p["configured"]
    )

    return StatsResponse(
        generated_at=now.isoformat(timespec="seconds"),
        range_hours=hours,
        summary=StatsSummary(**summary),
        status_distribution=[
            StatusCount(**x) for x in stats_service.status_distribution(status_counts)
        ],
        harness_distribution=[
            HarnessCount(**x) for x in stats_service.harness_distribution(active)
        ],
        sandbox_type_distribution=[
            SandboxTypeCount(**x) for x in stats_service.sandbox_type_distribution(active)
        ],
        spec_distribution=[
            SandboxSpecCount(**x) for x in stats_service.sandbox_spec_distribution(active)
        ],
        os_resource_comparison=OsComparison(
            **stats_service.os_resource_comparison(active)
        ),
        user_leaderboard=[
            UserUsage(**x) for x in stats_service.user_leaderboard(active)
        ],
        pool_usage=[
            PoolUsageItem(**x) for x in pools
        ],
        proxy_usage=[
            ProxyUsageItem(**x)
            for x in stats_service.proxy_load(active, proxy_map)
        ],
        trend=Trend(
            source="estimated",
            bucket_seconds=step,
            truncated=truncated,
            points=[TrendPoint(**p) for p in points],
        ),
    )



# ---------------------------------------------------------------------------
# 任务统计 —— 资源看板「任务统计」标签页
#
# 口径与年度报告 doc/year_report_2026.html 一致：
#   成功        = task_records.status = '任务成功'
#   执行前失败  = error_code ∈ PRE_EXEC_CODES（沙箱/网关/下载/配置；agent 一次都没跑）
#   零工具调用失败 = status='任务异常' 且有轨迹行但 tool_calls=0（首次 API 调用即失败）
#   有效口径成功率 = ok / (tasks - env - zerotool)
#   轨迹产出    = traj_level ∈ ('L2','L3') 为 L2+L3，traj_level='L3' 为 L3
#
# 时间轴是 task_records.finished_at（任务完成时间）。该字段 10 月前大部分缺失
# （7-9 月全空），所以这个看板只对最近几个月有意义。
#
# 粒度：start == end（选了一天）→ 按小时（24 个桶）；否则按天。
# 筛选：负责人 = task_instances.created_by；Harness / 模型 = create_params 的
#       harness_type / model_id。
# ---------------------------------------------------------------------------
MIN_INSTANCE_TASKS = 10
PRE_EXEC_CODES = ("C003", "S001", "S002", "S005", "S006", "S007",
                  "C001", "C004", "C005", "S003", "S004")
_SQL_PRE = ",".join(f"'{c}'" for c in PRE_EXEC_CODES)
TASK_STATS_DEFAULT_DAYS = 14
TASK_STATS_MAX_DAYS = 90
_TASK_STATS_TTL = 60.0
_SMALL_INST_TTL = 300.0
_OPTIONS_TTL = 300.0

# 进程内缓存（每个 uvicorn worker 各自一份）：小实例黑名单、筛选选项、统计结果。
# 有效实例过滤的 GROUP BY 实测 ~4.6s，不能每个请求都跑。
_small_inst_cache: dict = {"ts": 0.0, "json": None}
_small_refreshing = False
_task_stats_cache: dict[tuple, tuple[float, dict]] = {}
_options_cache: dict = {"ts": 0.0, "data": None}


def _pct(num: int, den: int):
    """百分数（1 位小数）；分母 <= 0 时返回 None（前端显示「—」而不是 0%）。"""
    return round(100.0 * num / den, 1) if den > 0 else None


def _small_instance_ids_json() -> str:
    """任务数 < MIN_INSTANCE_TASKS 的实例 id 列表（JSON 数组字符串）。"""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT instance_id FROM task_records GROUP BY instance_id "
            "HAVING COUNT(*) < ?", (MIN_INSTANCE_TASKS,)).fetchall()
    return json.dumps([r[0] for r in rows], ensure_ascii=False)


async def _small_json_cached() -> str:
    """小实例黑名单（JSON 字符串）。过期时先用旧值并后台刷新。

    同步重算要 ~4.6s（1200 万行 GROUP BY），过期时阻塞请求会把看板卡住；
    首次（无旧值）才同步等待。
    """
    global _small_refreshing
    now = time.time()
    val = _small_inst_cache["json"]
    if val is not None and now - _small_inst_cache["ts"] < _SMALL_INST_TTL:
        return val
    if val is None:
        js = await async_execute(_small_instance_ids_json)
        _small_inst_cache.update(ts=time.time(), json=js)
        return js
    if not _small_refreshing:
        _small_refreshing = True

        async def _bg():
            global _small_refreshing
            try:
                js = await async_execute(_small_instance_ids_json)
                _small_inst_cache.update(ts=time.time(), json=js)
            finally:
                _small_refreshing = False
        asyncio.create_task(_bg())
    return val


def _filter_sql(owner: str | None, harness: str | None, model: str | None):
    """筛选条件 → (sql 片段, 参数列表)。片段以 ' AND ...' 开头，无筛选时为空串。"""
    conds, params = [], []
    if owner:
        conds.append("ti.created_by = ?")
        params.append(owner)
    if harness:
        conds.append("json_extract(ti.create_params,'$.harness_type') = ?")
        params.append(harness)
    if model:
        conds.append("json_extract(ti.create_params,'$.model_id') = ?")
        params.append(model)
    return ((" AND " + " AND ".join(conds)) if conds else ""), params


_BASE_COLS = """
    COUNT(*) AS tasks,
    SUM(tr.status='任务成功') AS ok,
    SUM(tr.error_code IN ({pre})) AS env,
    SUM(CASE WHEN tr.status='任务异常'
              AND ttr.config_name IS NOT NULL
              AND COALESCE(ttr.tool_calls,0)=0
              AND COALESCE(tr.error_code,'') NOT IN ({pre})
         THEN 1 ELSE 0 END) AS zerotool,
    SUM(tr.traj_level IN ('L0','L1','L1.5','L2','L3')) AS graded,
    SUM(tr.traj_level IN ('L2','L3')) AS high,
    SUM(tr.traj_level='L3') AS l3
""".format(pre=_SQL_PRE)

_FROM = """
    FROM task_records tr
    LEFT JOIN task_instances ti ON ti.id = tr.instance_id
    LEFT JOIN task_traj_records ttr
           ON ttr.instance_id = tr.instance_id
          AND ttr.config_name = tr.config_name
    WHERE tr.finished_at >= ? AND tr.finished_at < ?
      AND tr.instance_id NOT IN (SELECT value FROM json_each(?))
"""


def _task_stats_rows(start: str, end_excl: str, small_json: str,
                     granularity: str, owner, harness, model) -> list[dict]:
    """按天（或按小时）聚合任务数/成功数/快速失败/Lx 产出。"""
    key_expr = ("substr(tr.finished_at,1,10)" if granularity == "day"
                else "substr(tr.finished_at,1,13)")
    fsql, fparams = _filter_sql(owner, harness, model)
    sql = (f"SELECT {key_expr} AS k, {_BASE_COLS} {_FROM} {fsql} "
           "GROUP BY 1 ORDER BY 1")
    with get_connection() as conn:
        rows = conn.execute(
            sql, (start, end_excl, small_json, *fparams)).fetchall()
    return [dict(r) for r in rows]


def _task_failures(start: str, end_excl: str, small_json: str,
                   owner, harness, model) -> list[dict]:
    """失败原因分布：按 error_code 聚合失败任务数。"""
    fsql, fparams = _filter_sql(owner, harness, model)
    sql = f"""
        SELECT COALESCE(tr.error_code,'(无码)') AS code, COUNT(*) AS n
        {_FROM} AND tr.status = '任务异常' {fsql}
        GROUP BY 1 ORDER BY 2 DESC
    """
    with get_connection() as conn:
        rows = conn.execute(sql, (start, end_excl, small_json, *fparams)).fetchall()
    return [dict(r) for r in rows]


def _task_owners(start: str, end_excl: str, small_json: str,
                 owner, harness, model) -> list[dict]:
    """负责人维度聚合。"""
    fsql, fparams = _filter_sql(owner, harness, model)
    sql = f"""
        SELECT COALESCE(ti.created_by,'(未知)') AS owner,
               {_BASE_COLS}
        {_FROM} {fsql}
        GROUP BY 1 ORDER BY tasks DESC
    """
    with get_connection() as conn:
        rows = conn.execute(sql, (start, end_excl, small_json, *fparams)).fetchall()
    return [dict(r) for r in rows]


def _task_options() -> dict:
    """筛选下拉选项：负责人 / Harness / 模型。"""
    with get_connection() as conn:
        owners = [r[0] for r in conn.execute(
            "SELECT DISTINCT created_by FROM task_instances "
            "WHERE created_by IS NOT NULL AND created_by <> '' ORDER BY 1")]
        harnesses = [r[0] for r in conn.execute(
            "SELECT DISTINCT json_extract(create_params,'$.harness_type') "
            "FROM task_instances WHERE create_params IS NOT NULL "
            "AND json_extract(create_params,'$.harness_type') IS NOT NULL ORDER BY 1")]
        models = [r[0] for r in conn.execute(
            "SELECT DISTINCT json_extract(create_params,'$.model_id') "
            "FROM task_instances WHERE create_params IS NOT NULL "
            "AND json_extract(create_params,'$.model_id') IS NOT NULL ORDER BY 1")]
    return {"owners": owners, "harnesses": harnesses, "models": models}


def _parse_day(s: str, name: str) -> date:
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"{name} 日期格式应为 YYYY-MM-DD，收到 {s!r}")


def _bucket_row(r: dict) -> dict:
    """把一行聚合结果转成桶的字典（不含 key 字段）。"""
    tasks = int(r.get("tasks") or 0)
    ok = int(r.get("ok") or 0)
    env = int(r.get("env") or 0)
    zt = int(r.get("zerotool") or 0)
    fast = env + zt
    return {
        "tasks": tasks, "ok": ok,
        "ok_rate": _pct(ok, tasks),
        "eff_rate": _pct(ok, tasks - fast),
        "env": env, "zerotool": zt, "fastfail": fast,
        "graded": int(r.get("graded") or 0),
        "high": int(r.get("high") or 0),
        "l3": int(r.get("l3") or 0),
    }


def _summarize(daily: list[dict], hourly: list[dict]) -> dict:
    rows = daily if daily else hourly
    tot = sum(d["tasks"] for d in rows)
    ok_sum = sum(d["ok"] for d in rows)
    env_sum = sum(d["env"] for d in rows)
    zt_sum = sum(d["zerotool"] for d in rows)
    fast_sum = env_sum + zt_sum
    return {
        "tasks": tot, "ok": ok_sum,
        "ok_rate": _pct(ok_sum, tot),
        "eff_rate": _pct(ok_sum, tot - fast_sum),
        "env": env_sum, "zerotool": zt_sum, "fastfail": fast_sum,
        "fastfail_pct": _pct(fast_sum, tot),
        "graded": sum(d["graded"] for d in rows),
        "high": sum(d["high"] for d in rows),
        "l3": sum(d["l3"] for d in rows),
    }


@router.get("/tasks/options", response_model=TaskStatsOptions)
async def get_task_stats_options(user: dict = Depends(require_operator)):
    """任务统计页的筛选下拉选项。缓存 300s。"""
    now_ts = time.time()
    cached = _options_cache["data"]
    if cached is not None and now_ts - _options_cache["ts"] < _OPTIONS_TTL:
        return TaskStatsOptions(**cached)
    data = await async_execute(_task_options)
    _options_cache.update(ts=now_ts, data=data)
    return TaskStatsOptions(**data)


@router.get("/tasks", response_model=TaskStatsResponse)
async def get_task_stats(
    start: str | None = Query(None, description="开始日期 YYYY-MM-DD（含）"),
    end: str | None = Query(None, description="结束日期 YYYY-MM-DD（含）"),
    owner: str | None = Query(None, description="负责人（created_by）"),
    harness: str | None = Query(None, description="Harness 类型"),
    model: str | None = Query(None, description="模型 ID"),
    user: dict = Depends(require_operator),
):
    """按天/按小时的任务统计：任务数、成功率、快速失败、L2+L3/L3 轨迹产出。

    缺省为最近 14 天（含今天）；时间跨度上限 90 天。
    start == end 时按小时分桶（单日视图）；否则按天。
    结果按 (start, end, 筛选, 粒度) 缓存 60s；小实例黑名单缓存 300s。
    """
    today = date.today()
    end_d = _parse_day(end, "end") if end else today
    start_d = (_parse_day(start, "start") if start
               else end_d - timedelta(days=TASK_STATS_DEFAULT_DAYS - 1))
    if start_d > end_d:
        raise HTTPException(status_code=400, detail="start 不能晚于 end")
    span = (end_d - start_d).days + 1
    if span > TASK_STATS_MAX_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"时间跨度不能超过 {TASK_STATS_MAX_DAYS} 天（当前 {span} 天）")

    granularity = "hour" if start_d == end_d else "day"
    key = (start_d.isoformat(), end_d.isoformat(), granularity,
           owner or "", harness or "", model or "")
    now_ts = time.time()
    hit = _task_stats_cache.get(key)
    if hit and now_ts - hit[0] < _TASK_STATS_TTL:
        return TaskStatsResponse(**hit[1])

    small_json = await _small_json_cached()

    start_s = start_d.isoformat()
    end_excl = (end_d + timedelta(days=1)).isoformat()

    rows = await async_execute(
        _task_stats_rows, start_s, end_excl, small_json, granularity,
        owner, harness, model)
    by_key = {r["k"]: r for r in rows}

    daily: list[dict] = []
    hourly: list[dict] = []
    if granularity == "day":
        cur = start_d
        while cur <= end_d:
            ds = cur.isoformat()
            b = _bucket_row(by_key.get(ds) or {})
            b["date"] = ds
            daily.append(b)
            cur += timedelta(days=1)
    else:
        for h in range(24):
            k = f"{start_s} {h:02d}"
            b = _bucket_row(by_key.get(k) or {})
            b["hour"] = h
            b["label"] = f"{h:02d}:00"
            hourly.append(b)

    summary = _summarize(daily, hourly)

    # 单日视图：较昨日（同筛选条件下前一天的全量成功率）
    if granularity == "hour":
        prev_start = (start_d - timedelta(days=1)).isoformat()
        prev_end = start_s
        prev_rows = await async_execute(
            _task_stats_rows, prev_start, prev_end, small_json, "day",
            owner, harness, model)
        prev = prev_rows[0] if prev_rows else {}
        prev_tasks = int(prev.get("tasks") or 0)
        prev_ok = int(prev.get("ok") or 0)
        prev_rate = _pct(prev_ok, prev_tasks)
        summary["prev_ok_rate"] = prev_rate
        summary["ok_rate_delta"] = (
            round(summary["ok_rate"] - prev_rate, 1)
            if (summary["ok_rate"] is not None and prev_rate is not None) else None)

    # 失败原因分布 & 负责人聚合（单日视图展示；多日视图也可用）
    fail_rows = await async_execute(
        _task_failures, start_s, end_excl, small_json, owner, harness, model)
    from .instances import _ERROR_CODE_DESC
    fail_total = sum(int(r["n"]) for r in fail_rows) or 1
    failures = [{
        "code": r["code"],
        "desc": _ERROR_CODE_DESC.get(r["code"], ""),
        "count": int(r["n"]),
        "pct": round(100.0 * int(r["n"]) / fail_total, 1),
    } for r in fail_rows]

    owner_rows = await async_execute(
        _task_owners, start_s, end_excl, small_json, owner, harness, model)
    owners = []
    for r in owner_rows:
        tasks = int(r.get("tasks") or 0)
        ok = int(r.get("ok") or 0)
        owners.append({
            "owner": r["owner"], "tasks": tasks, "ok": ok,
            "ok_rate": _pct(ok, tasks),
            "high": int(r.get("high") or 0),
            "l3": int(r.get("l3") or 0),
        })
    summary["active_owners"] = len(owners)

    payload = {
        "start": start_s, "end": end_d.isoformat(),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "min_instance_tasks": MIN_INSTANCE_TASKS,
        "granularity": granularity,
        "daily": daily, "hourly": hourly,
        "failures": failures, "owners": owners,
        "summary": summary,
    }
    _task_stats_cache[key] = (now_ts, payload)
    if len(_task_stats_cache) > 64:
        for k in [k for k, v in _task_stats_cache.items()
                  if now_ts - v[0] >= _TASK_STATS_TTL]:
            _task_stats_cache.pop(k, None)
    return TaskStatsResponse(**payload)
