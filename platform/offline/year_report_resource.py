# -*- coding: utf-8 -*-
"""年终汇报补充统计：任务时长分布 + 按天资源投入（核/内存/并发）。

接 year_report_stats.py，输出两组新数据并入同一份 JSON：
  duration —— 任务时长分布与长程任务占比
  daily    —— 按天的 CPU/内存/沙箱数峰值，以及平台期与峰值识别

**复用平台既有口径，不自己发明**：
  - 单沙箱规格解析用 api.routers.instances._sandbox_resources
    （覆盖 100% 实例，含 windows 16核/32Gi；手写正则会漏掉这类）
  - 资源曲线重建用 api.services.stats.reconstruct_trend
    （扫描线 + 每桶取峰值，已处理「终态缺 stopped_at」「运行中无结束事件」等脏数据）
  - 占用口径同看板：单实例占用 = concurrent_num × 单沙箱资源，status ∈ running/preparing

时长口径（库里没有单任务起止时间，只能估算，报告中必须标注为估算）：
  单任务耗时 ≈ 实例运行时长 ÷ (任务数 ÷ 并发数)
  即「实例跑完用了多久」摊到「每一轮并发」上。只对任务数 ≥ MIN_TASKS 的实例计算，
  样本太小的实例这个比值噪声极大。
另给一组**不依赖估算**的真实分布：task_traj_records.tool_calls 分档
（工具调用次数越多 = 交互轮次越长，与 Lx 门槛同源：L1 要求 tool_calls>=3）。
"""
from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timedelta

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

# 只做比值估算的最小任务数：低于这个数，「实例时长÷任务数」噪声太大
MIN_TASKS = 50
# 单任务耗时分档（分钟）
DUR_BANDS = [(5, "<5 分钟"), (15, "5-15 分钟"), (30, "15-30 分钟"),
             (60, "30-60 分钟"), (180, "1-3 小时"), (float("inf"), ">3 小时")]
# 「长程任务」判定：单任务估算耗时 ≥ 此值
LONG_MIN = 60
# 工具调用分档
TC_BANDS = [(3, "≤3 次"), (10, "4-10 次"), (30, "11-30 次"),
            (100, "31-100 次"), (float("inf"), ">100 次")]
# 长程（按工具调用）：> 此值
LONG_TC = 30
# 月度长程结论的可信门槛：样本实例须占当月实例的比例、以及最少长程轨迹数。
# 仅看轨迹覆盖率不够——覆盖率可能很高却只来自少数几个实例（实测 2026-07 仅 4 个实例）。
MIN_INST_PCT = 30.0
MIN_LONG_N = 10000
# 有效实例门槛（与 year_report_stats.py 一致）：任务数低于此值视为调试/试跑
MIN_INSTANCE_TASKS = 10
_VI = "tr.instance_id IN (SELECT instance_id FROM valid_inst)"
_VIT = "ttr.instance_id IN (SELECT instance_id FROM valid_inst)"
_VII = "ti.id IN (SELECT instance_id FROM valid_inst)"
# 平台期识别：日峰值落在 [max×LO, max×HI] 区间内视为高位平台期
PLATEAU_LO, PLATEAU_HI = 0.55, 0.95
# 平台期最少持续天数
PLATEAU_MIN_DAYS = 3


def _band(v, bands):
    for edge, name in bands:
        if v < edge:
            return name
    return bands[-1][1]


