#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线门禁校验：用历史已结束实例回放 prestart_gate，产出各实例 main.log。

离线口径（不打 OBS、不实打模型）：
- OBS 相关校验（T02.2 / T02.4 / T05.4 / T05.5 / T06.x 依赖 obsutil 的部分）
  → 记 skip「离线校验：OBS 不可用」；
- 模型实打（R01.x / R02.2 VL）→ 记 skip「离线校验：跳过模型实打」，
  参数缺失 / 定义缺失等纯本地检查照常执行；
- serper（R02.1）→ 凭证存在性照常检查，实打跳过；
- 其余校验点（T00/T01/T02.1/T02.3/T02.5/T02.6/T03/T04/T05.1-3、R03/R04/R05/R06）
  全部按真实代码执行。

用法：/root/.venv/bin/python3 /root/zengxiang/offline_gate_validate.py [数量]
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
PLATFORM_DIR = "/root/zengxiang/openclaw-hive/platform"
LIVE_DB = "/root/openclaw-hive/platform/platform.db"
LIVE_INSTANCE_ROOT = "/mnt/sfs_turbo/s3-asset-b-hd-cce-aifm-nlp-exp/platform/platform/instances"
OUT_ROOT = Path("/root/zengxiang/hive_submit")

os.chdir(PLATFORM_DIR)
sys.path.insert(0, PLATFORM_DIR)

from api.services import prestart_gate  # noqa: E402
from api.services.prestart_gate import PrestartGate, run_prestart_gate  # noqa: E402


class OfflineOBSUnavailable(RuntimeError):
    """离线模式：OBS 不可用（不执行 obsutil，受影响的校验点记 skip）。"""


# ---- 离线补丁 1：get_connection → 只读连接 live 库 ----
@contextmanager
def ro_get_connection():
    conn = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


prestart_gate.get_connection = ro_get_connection


# ---- 离线补丁 2：OBS 调用直接抛离线异常 ----
async def offline_obs_call(self, operation, obs_key, *extra_args):
    raise OfflineOBSUnavailable(f"离线校验：OBS 不可用（obsutil {operation} 跳过）")


PrestartGate._obs_call = offline_obs_call


# ---- 离线补丁 3：模型实打 → skip ----
async def offline_probe_ok(self, client, check_id, base_url, api_key, model,
                           label, api_type=""):
    self.add(check_id, "skip", f"离线校验：跳过 {label} 模型实打")


PrestartGate._probe_ok = offline_probe_ok


# ---- 离线补丁 4：_guard 把离线 OBS 异常映射为 skip ----
_orig_guard = PrestartGate._guard


async def offline_guard(self, check_id, coro, *, single_check=True):
    if single_check and self._mode(check_id) == "skip":
        self.add(check_id, "skip",
                 "校验点已在 prestart_gate_checks.json 中设为 skip（不执行校验）")
        return
    try:
        await coro
    except OfflineOBSUnavailable as exc:
        self.add(check_id, "skip", str(exc))
        if not single_check:
            # t06() 内含多个校验点，OBS 离线异常中断后补齐未记录的子点
            recorded = {r["id"] for r in self.check_results}
            for sub_id in ("T05.4", "T05.5", "T06.2", "T06.3", "T06.4"):
                if sub_id not in recorded:
                    self.add(sub_id, "skip", "离线校验：OBS 不可用，跳过")
    except Exception as exc:
        prestart_gate.logger.warning("校验点 %s 执行异常: %r", check_id, exc)
        self.add(check_id, "fail", f"执行报错: {type(exc).__name__}: {exc}")


PrestartGate._guard = offline_guard


# ---- 离线补丁 5：R02 工具校验（凭证存在性本地检查，实打跳过） ----
async def offline_r02_tools(self, client):
    sandbox_env_vars = self._sandbox_env()
    serper_url = sandbox_env_vars.get("SERPER_API_URL")
    serper_key = sandbox_env_vars.get("SERPER_API_KEY")
    if not serper_url or not serper_key:
        self.add("R02.1", "fail", "sandbox.env 缺少 SERPER_API_URL/SERPER_API_KEY")
    else:
        self.add("R02.1", "skip", "离线校验：跳过 serper 实打（凭证已配置）")
    image_reading_flag = str(sandbox_env_vars.get("IMAGE_READING", "")).lower()
    if image_reading_flag != "on":
        if image_reading_flag == "off":
            self.add("R02.2", "skip", "IMAGE_READING=off（显式关闭，不校验 VL）")
        else:
            self.add("R02.2", "pass",
                     f"IMAGE_READING={image_reading_flag!r}"
                     "（未显式配置，平台默认 off，不校验 VL）")
        return
    missing_vl_fields = prestart_gate.missing_fields(
        sandbox_env_vars, ("VL_API_URL", "VL_API_KEY", "VL_MODEL_ID"))
    if missing_vl_fields:
        self.add("R02.2", "fail",
                 f"IMAGE_READING=on 但缺少 {missing_vl_fields}；"
                 "本实例不使用图片理解时应显式置 IMAGE_READING=off")
    else:
        self.add("R02.2", "skip", "离线校验：跳过 VL 模型实打（VL 配置齐全）")


