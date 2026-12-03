# -*- coding: utf-8 -*-
"""年终汇报统计（year_report_stats）：跨实例/跨月汇总任务产物、成功率与 Lx 分布。

平台 UI 只能按单实例看漏斗，没有跨实例的年度视图。本脚本联查 platform.db 与
task_data.db，产出一份自包含的离线 HTML 汇报（含配图与可排序明细表）。

用法:
  python offline/year_report_stats.py                      # 出 HTML
  python offline/year_report_stats.py --json               # 附带机器可读 JSON
  python offline/year_report_stats.py -o /tmp/report.html

口径（与平台详情页逐字对齐，不自创）:
  - 成功       = task_records.status = '任务成功'（'任务异常' 计失败）
  - Lx 档位    = traj_level IN ('L0','L1','L1.5','L2','L3')，顺序见 _TRAJ_LEVELS
  - unevaluated= traj_level IS NULL；failed = 'failed'；'none' 只计入 total
    （归桶规则照抄 api/services/task_export.py 的 collect_funnel_counts）
  - 时间轴     = task_instances.created_at
    ⚠️ 不用 task_records.finished_at：该列缺失约 37%，平台详情页的成功率时序图
    因此系统性漏掉三分之一任务。本脚本在「口径差异」一节量化该缺口。

两库均以 mode=ro 只读 URI 打开 —— 生产库（3.5GB + WAL 活跃写入），绝不可写。

口径正确性验证（已执行）：取 6 个已终结实例，把本脚本算出的 total/graded/L2+L3
与平台 collect_funnel_counts 的归桶逻辑逐字段比对，全部一致。
注意 running 实例会有快照漂移（统计期间仍在写入），校验时应排除。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 漏斗档位顺序：与 api/routers/batch_output.py 的 _TRAJ_LEVELS 必须一致。
_TRAJ_LEVELS = ["L0", "L1", "L1.5", "L2", "L3"]
# 可用高质量产物：completion>=0.5（L2）与 ==1.0（L3），见 src/offline_analysis.compute_level
_HIGH_LEVELS = ["L2", "L3"]

# 有效实例门槛：任务数低于此值的实例视为调试/试跑，不纳入统计。
MIN_INSTANCE_TASKS = 10
# 所有涉及实例/任务的查询都加这个条件，保证各节口径一致
_VI = "tr.instance_id IN (SELECT instance_id FROM valid_inst)"

_SQL_LEVELS = ",".join(f"'{lv}'" for lv in _TRAJ_LEVELS)

# 错误码释义（prepare_config.py ERROR_CATALOG 的子集，仅汇报要用到的）
ERROR_DESC = {
    "C003": "环境创建失败（容量压力）",
    "S008": "脚本执行失败",
    "S001": "网关启动失败",
    "T004": "AgentExecutionError",
    "T006": "API 调用失败",
    "T008": "HarnessError",
    "T009": "RuntimeError",
    "T010": "未归类 Traceback",
    "T002": "达到最大轮次",
    "T001": "【Task_Failed】",
}
CATEGORY_DESC = {
    "C": "客户端侧（环境/配置）",
    "S": "服务端/沙箱侧",
    "T": "任务业务侧",
    "X": "未归类",
}

_PREPARE_CONFIG = os.path.join(PLATFORM_DIR, os.pardir, "prepare_config.py")


def load_infra_codes(path: str = _PREPARE_CONFIG) -> list[str]:
    """从 prepare_config.ERROR_POLICY 取「非任务侧」错误码（retry/throttle/fail_fast）。

    用 ast 解析而不是 import：prepare_config 依赖 omegaconf/yaml，本脚本不想为此背依赖。
    这些码代表基础设施/配置问题（如 C003 容量不足、S001 网关启动失败），不反映
    Agent 本身的任务能力 —— 用于计算「扣除基础设施失败后的成功率」这一辅助口径。
    解析失败返回空表，报告里该辅助口径会显示为不可用，主口径不受影响。
    """
    import ast
    try:
        tree = ast.parse(open(path, encoding="utf-8").read())
    except (OSError, SyntaxError):
        return []
    names, policy = {}, None
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        tgt = node.targets[0] if isinstance(node, ast.Assign) else node.target
        if not isinstance(tgt, ast.Name):
            continue
        if tgt.id.startswith("POLICY_") and isinstance(node.value, ast.Constant):
            names[tgt.id] = node.value.value
        elif tgt.id == "ERROR_POLICY" and isinstance(node.value, ast.Dict):
            policy = node.value
    if policy is None:
        return []
    codes = []
    for k, v in zip(policy.keys, policy.values):
        if not (isinstance(k, ast.Constant) and isinstance(v, ast.Dict)):
            continue
        for kk, vv in zip(v.keys, v.values):
            if isinstance(kk, ast.Constant) and kk.value == "policy":
                p = names.get(vv.id) if isinstance(vv, ast.Name) else getattr(vv, "value", None)
                if p and p != "task_side":
                    codes.append(k.value)
    return sorted(codes)


INFRA_CODES = load_infra_codes()
_SQL_INFRA = ",".join(f"'{c}'" for c in INFRA_CODES) or "''"


def connect(platform_db: str, task_db: str) -> sqlite3.Connection:
    """只读打开 platform.db 并 ATTACH task_data.db，并建立「有效实例」临时表。

    有效实例 = 任务数 ≥ MIN_INSTANCE_TASKS 的实例。任务数个位数的实例绝大多数是
    调试/试跑（实测 640 个实例只有 2018 条任务，占全量 0.02%），计入会虚增实例数、
    污染按实例聚合的指标；对任务级成功率几乎无影响（59.37% → 59.37%）。
    """
    conn = sqlite3.connect(f"file:{platform_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute(f"ATTACH DATABASE 'file:{task_db}?mode=ro' AS td")
    # TEMP 表写在内存里，不碰只读的生产库
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute(f"""CREATE TEMP TABLE valid_inst AS
        SELECT instance_id FROM td.task_records
        GROUP BY instance_id HAVING COUNT(*) >= {MIN_INSTANCE_TASKS}""")
    conn.execute("CREATE INDEX idx_valid_inst ON valid_inst(instance_id)")
    return conn


def q(conn, sql: str, args=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def pct(num, den, nd=1):
    return round(100.0 * num / den, nd) if den else 0.0


# ---------------------------------------------------------------- 各统计分段

def stat_instances(conn) -> dict:
    """实例总览：总数、状态分布、声明任务总量。"""
    row = q(conn, "SELECT COUNT(*) n, SUM(total_tasks) total, "
                  "SUM(completed_tasks) done, SUM(failed_tasks) failed "
                  "FROM task_instances WHERE id IN (SELECT instance_id FROM valid_inst)")[0]
    status = q(conn, "SELECT status, COUNT(*) n FROM task_instances "
                     "WHERE id IN (SELECT instance_id FROM valid_inst) "
                     "GROUP BY 1 ORDER BY 2 DESC")
    return {"count": row["n"], "declared_tasks": row["total"] or 0,
            "declared_done": row["done"] or 0, "declared_failed": row["failed"] or 0,
            "by_status": status}


def stat_tasks(conn) -> dict:
    """任务总量与成功/异常二分类。"""
    row = q(conn, "SELECT COUNT(*) n, "
                  "SUM(status='任务成功') ok, SUM(status='任务异常') bad, "
                  "SUM(status IS NULL) nostatus "
                  f"FROM td.task_records tr WHERE {_VI}")[0]
    return {"total": row["n"], "ok": row["ok"] or 0, "bad": row["bad"] or 0,
            "no_status": row["nostatus"] or 0,
            "ok_rate": pct(row["ok"] or 0, row["n"])}


def stat_levels(conn) -> dict:
    """Lx 全量分布 + graded/unevaluated/failed 归桶（口径同 collect_funnel_counts）。"""
    rows = q(conn, f"SELECT traj_level lvl, COUNT(*) n FROM td.task_records tr WHERE {_VI} GROUP BY 1")
    buckets = {lv: 0 for lv in _TRAJ_LEVELS}
    graded = unevaluated = failed = other = total = 0
    for r in rows:
        lvl, n = r["lvl"], r["n"]
        total += n
        if lvl is None:
            unevaluated += n
        elif lvl == "failed":
            failed += n
        elif lvl in buckets:
            buckets[lvl] += n
            graded += n
        else:
            other += n           # 'none' 残差：只计入 total，不进任何桶
    high = sum(buckets[lv] for lv in _HIGH_LEVELS)
    return {"buckets": buckets, "graded": graded, "unevaluated": unevaluated,
            "failed": failed, "other": other, "total": total, "high": high,
            "high_rate_of_graded": pct(high, graded),
            "high_rate_of_total": pct(high, total)}


def stat_monthly(conn) -> list[dict]:
    """月度主表：以实例 created_at 为轴，覆盖全量任务。"""
    rows = q(conn, f"""
        SELECT substr(ti.created_at,1,7) m,
               COUNT(DISTINCT tr.instance_id) instances,
               COUNT(*) tasks,
               SUM(tr.status='任务成功') ok,
               SUM(tr.traj_level IN ({_SQL_LEVELS})) graded,
               SUM(tr.traj_level IN ('L2','L3')) high,
               SUM(tr.traj_level='L0') l0,
               SUM(tr.traj_level='L1') l1,
               SUM(tr.traj_level='L1.5') l15,
               SUM(tr.traj_level='L2') l2,
               SUM(tr.traj_level='L3') l3,
               SUM(tr.traj_level='failed') lvl_failed,
               SUM(tr.traj_level='none') lvl_none,
               SUM(tr.traj_level IS NULL) ungraded,
               SUM(tr.finished_at IS NULL) no_finished,
               SUM(tr.error_code='C003') c003,
               SUM(tr.status='任务异常' AND tr.error_category='C') err_c,
               SUM(tr.status='任务异常' AND tr.error_category='S') err_s,
               SUM(tr.status='任务异常' AND tr.error_category='T') err_t,
               SUM(tr.status='任务异常' AND tr.error_code IN ({_SQL_INFRA})) infra,
               ROUND(AVG(ti.concurrent_num),0) avg_conc
        FROM td.task_records tr JOIN task_instances ti ON ti.id=tr.instance_id
        WHERE {_VI}
        GROUP BY 1 ORDER BY 1""")
    for r in rows:
        r["ok_rate"] = pct(r["ok"], r["tasks"])
        r["high_rate"] = pct(r["high"], r["graded"])
        r["ungraded_pct"] = pct(r["ungraded"], r["tasks"])
        r["no_finished_pct"] = pct(r["no_finished"], r["tasks"])
        r["c003_pct"] = pct(r["c003"], r["tasks"], 2)
        r["infra_pct"] = pct(r["infra"], r["tasks"], 1)
        # 辅助口径：分母扣掉基础设施/配置类失败（ERROR_POLICY 非 task_side）
        r["ok_rate_ex_infra"] = (pct(r["ok"], r["tasks"] - r["infra"])
                                 if INFRA_CODES else None)
    return rows


def stat_top_failures(conn, per_month: int = 4) -> list[dict]:
    """每月失败量最大的 (harness, 错误码) 组合 —— 归因用，看下滑具体来自哪里。"""
    rows = q(conn, f"""
        SELECT substr(ti.created_at,1,7) m,
               COALESCE(json_extract(ti.create_params,'$.harness_type'),'(未知)') harness,
               COALESCE(tr.error_code,'(无码)') code, COUNT(*) n
        FROM td.task_records tr JOIN task_instances ti ON ti.id=tr.instance_id
        WHERE tr.status='任务异常' AND {_VI}
        GROUP BY 1,2,3 ORDER BY 1, n DESC""")
    out, seen = [], {}
    for r in rows:
        k = seen.get(r["m"], 0)
        if k < per_month:
            out.append(r)
            seen[r["m"]] = k + 1
    return out


def stat_caliber(conn, lv: dict) -> dict:
    """口径差异量化：三类不计入成功率的任务。lv = stat_levels 的结果（避免重复全表扫）。"""
    fin = q(conn, f"SELECT COUNT(*) n, SUM(finished_at IS NULL) missing "
                  f"FROM td.task_records tr WHERE {_VI}")[0]
    # 仅在「有 finished_at」子集上算成功率 —— 复现平台时序图的口径偏差
    sub = q(conn, f"SELECT COUNT(*) n, SUM(status='任务成功') ok FROM td.task_records tr "
                  f"WHERE finished_at IS NOT NULL AND {_VI}")[0]
    allr = q(conn, f"SELECT COUNT(*) n, SUM(status='任务成功') ok "
                   f"FROM td.task_records tr WHERE {_VI}")[0]
    return {
        "total": fin["n"],
        "missing_finished": fin["missing"],
        "missing_pct": pct(fin["missing"], fin["n"]),
        "rate_finished_subset": pct(sub["ok"], sub["n"]),
        "rate_full": pct(allr["ok"], allr["n"]),
        "unevaluated": lv["unevaluated"],
        "level_none": lv["other"],
    }


def stat_by_harness(conn) -> list[dict]:
    """harness × 月交叉表（归因证据）。create_params.harness_type 覆盖 3285/3286。"""
    return q(conn, f"""
        SELECT substr(ti.created_at,1,7) m,
               COALESCE(json_extract(ti.create_params,'$.harness_type'),'(未知)') harness,
               COUNT(*) tasks, SUM(tr.status='任务成功') ok,
               ROUND(100.0*SUM(tr.status='任务成功')/COUNT(*),1) ok_rate
        FROM td.task_records tr JOIN task_instances ti ON ti.id=tr.instance_id
        WHERE {_VI}
        GROUP BY 1,2 HAVING tasks >= 20000 ORDER BY 1, tasks DESC""")


def stat_errors(conn) -> dict:
    """错误归因：按月的 C/S/T 类占比 + Top 错误码。"""
    by_cat = q(conn, f"""
        SELECT substr(ti.created_at,1,7) m, tr.error_category cat, COUNT(*) n
        FROM td.task_records tr JOIN task_instances ti ON ti.id=tr.instance_id
        WHERE tr.status='任务异常' AND tr.error_category IS NOT NULL AND {_VI}
        GROUP BY 1,2 ORDER BY 1,3 DESC""")
    by_code = q(conn, f"""
        SELECT substr(ti.created_at,1,7) m, tr.error_code code, COUNT(*) n
        FROM td.task_records tr JOIN task_instances ti ON ti.id=tr.instance_id
        WHERE tr.status='任务异常' AND tr.error_code IS NOT NULL AND {_VI}
        GROUP BY 1,2 HAVING n >= 30000 ORDER BY 1,3 DESC""")
    return {"by_category": by_cat, "by_code": by_code}


def stat_concurrency(conn) -> list[dict]:
    """并发档 × 成功率/C003 —— 验证「成功率下滑源于容量压力」。

    prepare_config.py 已实测 C003 随并发单调上升（<100 时 1.28%，1000+ 时 6.12%）。
    这里在全量上复算，作为汇报归因的硬证据。
    """
    rows = q(conn, f"""
        SELECT CASE WHEN ti.concurrent_num < 100  THEN '<100'
                    WHEN ti.concurrent_num < 300  THEN '100-300'
                    WHEN ti.concurrent_num < 1000 THEN '300-1000'
                    ELSE '1000+' END band,
               MIN(ti.concurrent_num) lo,
               COUNT(*) tasks,
               ROUND(100.0*SUM(tr.status='任务成功')/COUNT(*),1) ok_rate,
               ROUND(100.0*SUM(tr.error_code='C003')/COUNT(*),2) c003_pct
        FROM td.task_records tr JOIN task_instances ti ON ti.id=tr.instance_id
        WHERE {_VI}
        GROUP BY 1 ORDER BY lo""")
    return rows


def stat_batches(conn) -> dict:
    """批量对比实验（规模化 A/B 的佐证）。"""
    b = q(conn, "SELECT COUNT(*) n FROM batch_experiments")[0]["n"]
    items = q(conn, "SELECT COUNT(*) n FROM batch_experiment_items")[0]["n"]
    by_h = q(conn, "SELECT harness_type h, COUNT(*) n FROM batch_experiment_items "
                   "GROUP BY 1 ORDER BY 2 DESC")
    return {"experiments": b, "items": items, "by_harness": by_h}


def collect(conn) -> dict:
    steps = [
        ("instances", stat_instances), ("tasks", stat_tasks), ("levels", stat_levels),
        ("monthly", stat_monthly), ("caliber", None), ("by_harness", stat_by_harness),
        ("errors", stat_errors), ("top_failures", stat_top_failures),
        ("concurrency", stat_concurrency),
        ("batches", stat_batches),
    ]
    d = {"generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    for key, fn in steps:
        t0 = datetime.now()
        d[key] = stat_caliber(conn, d["levels"]) if key == "caliber" else fn(conn)
        print(f"  {key:<12} {(datetime.now() - t0).total_seconds():6.1f}s", flush=True)
    months = [r["m"] for r in d["monthly"]]
    d["span"] = f"{months[0]} ~ {months[-1]}" if months else "-"
    d["infra_codes"] = INFRA_CODES
    d["error_desc"] = ERROR_DESC
    d["category_desc"] = CATEGORY_DESC
    return d


# ---------------------------------------------------------------- 自检

def verify(d: dict) -> list[str]:
    """恒等式自检：数字对不上就在报告里显式报警，不静默出错。"""
    out = []
    t = d["tasks"]
    if t["ok"] + t["bad"] + t["no_status"] != t["total"]:
        out.append(f"任务数不平：成功{t['ok']}+异常{t['bad']}+无状态{t['no_status']}"
                   f" != 总数{t['total']}")
    lv = d["levels"]
    s = lv["graded"] + lv["unevaluated"] + lv["failed"] + lv["other"]
    if s != lv["total"]:
        out.append(f"Lx 归桶不平：{s} != {lv['total']}")
    msum = sum(r["tasks"] for r in d["monthly"])
    if msum != t["total"]:
        out.append(f"月度合计 {msum} != 任务总数 {t['total']}"
                   f"（差 {t['total']-msum}，可能有实例已从 platform.db 删除）")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="年终汇报统计：产物/成功率/Lx 汇总")
    ap.add_argument("--platform-db", default=os.path.join(PLATFORM_DIR, "platform.db"))
    ap.add_argument("--task-db",
                    default=os.path.join(PLATFORM_DIR, "database", "task_data.db"))
    ap.add_argument("-o", "--out",
                    default=os.path.join(PLATFORM_DIR, os.pardir, "doc",
                                         "year_report_2026.html"))
    ap.add_argument("--json", action="store_true", help="同时输出 JSON")
    ap.add_argument("--from-json", default=None,
                    help="跳过查库，直接用之前 --json 导出的数据重新渲染 HTML")
    a = ap.parse_args()

    if a.from_json:
        with open(a.from_json, encoding="utf-8") as f:
            data = json.load(f)
        _write_html(data, a.out)
        return

    for p in (a.platform_db, a.task_db):
        if not os.path.isfile(p):
            sys.exit(f"找不到数据库：{p}")

    mtimes = {p: os.path.getmtime(p) for p in (a.platform_db, a.task_db)}

    if not INFRA_CODES:
        print("[提示] 未能从 prepare_config.py 读取 ERROR_POLICY，"
              "「扣除基础设施失败」辅助口径将不可用", file=sys.stderr)

    conn = connect(a.platform_db, a.task_db)
    try:
        print("统计中（全量约 1200 万行，约需数分钟）…", flush=True)
        data = collect(conn)
    finally:
        conn.close()

    data["warnings"] = verify(data)
    for w in data["warnings"]:
        print(f"[自检] {w}", file=sys.stderr)

    # 只读确认：本脚本不写库；mtime 变化只可能来自其它进程（平台 worker 一直在写）
    for p, mt in mtimes.items():
        if os.path.getmtime(p) != mt:
            print(f"[提示] {os.path.basename(p)} 在统计期间被其它进程更新过"
                  f"（本脚本只读），数字是统计开始时刻附近的快照", file=sys.stderr)

    # JSON 先落盘：渲染出错时不必重跑数分钟的全表扫描，改完用 --from-json 重渲染即可
    if a.json:
        jp = os.path.splitext(os.path.abspath(a.out))[0] + ".json"
        os.makedirs(os.path.dirname(jp), exist_ok=True)
        with open(jp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"JSON 已生成：{jp}")
    _write_html(data, a.out)


def _write_html(data: dict, out: str) -> str:
    from report_html import render          # 同目录模块
    out = os.path.abspath(out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(render(data))
    print(f"HTML 已生成：{out}")
    return out


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    main()