def stat_duration(conn) -> dict:
    """任务时长分布与长程占比（估算 + 工具调用真实分布两套）。"""
    rows = conn.execute(f"""
        SELECT ti.id,
               (julianday(ti.stopped_at)-julianday(ti.started_at))*24*60 AS inst_min,
               ti.concurrent_num AS conc,
               COUNT(tr.id) AS tasks,
               SUM(tr.status='任务成功') AS ok
        FROM task_instances ti JOIN td.task_records tr ON tr.instance_id = ti.id
        WHERE ti.started_at IS NOT NULL AND ti.stopped_at IS NOT NULL
          AND ti.stopped_at > ti.started_at AND {_VII}
        GROUP BY ti.id HAVING COUNT(tr.id) >= {MIN_TASKS}""").fetchall()

    buckets, long_tasks, all_tasks, vals = {}, 0, 0, []
    for r in rows:
        conc = max(r["conc"] or 1, 1)
        rounds = r["tasks"] / conc          # 这个实例大致跑了多少轮并发
        if rounds <= 0:
            continue
        mins = r["inst_min"] / rounds
        vals.append((mins, r["tasks"]))
        b = _band(mins, DUR_BANDS)
        d = buckets.setdefault(b, {"instances": 0, "tasks": 0})
        d["instances"] += 1
        d["tasks"] += r["tasks"]
        all_tasks += r["tasks"]
        if mins >= LONG_MIN:
            long_tasks += r["tasks"]

    vals.sort()
    def pctile(q):
        if not vals:
            return None
        return round(vals[min(int(q * len(vals)), len(vals) - 1)][0], 1)

    # 不依赖估算的真实分布：工具调用次数
    tc_rows = conn.execute(f"""
        SELECT tool_calls tc, COUNT(*) n FROM td.task_traj_records ttr
        WHERE tool_calls IS NOT NULL AND {_VIT} GROUP BY tool_calls""").fetchall()
    tc_buckets, tc_total, tc_long = {}, 0, 0
    for r in tc_rows:
        b = _band(r["tc"], TC_BANDS)
        tc_buckets[b] = tc_buckets.get(b, 0) + r["n"]
        tc_total += r["n"]
        if r["tc"] > LONG_TC:
            tc_long += r["n"]

    return {
        "bands": [{"band": n, **buckets.get(n, {"instances": 0, "tasks": 0})}
                  for _, n in DUR_BANDS],
        "sample_instances": len(vals),
        "sample_tasks": all_tasks,
        "long_tasks": long_tasks,
        "long_pct": round(100.0 * long_tasks / all_tasks, 1) if all_tasks else 0,
        "long_threshold_min": LONG_MIN,
        "p50": pctile(0.5), "p90": pctile(0.9), "p99": pctile(0.99),
        "tc_bands": [{"band": n, "trajs": tc_buckets.get(n, 0),
                      "pct": round(100.0 * tc_buckets.get(n, 0) / tc_total, 1) if tc_total else 0}
                     for _, n in TC_BANDS],
        "tc_total": tc_total,
        "tc_long": tc_long,
        "tc_long_pct": round(100.0 * tc_long / tc_total, 1) if tc_total else 0,
        "tc_long_threshold": LONG_TC,
    }


