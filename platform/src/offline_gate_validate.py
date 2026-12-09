#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线门禁校验（真实回放）：历史已结束实例重放 prestart_gate，产出各实例 main.log。

唯一适配：prestart_gate.get_connection 重定向为**只读**连接 live 库
（/root/openclaw-hive/platform/platform.db）。

实例隔离：每个实例的 config.yaml / user_proxy_model.json / configs/ 复制到
输出目录后回放，main.log 写在副本目录，不污染 live 实例目录；跑完清理
材料副本，只留 main.log + config.yaml + user_proxy_model.json。

用法：
  python3 src/offline_gate_validate.py [数量] [并发数]
  （在 platform/ 目录下执行；默认 100 个实例、并发 8）
"""
import asyncio
import json
import os
import shutil
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

# ---- 以 platform/ 为 cwd 导入 api 包（.env 相对 cwd 解析） ----
PLATFORM_DIR = Path(__file__).resolve().parents[1]          # <repo>/platform
LIVE_DB = "/root/openclaw-hive/platform/platform.db"        # live 库（只读）
LIVE_INSTANCE_ROOT = ("/mnt/sfs_turbo/s3-asset-b-hd-cce-aifm-nlp-exp/"
                      "platform/platform/instances")
OUT_ROOT = Path("/root/zengxiang/hive_submit")

os.chdir(PLATFORM_DIR)
sys.path.insert(0, str(PLATFORM_DIR))

from api.services import prestart_gate  # noqa: E402
from api.services.prestart_gate import run_prestart_gate  # noqa: E402


# ---- 唯一适配：DB 只读连接 live 库（R03.1 版本比对用权威数据，且绝不写库） ----
@contextmanager
def ro_get_connection():
    conn = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


prestart_gate.get_connection = ro_get_connection


# ---- 实例目录复制：config.yaml + user_proxy_model.json + configs/ ----
def build_instance_copy(inst: dict, copy_dir: Path) -> str:
    src_dir = Path(LIVE_INSTANCE_ROOT) / inst["id"]
    # 就地重放时先清空旧副本，避免 main.log 追加混入上一次运行结果
    shutil.rmtree(copy_dir, ignore_errors=True)
    copy_dir.mkdir(parents=True, exist_ok=True)
    text = (src_dir / "config.yaml").read_text(encoding="utf-8")
    # 实例内绝对路径重定向到副本目录（task_input_path 等门禁只读 configs/）
    text = text.replace(str(src_dir), str(copy_dir))
    (copy_dir / "config.yaml").write_text(text, encoding="utf-8")
    src_model = src_dir / "user_proxy_model.json"
    if src_model.is_file():
        shutil.copy(src_model, copy_dir / "user_proxy_model.json")
    src_configs = src_dir / "configs"
    if src_configs.is_dir():
        shutil.copytree(src_configs, copy_dir / "configs",
                       dirs_exist_ok=True,
                       ignore=shutil.ignore_patterns("*.log", "*.tmp"))
    return str(copy_dir / "config.yaml")


def fetch_finished_instances(limit: int) -> list[dict]:
    conn = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, name, config_path, status, created_at, stopped_at, "
            "create_params FROM task_instances "
            "WHERE status='finished' ORDER BY stopped_at DESC LIMIT ?",
            (limit * 3,)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


async def validate_one(inst: dict, run_dir: Path, sem: asyncio.Semaphore,
                       progress: dict) -> dict:
    async with sem:
        live_dir = Path(LIVE_INSTANCE_ROOT) / inst["id"]
        copy_dir = run_dir / inst["id"]
        try:
            config_path = build_instance_copy(inst, copy_dir)
            result = await run_prestart_gate(inst, config_path)
        except Exception as exc:
            shutil.rmtree(copy_dir, ignore_errors=True)
            return {"id": inst["id"], "name": inst["name"],
                    "error": f"{type(exc).__name__}: {exc}"}
        # main.log 归位到 <实例id>/main.log（平台原路径 outputs/config/logs/）
        nested = Path(config_path).parent / "outputs" / "config" / "logs" / "main.log"
        if nested.is_file():
            shutil.move(str(nested), str(copy_dir / "main.log"))
        # 材料包副本较大（部分实例几十 MB），跑完清理，只留 main.log +
        # config.yaml + user_proxy_model.json
        shutil.rmtree(copy_dir / "configs", ignore_errors=True)
        shutil.rmtree(copy_dir / "outputs", ignore_errors=True)
        item = {"id": inst["id"], "name": inst["name"],
                "stopped_at": inst["stopped_at"],
                "pass": result["passed"],
                "fail": result["fail_count"], "warn": result["warn_count"],
                "skip": result["skip_count"], "checks": result["total"],
                "error_summary": result["error_summary"],
                "fails": [f"{r['id']}:{r['category']}"
                          for r in result["results"] if r["status"] == "fail"]}
        # 每实例结果落盘，供 --rebuild 重建汇总（就地重放后无需全量重跑）
        (copy_dir / "result.json").write_text(
            json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
        progress["done"] += 1
        print(f"[{progress['done']}/{progress['total']}] {inst['id']} "
              f"fail={result['fail_count']} warn={result['warn_count']} "
              f"skip={result['skip_count']} pass={result['pass_count']}",
              flush=True)
        return item


def write_summary(run_dir: Path, summary: list[dict]) -> None:
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    from collections import Counter
    fail_counter = Counter()
    for item in summary:
        for f in item.get("fails", []):
            fail_counter[f] += 1
    report = [f"# 离线门禁校验汇总（{len(summary)} 个历史已结束实例，真实实打）", "",
              f"输出目录: {run_dir}", ""]
    if fail_counter:
        report.append("## 校验点失败统计")
        for key, count in fail_counter.most_common():
            report.append(f"- {key}: {count} 个实例")
    else:
        report.append("所有实例校验均无 fail")
    (run_dir / "summary.md").write_text("\n".join(report), encoding="utf-8")


def fetch_instances_by_ids(ids: list[str]) -> list[dict]:
    conn = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, name, config_path, status, created_at, stopped_at, "
            "create_params FROM task_instances "
            f"WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


async def main(limit: int, concurrency: int, ids_csv: str = "",
               run_dir_override: str = ""):
    run_dir = (Path(run_dir_override) if run_dir_override
               else OUT_ROOT / f"offline_gate_mainlogs_{time.strftime('%Y%m%d_%H%M%S')}")
    run_dir.mkdir(parents=True, exist_ok=True)
    if ids_csv:
        ids = [x.strip() for x in ids_csv.split(",") if x.strip()]
        instances = fetch_instances_by_ids(ids)
    else:
        instances = [i for i in fetch_finished_instances(limit)
                     if (Path(LIVE_INSTANCE_ROOT) / i["id"] / "config.yaml").is_file()]
        instances = instances[:limit]
    sem = asyncio.Semaphore(concurrency)
    progress = {"done": 0, "total": len(instances)}
    print(f"回放 {len(instances)} 个已结束实例（并发 {concurrency}，"
          f"真实 OBS/模型/serper 实打）→ {run_dir}", flush=True)
    summary = await asyncio.gather(*[
        validate_one(inst, run_dir, sem, progress) for inst in instances])
    summary = [s for s in summary if s]
    write_summary(run_dir, summary)
    print(f"\n完成：{len(summary)} 个实例 → {run_dir}")


def parse_main_log(log_path: Path, meta: dict) -> dict:
    """从 main.log 解析单实例结果（result.json 缺失时的兜底，log 是权威数据）。"""
    import re
    text = log_path.read_text(encoding="utf-8")
    item = {"id": log_path.parent.name, "name": meta.get("name", ""),
            "stopped_at": meta.get("stopped_at", ""), "pass": None,
            "fail": 0, "warn": 0, "skip": 0, "checks": 0,
            "error_summary": "", "fails": []}
    m = re.search(r"门禁汇总: (\d+) fail / (\d+) warn / (\d+) skip / "
                  r"(\d+) pass / (\d+) 项", text)
    if m:
        item["fail"], item["warn"], item["skip"] = (int(m.group(1)),
                                                   int(m.group(2)),
                                                   int(m.group(3)))
        item["checks"] = int(m.group(5))
    fails = []
    for row in re.finditer(r"^║ (\S+)\s+║ ([^║]+?)\s+║", text, re.M):
        if re.fullmatch(r"(?:[TR]\d+\.\d+|GATE)", row.group(1)):
            fails.append(f"{row.group(1)}:{row.group(2)}")
    item["fails"] = fails
    item["pass"] = "× 未通过" not in text.split("门禁结论:")[-1]
    if fails:
        item["error_summary"] = ("门禁 GATE.type=warn（不阻断启动），校验点未通过: "
                                + ", ".join(fails)[:280] + "，详情见 main.log")
    return item


def instance_meta_map() -> dict[str, dict]:
    conn = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True, timeout=60)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT id, name, stopped_at FROM task_instances"
                            ).fetchall()
    finally:
        conn.close()
    return {r["id"]: dict(r) for r in rows}


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--rebuild":
        # --rebuild <run_dir>：优先读各实例 result.json，缺失则解析 main.log
        run_dir = Path(args[1])
        meta = instance_meta_map()
        items = []
        for inst_dir in sorted(p for p in run_dir.iterdir() if p.is_dir()):
            result_file = inst_dir / "result.json"
            if result_file.is_file():
                items.append(json.loads(result_file.read_text(encoding="utf-8")))
            elif (inst_dir / "main.log").is_file():
                item = parse_main_log(inst_dir / "main.log",
                                      meta.get(inst_dir.name, {}))
                result_file.write_text(
                    json.dumps(item, ensure_ascii=False, indent=2),
                    encoding="utf-8")
                items.append(item)
        write_summary(run_dir, items)
        print(f"重建汇总：{len(items)} 个实例 → {run_dir}")
    else:
        limit = int(args[0]) if len(args) > 0 else 100
        concurrency = int(args[1]) if len(args) > 1 else 8
        ids_csv = args[2] if len(args) > 2 else ""
        run_dir_override = args[3] if len(args) > 3 else ""
        asyncio.run(main(limit, concurrency, ids_csv, run_dir_override))