PrestartGate._r02_tools = offline_r02_tools


# ---- 实例目录复制：config.yaml + user_proxy_model.json + configs/ ----
def build_instance_copy(inst: dict, copy_dir: Path) -> str:
    src_dir = Path(LIVE_INSTANCE_ROOT) / inst["id"]
    copy_dir.mkdir(parents=True, exist_ok=True)
    src_config = src_dir / "config.yaml"
    if src_config.is_file():
        text = src_config.read_text(encoding="utf-8")
        # 实例内绝对路径重定向到副本目录（task_input_path 等门禁只读 configs/）
        text = text.replace(str(src_dir), str(copy_dir))
        (copy_dir / "config.yaml").write_text(text, encoding="utf-8")
    else:
        shutil.copy(inst["config_path"], copy_dir / "config.yaml")
    for name in ("user_proxy_model.json",):
        src_file = src_dir / name
        if src_file.is_file():
            shutil.copy(src_file, copy_dir / name)
    src_configs = src_dir / "configs"
    if src_configs.is_dir():
        shutil.copytree(src_configs, copy_dir / "configs",
                        dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("*.log", "*.tmp"))
    return str(copy_dir / "config.yaml")


def fetch_finished_instances(limit: int) -> list[dict]:
    conn = sqlite3.connect(f"file:{LIVE_DB}?mode=ro", uri=True, timeout=30)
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


async def main(limit: int):
    run_dir = OUT_ROOT / f"offline_gate_mainlogs_{time.strftime('%Y%m%d_%H%M%S')}"
    run_dir.mkdir(parents=True, exist_ok=True)
    instances = fetch_finished_instances(limit)
    summary = []
    done = 0
    for inst in instances:
        if done >= limit:
            break
        live_dir = Path(LIVE_INSTANCE_ROOT) / inst["id"]
        if not (live_dir / "config.yaml").is_file():
            continue  # 实例目录已被清理，离线无法重放
        copy_dir = run_dir / inst["id"]
        try:
            config_path = build_instance_copy(inst, copy_dir)
            result = await run_prestart_gate(inst, config_path)
        except Exception as exc:
            summary.append({"id": inst["id"], "name": inst["name"],
                            "error": f"{type(exc).__name__}: {exc}"})
            continue
        # main.log 归位到 <实例id>/main.log（平台原路径 outputs/config/logs/）
        nested = Path(config_path).parent / "outputs" / "config" / "logs" / "main.log"
        if nested.is_file():
            shutil.move(str(nested), str(copy_dir / "main.log"))
        # 材料包副本较大（部分实例几十 MB），门禁跑完后清理，只留
        # main.log + config.yaml + user_proxy_model.json
        shutil.rmtree(copy_dir / "configs", ignore_errors=True)
        shutil.rmtree(copy_dir / "outputs", ignore_errors=True)
        summary.append({"id": inst["id"], "name": inst["name"],
                        "stopped_at": inst["stopped_at"],
                        "pass": result["passed"],
                        "fail": result["fail_count"], "warn": result["warn_count"],
                        "skip": result["skip_count"], "checks": result["total"],
                        "error_summary": result["error_summary"],
                        "fails": [f"{r['id']}:{r['category']}"
                                  for r in result["results"] if r["status"] == "fail"]})
        done += 1
        print(f"[{done}/{limit}] {inst['id']} "
              f"fail={result['fail_count']} warn={result['warn_count']} "
              f"skip={result['skip_count']} pass={result['pass_count']}")
    # 汇总
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    from collections import Counter
    fail_counter = Counter()
    for item in summary:
        for f in item.get("fails", []):
            fail_counter[f] += 1
    report = [f"# 离线门禁校验汇总（{len(summary)} 个历史已结束实例）", "",
              f"输出目录: {run_dir}", ""]
    if fail_counter:
        report.append("## 校验点失败统计")
        for key, count in fail_counter.most_common():
            report.append(f"- {key}: {count} 个实例")
    else:
        report.append("所有实例离线校验均无 fail")
    (run_dir / "summary.md").write_text("\n".join(report), encoding="utf-8")
    print(f"\n完成：{len(summary)} 个实例 → {run_dir}")


if __name__ == "__main__":
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 100
    asyncio.run(main(limit))