def stat_daily(conn) -> dict:
    """按天资源投入：复用平台 reconstruct_trend，逐日取峰值。"""
    from api.routers.instances import _sandbox_resources
    from api.services import stats as stats_service

    rows = conn.execute(
        "SELECT id, status, started_at, stopped_at, prepare_started_at, "
        "       concurrent_num, config_snapshot, create_params "
        "FROM task_instances ti "
        f"WHERE (started_at IS NOT NULL OR prepare_started_at IS NOT NULL) AND {_VII}").fetchall()
    enriched = []
    for r in rows:
        d = dict(r)
        d.update(_sandbox_resources(d))
        enriched.append(d)

    ts = [stats_service.parse_ts(r.get("started_at")) or
          stats_service.parse_ts(r.get("prepare_started_at")) for r in enriched]
    ts = [t for t in ts if t]
    if not ts:
        return {"days": [], "peak": None, "plateaus": []}
    start = min(ts)
    end = max([stats_service.parse_ts(r.get("stopped_at")) or 0 for r in enriched] + [max(ts)])
    end = max(end, max(ts))

    # 以天为桶，逐日取当天峰值（reconstruct_trend 的每桶取峰值语义正合用）
    points = stats_service.reconstruct_trend(enriched, start, end, 86400)
    days = [{
        "date": str(p.get("ts", ""))[:10],
        "cpu": round(p.get("used_cpu") or 0, 1),
        "mem": round(p.get("used_memory_gb") or 0, 1),
        "pods": int(p.get("pods") or 0),
        "running": int(p.get("running") or 0),
    } for p in points]
    days = [d for d in days if d["cpu"] or d["pods"]]

    peak = max(days, key=lambda d: d["cpu"]) if days else None
    # 平台期：日峰值 CPU 落在 [max×LO, max×HI] 且连续 ≥ PLATEAU_MIN_DAYS 天
    plateaus = []
    if peak:
        lo, hi = peak["cpu"] * PLATEAU_LO, peak["cpu"] * PLATEAU_HI
        run = []
        for d in days:
            if lo <= d["cpu"] <= hi:
                run.append(d)
            else:
                if len(run) >= PLATEAU_MIN_DAYS:
                    plateaus.append(run)
                run = []
        if len(run) >= PLATEAU_MIN_DAYS:
            plateaus.append(run)
    plateau_out = [{
        "start": g[0]["date"], "end": g[-1]["date"], "days": len(g),
        "avg_cpu": round(sum(x["cpu"] for x in g) / len(g), 1),
        "avg_mem": round(sum(x["mem"] for x in g) / len(g), 1),
        "avg_pods": int(sum(x["pods"] for x in g) / len(g)),
    } for g in plateaus]

    # 月度均值：给汇报一个「稳态投入」的说法
    by_month = {}
    for d in days:
        m = d["date"][:7]
        by_month.setdefault(m, []).append(d)
    monthly = [{
        "m": m,
        "days": len(v),
        "avg_cpu": round(sum(x["cpu"] for x in v) / len(v), 1),
        "max_cpu": round(max(x["cpu"] for x in v), 1),
        "avg_mem": round(sum(x["mem"] for x in v) / len(v), 1),
        "max_mem": round(max(x["mem"] for x in v), 1),
        "avg_pods": int(sum(x["pods"] for x in v) / len(v)),
        "max_pods": max(x["pods"] for x in v),
    } for m, v in sorted(by_month.items())]

    # 集群容量：用于判断「申请量是否超过物理上限」。
    # 注意 concurrent_num 是实例**配置**的并发，不是实际被调度到的数量，
    # 所以申请量可以超过集群容量 —— 超出的部分正是排队/环境创建失败(C003)的来源。
    try:
        from api.routers import resource_pools
        pools = resource_pools.load_pools()
        cap = {
            "total_cpu": sum(p.get("total_cpu", 0) for p in pools.values()
                             if isinstance(p, dict) and p.get("configured")),
            "total_memory_gb": sum(p.get("total_memory_gb", 0) for p in pools.values()
                                   if isinstance(p, dict) and p.get("configured")),
            "max_sandboxes": sum(p.get("max_sandboxes", 0) for p in pools.values()
                                 if isinstance(p, dict) and p.get("configured")),
        }
    except Exception:
        cap = {}
    over = [d for d in days if cap.get("total_cpu") and d["cpu"] > cap["total_cpu"]]

    return {"days": days, "peak": peak, "plateaus": plateau_out, "monthly": monthly,
            "plateau_band": [PLATEAU_LO, PLATEAU_HI],
            "capacity": cap, "over_days": over,
            "peak_util": (round(100.0 * peak["cpu"] / cap["total_cpu"], 1)
                          if peak and cap.get("total_cpu") else None)}


# 「快速失败」第一类：任务还没开始执行就失败（环境/网关/下载/配置）。
# 取自 prepare_config.ERROR_CATALOG，都是 compute_level 之前就终止的阶段：
#   C003 环境创建 / S001-S002 网关启动 / S005-S007 资源下载 / C001,C004,C005 配置
#   / S003 镜像配错 / S004 端口更新
# 这些失败里 agent 一次模型调用都没发生，算进成功率分母会低估模型本身的能力。
PRE_EXEC_CODES = ("C003", "S001", "S002", "S005", "S006", "S007",
                  "C001", "C004", "C005", "S003", "S004")
_SQL_PRE = ",".join(f"'{c}'" for c in PRE_EXEC_CODES)


def stat_fastfail(conn) -> dict:
    """快速失败剔除后的成功率（三档口径）。

    raw      = 全量口径（status='任务成功'）
    ex_env   = 去掉「执行前失败」（PRE_EXEC_CODES，沙箱/网关/下载/配置）
    ex_both  = 再去掉「零工具调用失败」= 有轨迹记录但 tool_calls=0 且失败
               （典型是首次 API 调用就失败，agent 没能发出任何一次工具调用）

    零工具调用只在**有轨迹记录**时才判定：无轨迹记录的任务里有 254 万条是成功的
    （产物采集滞后），不能当作「没执行」。
    """
    rows = conn.execute(f"""
        WITH base AS (
          SELECT substr(ti.created_at,1,7) AS m, tr.status AS s, tr.error_code AS c,
                 CASE WHEN ttr.config_name IS NOT NULL
                       AND COALESCE(ttr.tool_calls,0)=0 THEN 1 ELSE 0 END AS zt
          FROM td.task_records tr
          JOIN task_instances ti ON ti.id = tr.instance_id
          LEFT JOIN td.task_traj_records ttr
                 ON ttr.instance_id = tr.instance_id AND ttr.config_name = tr.config_name
          WHERE {_VI}
        )
        SELECT m, COUNT(*) tot, SUM(s='任务成功') ok,
               SUM(c IN ({_SQL_PRE})) env,
               SUM(s='任务异常' AND zt=1 AND COALESCE(c,'') NOT IN ({_SQL_PRE})) zerotool
        FROM base GROUP BY m ORDER BY m""").fetchall()
    out = []
    for r in rows:
        tot, ok, env, zt = r["tot"], r["ok"], r["env"], r["zerotool"]
        out.append({
            "m": r["m"], "tot": tot, "ok": ok, "env": env, "zerotool": zt,
            "fastfail": env + zt,
            "fastfail_pct": round(100.0 * (env + zt) / tot, 1) if tot else 0,
            "raw": round(100.0 * ok / tot, 1) if tot else 0,
            "ex_env": round(100.0 * ok / (tot - env), 1) if tot - env else None,
            "ex_both": round(100.0 * ok / (tot - env - zt), 1) if tot - env - zt > 0 else None,
        })
    # 各错误码的执行前失败明细
    detail = conn.execute(f"""
        SELECT error_code c, COUNT(*) n FROM td.task_records tr
        WHERE error_code IN ({_SQL_PRE}) AND {_VI} GROUP BY 1 ORDER BY 2 DESC""").fetchall()
    # 零工具调用在各任务侧错误码上的占比
    zt_detail = conn.execute(f"""
        SELECT tr.error_code c, COUNT(*) n,
               SUM(ttr.config_name IS NOT NULL AND COALESCE(ttr.tool_calls,0)=0) zero
        FROM td.task_records tr
        LEFT JOIN td.task_traj_records ttr
               ON ttr.instance_id = tr.instance_id AND ttr.config_name = tr.config_name
        WHERE tr.status='任务异常' AND tr.error_code IS NOT NULL AND {_VI}
        GROUP BY 1 HAVING n >= 50000 ORDER BY zero DESC""").fetchall()
    return {
        "monthly": out,
        "pre_exec_codes": list(PRE_EXEC_CODES),
        "by_code": [{"code": r["c"], "n": r["n"]} for r in detail],
        "zero_tool_by_code": [
            {"code": r["c"], "n": r["n"], "zero": r["zero"],
             "pct": round(100.0 * r["zero"] / r["n"], 1) if r["n"] else 0}
            for r in zt_detail],
    }


def stat_long_trend(conn) -> dict:
    """长程任务按月变化（用 tool_calls，真实值）。

    ⚠ 必须同时给出覆盖率：tool_calls 的回填依赖产物采集，各月覆盖率差异极大
    （实测 11 月仅 8%，10 月 69%）。覆盖率低的月份样本不代表全月，不能直接比趋势。
    """
    rows = conn.execute(f"""
        SELECT substr(ti.created_at,1,7) m,
               COUNT(*) traj_rows,
               SUM(ttr.tool_calls IS NOT NULL) has_tc,
               SUM(ttr.tool_calls > {LONG_TC}) long_n,
               SUM(ttr.tool_calls > 100) vlong_n,
               AVG(ttr.tool_calls) avg_tc
        FROM td.task_traj_records ttr
        JOIN task_instances ti ON ti.id = ttr.instance_id
        WHERE {_VIT}
        GROUP BY 1 ORDER BY 1""").fetchall()
    out = []
    for r in rows:
        has = r["has_tc"] or 0
        out.append({
            "m": r["m"], "traj_rows": r["traj_rows"], "has_tc": has,
            "coverage": round(100.0 * has / r["traj_rows"], 1) if r["traj_rows"] else 0,
            "long_n": r["long_n"] or 0,
            "long_pct": round(100.0 * (r["long_n"] or 0) / has, 1) if has else None,
            "vlong_n": r["vlong_n"] or 0,
            "vlong_pct": round(100.0 * (r["vlong_n"] or 0) / has, 1) if has else None,
            "avg_tc": round(r["avg_tc"], 1) if r["avg_tc"] is not None else None,
        })
    return {"monthly": out, "threshold": LONG_TC, "min_coverage": 20}


def stat_long_quality(conn) -> dict:
    """长程任务的成功率与质量（本节回答「长程任务做得怎么样」）。

    两个指标分开看，结论相反，必须同时给：
      - 成功率（status='任务成功'）：二值判定，只问「跑完没有」
      - 质量（L2+L3 占已分级 / 平均 completion）：问「做得好不好」

    ⚠ 聚合口径下长程成功率反而更高，这是 **Simpson 悖论**：长程任务更多集中在
    claude-code 这种本身成功率高的 harness 上。所以必须给出按 harness 分层的结果
    —— 在最大的 openclaw 内部，长程成功率其实是更低的。
    """
    bands = conn.execute(f"""
        SELECT CASE WHEN ttr.tool_calls<=3 THEN '≤3 次'
                    WHEN ttr.tool_calls<=10 THEN '4-10 次'
                    WHEN ttr.tool_calls<=30 THEN '11-30 次'
                    WHEN ttr.tool_calls<=100 THEN '31-100 次'
                    ELSE '>100 次' END band,
               MIN(ttr.tool_calls) lo,
               COUNT(*) n,
               SUM(tr.status='任务成功') ok,
               SUM(tr.traj_level IN ('L0','L1','L1.5','L2','L3')) graded,
               SUM(tr.traj_level IN ('L2','L3')) hi,
               SUM(tr.traj_level='L3') l3,
               AVG(ttr.completion) avg_comp
        FROM td.task_traj_records ttr
        JOIN td.task_records tr ON tr.instance_id=ttr.instance_id
                               AND tr.config_name=ttr.config_name
        WHERE ttr.tool_calls IS NOT NULL AND {_VIT}
        GROUP BY band ORDER BY lo""").fetchall()
    band_out = [{
        "band": r["band"], "n": r["n"], "ok": r["ok"],
        "ok_rate": round(100.0 * r["ok"] / r["n"], 1) if r["n"] else None,
        "hi_rate": round(100.0 * r["hi"] / r["graded"], 1) if r["graded"] else None,
        "l3_rate": round(100.0 * r["l3"] / r["graded"], 1) if r["graded"] else None,
        "avg_comp": round(r["avg_comp"], 3) if r["avg_comp"] is not None else None,
    } for r in bands]

    monthly = conn.execute(f"""
        SELECT substr(ti.created_at,1,7) m,
               SUM(ttr.tool_calls>{LONG_TC}) long_n,
               SUM(ttr.tool_calls<={LONG_TC}) short_n,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls>{LONG_TC}
                     AND tr.status='任务成功' THEN 1 END)
                     /NULLIF(SUM(ttr.tool_calls>{LONG_TC}),0),1) long_ok,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls<={LONG_TC}
                     AND tr.status='任务成功' THEN 1 END)
                     /NULLIF(SUM(ttr.tool_calls<={LONG_TC}),0),1) short_ok,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls>{LONG_TC}
                     AND tr.traj_level IN ('L2','L3') THEN 1 END)
                     /NULLIF(SUM(CASE WHEN ttr.tool_calls>{LONG_TC}
                     AND tr.traj_level IN ('L0','L1','L1.5','L2','L3') THEN 1 END),0),1) long_hi,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls<={LONG_TC}
                     AND tr.traj_level IN ('L2','L3') THEN 1 END)
                     /NULLIF(SUM(CASE WHEN ttr.tool_calls<={LONG_TC}
                     AND tr.traj_level IN ('L0','L1','L1.5','L2','L3') THEN 1 END),0),1) short_hi
        FROM td.task_traj_records ttr
        JOIN td.task_records tr ON tr.instance_id=ttr.instance_id
                               AND tr.config_name=ttr.config_name
        JOIN task_instances ti ON ti.id=ttr.instance_id
        WHERE ttr.tool_calls IS NOT NULL AND {_VIT}
        GROUP BY 1 ORDER BY 1""").fetchall()

    by_harness = conn.execute(f"""
        SELECT COALESCE(json_extract(ti.create_params,'$.harness_type'),'(未知)') h,
               SUM(ttr.tool_calls>{LONG_TC}) long_n,
               SUM(ttr.tool_calls<={LONG_TC}) short_n,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls>{LONG_TC}
                     AND tr.status='任务成功' THEN 1 END)
                     /NULLIF(SUM(ttr.tool_calls>{LONG_TC}),0),1) long_ok,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls<={LONG_TC}
                     AND tr.status='任务成功' THEN 1 END)
                     /NULLIF(SUM(ttr.tool_calls<={LONG_TC}),0),1) short_ok,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls>{LONG_TC}
                     AND tr.traj_level IN ('L2','L3') THEN 1 END)
                     /NULLIF(SUM(CASE WHEN ttr.tool_calls>{LONG_TC}
                     AND tr.traj_level IN ('L0','L1','L1.5','L2','L3') THEN 1 END),0),1) long_hi,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls<={LONG_TC}
                     AND tr.traj_level IN ('L2','L3') THEN 1 END)
                     /NULLIF(SUM(CASE WHEN ttr.tool_calls<={LONG_TC}
                     AND tr.traj_level IN ('L0','L1','L1.5','L2','L3') THEN 1 END),0),1) short_hi
        FROM td.task_traj_records ttr
        JOIN td.task_records tr ON tr.instance_id=ttr.instance_id
                               AND tr.config_name=ttr.config_name
        JOIN task_instances ti ON ti.id=ttr.instance_id
        WHERE ttr.tool_calls IS NOT NULL AND {_VIT}
        GROUP BY 1 HAVING long_n >= 20000 ORDER BY long_n DESC""").fetchall()

    # harness × 月：同一 harness 内部跨月比较，排除 harness 构成变化的干扰。
    # 只保留长程样本够大的格子，避免小样本噪声。
    by_harness_month = conn.execute(f"""
        SELECT COALESCE(json_extract(ti.create_params,'$.harness_type'),'(未知)') h,
               substr(ti.created_at,1,7) m,
               SUM(ttr.tool_calls>{LONG_TC}) long_n,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls>{LONG_TC}
                     AND tr.status='任务成功' THEN 1 END)
                     /NULLIF(SUM(ttr.tool_calls>{LONG_TC}),0),1) long_ok,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls<={LONG_TC}
                     AND tr.status='任务成功' THEN 1 END)
                     /NULLIF(SUM(ttr.tool_calls<={LONG_TC}),0),1) short_ok,
               ROUND(100.0*SUM(CASE WHEN ttr.tool_calls>{LONG_TC}
                     AND tr.traj_level='L3' THEN 1 END)
                     /NULLIF(SUM(CASE WHEN ttr.tool_calls>{LONG_TC}
                     AND tr.traj_level IN ('L0','L1','L1.5','L2','L3') THEN 1 END),0),1) long_l3
        FROM td.task_traj_records ttr
        JOIN td.task_records tr ON tr.instance_id=ttr.instance_id
                               AND tr.config_name=ttr.config_name
        JOIN task_instances ti ON ti.id=ttr.instance_id
        WHERE ttr.tool_calls IS NOT NULL AND {_VIT}
        GROUP BY 1,2 HAVING long_n >= {MIN_LONG_N} ORDER BY 2, long_n DESC""").fetchall()

    # 覆盖偏倚检查：样本来自多少个**实例**（task_instances，即平台上创建的一次批量跑），
    # 而不是多少条任务。轨迹覆盖率高不等于样本有代表性——若只来自少数几个实例，
    # 整月数字其实是那几个实例的性质（实测 2026-07 仅 4 个实例、2026-11 仅 46 个）。
    #
    # 分母用「当月实际跑出过任务的实例」而不是「当月创建的全部实例」：
    # created 但从未执行的实例（11 月有 163 个）不该拉低覆盖率分母。
    bias = conn.execute("""
        SELECT substr(ti.created_at,1,7) m,
               COUNT(DISTINCT ttr.instance_id) inst_with_tc
        FROM td.task_traj_records ttr
        JOIN task_instances ti ON ti.id = ttr.instance_id
        WHERE ttr.tool_calls IS NOT NULL GROUP BY 1""").fetchall()
    ran = dict(conn.execute("""
        SELECT substr(ti.created_at,1,7) m, COUNT(DISTINCT ti.id) n
        FROM task_instances ti
        WHERE EXISTS(SELECT 1 FROM td.task_records tr WHERE tr.instance_id = ti.id)
        GROUP BY 1""").fetchall())
    bias_map = {r["m"]: {"inst_with_tc": r["inst_with_tc"],
                         "inst_all": ran.get(r["m"], 0),
                         "inst_pct": round(100.0 * r["inst_with_tc"] / ran[r["m"]], 1)
                         if ran.get(r["m"]) else None}
                for r in bias}

    out_m = []
    for r in monthly:
        row = dict(r)
        row.update(bias_map.get(r["m"], {}))
        # 月度可信 = 轨迹覆盖率达标 **且** 样本实例占当月实例的比例达标
        row["reliable"] = bool(
            (row.get("inst_pct") or 0) >= MIN_INST_PCT and (row["long_n"] or 0) >= MIN_LONG_N)
        out_m.append(row)

    return {
        "bands": band_out,
        "monthly": out_m,
        "by_harness": [dict(r) for r in by_harness],
        "by_harness_month": [dict(r) for r in by_harness_month],
        "threshold": LONG_TC,
        "min_inst_pct": MIN_INST_PCT,
        "min_long_n": MIN_LONG_N,
    }


def stat_funnel(conn) -> dict:
    """全年「生产结果与质量分层」漏斗 —— 汇报主图的数据源。

    两套并列，都以 task_records 为准（成功 = status='任务成功'）：
      全量口径 ：任务总量 → 成功 → L2+L3 → L3
      有效口径 ：扣掉快速失败后的「有效执行任务」→ 成功 → L2+L3 → L3

    快速失败同 stat_fastfail：执行前失败（PRE_EXEC_CODES）+ 零工具调用失败。
    这两类任务没真正跑起来，放进分母会压低成功率；但它们**不从产物分子里扣**
    —— L2/L3 本来就只可能出自跑起来的任务。
    """
    r = conn.execute(f"""
        WITH base AS (
          SELECT tr.status s, tr.error_code c, tr.traj_level lv,
                 CASE WHEN ttr.config_name IS NOT NULL
                       AND COALESCE(ttr.tool_calls,0)=0 THEN 1 ELSE 0 END zt
          FROM td.task_records tr
          LEFT JOIN td.task_traj_records ttr
                 ON ttr.instance_id = tr.instance_id AND ttr.config_name = tr.config_name
          WHERE {_VI}
        )
        SELECT COUNT(*) tot,
               SUM(s='任务成功') ok,
               SUM(c IN ({_SQL_PRE})) env,
               SUM(s='任务异常' AND zt=1 AND COALESCE(c,'') NOT IN ({_SQL_PRE})) zerotool,
               SUM(lv IN ('L0','L1','L1.5','L2','L3')) graded,
               SUM(lv IN ('L2','L3')) hi,
               SUM(lv='L3') l3
        FROM base""").fetchone()
    tot, ok = r["tot"], r["ok"]
    env, zt = r["env"], r["zerotool"]
    fast = env + zt
    eff = tot - fast                      # 有效执行任务
    return {
        "total": tot, "ok": ok, "env": env, "zerotool": zt, "fastfail": fast,
        "effective": eff,
        "graded": r["graded"], "hi": r["hi"], "l3": r["l3"],
        "ok_rate": round(100.0 * ok / tot, 1) if tot else 0,
        "ok_rate_eff": round(100.0 * ok / eff, 1) if eff else 0,
        "fastfail_pct": round(100.0 * fast / tot, 1) if tot else 0,
        "hi_pct": round(100.0 * r["hi"] / tot, 1) if tot else 0,
        "l3_pct": round(100.0 * r["l3"] / tot, 1) if tot else 0,
        "hi_pct_eff": round(100.0 * r["hi"] / eff, 1) if eff else 0,
        "l3_pct_eff": round(100.0 * r["l3"] / eff, 1) if eff else 0,
        "hi_of_graded": round(100.0 * r["hi"] / r["graded"], 1) if r["graded"] else 0,
        "l3_of_graded": round(100.0 * r["l3"] / r["graded"], 1) if r["graded"] else 0,
    }


def main() -> None:
    import argparse, json
    ap = argparse.ArgumentParser(description="任务时长分布 + 按天资源投入")
    ap.add_argument("--platform-db", default=os.path.join(PLATFORM_DIR, "platform.db"))
    ap.add_argument("--task-db", default=os.path.join(PLATFORM_DIR, "database", "task_data.db"))
    ap.add_argument("--merge-into", default=None, help="并入已有的 year_report JSON")
    a = ap.parse_args()

    conn = sqlite3.connect(f"file:{a.platform_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute(f"ATTACH DATABASE 'file:{a.task_db}?mode=ro' AS td")
    # 与 year_report_stats.py 相同的「有效实例」过滤，保证两份数据口径一致
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute(f"""CREATE TEMP TABLE valid_inst AS
        SELECT instance_id FROM td.task_records
        GROUP BY instance_id HAVING COUNT(*) >= {MIN_INSTANCE_TASKS}""")
    conn.execute("CREATE INDEX idx_valid_inst ON valid_inst(instance_id)")
    try:
        print("时长分布…", flush=True)
        dur = stat_duration(conn)
        print("按天资源…", flush=True)
        daily = stat_daily(conn)
        print("快速失败剔除…", flush=True)
        fastfail = stat_fastfail(conn)
        print("长程月度趋势…", flush=True)
        long_trend = stat_long_trend(conn)
        print("长程任务质量…", flush=True)
        long_quality = stat_long_quality(conn)
        print("成果漏斗…", flush=True)
        funnel = stat_funnel(conn)
    finally:
        conn.close()

    out = {"duration": dur, "daily": daily, "fastfail": fastfail,
           "long_trend": long_trend, "long_quality": long_quality, "funnel": funnel}
    if a.merge_into:
        with open(a.merge_into, encoding="utf-8") as f:
            base = json.load(f)
        base.update(out)
        with open(a.merge_into, "w", encoding="utf-8") as f:
            json.dump(base, f, ensure_ascii=False, indent=2)
        print(f"已并入：{a.merge_into}")
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2)[:3000])


if __name__ == "__main__":
    main()
