#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动前门禁（prestart gate）——权威实现（单一代码源）。

应用场景：**平台上所有实例**在「启动」时先校验、通过后才运行 hive.py——
实例启动流程（instances.py `_prepare_and_launch`）在准备完成后、拉起 hive.py
之前调用 `run_prestart_gate()`：校验材料包（T0 / T01–T06，抽样口径）与运行
配置（R01–R06），任一 gate fail 则实例置 failed、不拉起沙箱；校验点详情写入
实例 main.log（outputs/config/logs/main.log，hive.py 启动后以追加方式接着写）。

部署方式：本文件（task-validate 技能的 scripts/prestart_gate.py）即平台启动
门禁的**唯一代码源**，直接覆盖
`<openclaw-hive>/platform/api/services/prestart_gate.py`
（dev 副本 /root/zengxiang/openclaw-hive，运行副本 /root/openclaw-hive）；
平台按 `api.services.prestart_gate` 包内导入，接口不变。

两种运行模式（同一文件、同一套规则）：
1. 平台模式：作为 `api.services.prestart_gate` 被导入——相对导入生效，
   obsutil 取平台 settings，harness 版本比对读平台 DB。
2. 独立模式：`python3 -I prestart_gate.py --config <实例config.yaml>
   [--create-params <JSON文件或内联JSON> | --db-path <platform.db> --instance-id <实例ID>]
   [--obsutil <obsutil路径>]`——对平台上**任意已创建实例**手工执行同一套校验，
   结果打印到终端并写入该实例 main.log，exit 0=通过 / 1=未通过。

规则与 task-validate 技能的 SKILL.md 一致；平台侧实现差异：直接读实例本地
config.yaml / user_proxy_model.json / create_params 与平台 DB，不回环调用平台
自身 HTTP API；OBS 侧（user_profile / 技能目录）经 obsutil 读取。

行为约定：报错直接显示、不深究原因、不做任何修复/换 key 处理；
逐点检测不中断，末尾统一汇总；skip 不计失败；warning 不阻断。

抽样：`task.json` 校验默认只取**第 1 个**（同批同模板），特殊情况全量——
平台模式经环境变量 `TASK_CONFIG_SAMPLE_SIZE`（0=全量 / N=前 N 个，缺省 1），
独立模式经 `--sample`（0=全量）。

输出顺序：全部校验点检测完成后，按 **fail → warn → skip → pass** 分组、
组内按校验点编号（T0→T06、MAP、R0→R06）排序后统一打印；符号标识
✗ fail / ⚠ warn / ✓ pass / – skip。

注意：`queries[].timeout` 与 `gateway_timeout` **不在门禁校验范围内**
（不同业务实例的时长配置差异大，不作启动阻断；材料侧约束由
validate_tasks.py 在提交前把关）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import httpx
import yaml

# 平台模式：作为 api.services.prestart_gate 被导入时相对导入生效；
# 独立模式（直接以脚本运行）：回退为无平台依赖的独立实现。
try:
    from ..core.config import settings
    from ..core.database import get_connection
    _PLATFORM_MODE = True
except ImportError:  # 独立脚本模式
    _PLATFORM_MODE = False
    settings = None
    get_connection = None

PROBE_TIMEOUT = 5.0

# 校验点细化类别（与 task-validate 技能 SKILL.md 第 1 节细化类别表同步）
CHECK_CATEGORY = {
    "T0.1": "任务存在性(Config目录)", "T0.2": "任务存在性(JSON解析)",
    "T01.1": "字段校验(system)", "T01.2": "字段校验(通信参数)",
    "T01.3": "字段校验(容器类型)",
    "T02.1": "Agent配置(agent_dir)", "T02.2": "Agent配置(md文件)",
    "T02.3": "Agent配置(skill_dir)", "T02.4": "Agent配置(skill存在性)",
    "T02.5": "Agent配置(name唯一)", "T02.6": "Agent配置(model为空)",
    "T03.1": "queries配置(agent声明)", "T03.2": "queries配置(三要素)",
    "T04.1": "Simulator配置(轮次上限)", "T04.2": "Simulator配置(固定路径)",
    "T05.1": "Evaluator(评估agent)", "T05.2": "Evaluator(必需字段)",
    "T05.3": "Evaluator(rubrics)", "T05.4": "Evaluator(rubrics_ref)",
    "T05.5": "Evaluator(scoring_ref)",
    "T06.1": "user_dir路径(首段)", "T06.2": "user_dir路径(画像JSON)",
    "T06.3": "user_dir路径(MAP JSON)", "T06.4": "user_dir路径(数据盘)",
    "MAP": "数据盘映射",
    "R01.1": "主Agent模型校验", "R01.2": "user_simulator模型校验",
    "R01.3": "evaluator键校验", "R01.4": "provider字段校验",
    "R01.5": "evaluator provider校验",
    "R02.1": "serper工具校验", "R02.2": "image-reading工具校验",
    "R03.1": "harness版本校验",
    "R04.1": "路径校验(桶前缀)", "R04.2": "路径校验(skill路径形态)",
    "R05.1": "TTL(max_ttl)", "R05.2": "TTL(lease_ttl)",
    "R06.1": "Windows沙箱(资源)", "R06.2": "Windows沙箱(env变量)",
    "GATE": "启动前门禁",
}
# 输出排序：fail → warn → skip → pass；组内按校验点编号（T0→T06、MAP、R0→R06）
STATUS_RANK = {"fail": 0, "warn": 1, "skip": 2, "pass": 3}


def _order_key(cid: str) -> tuple:
    """校验点编号序：T0.1 < T01.1 < … < T06.4 < MAP < R01.1 < … < R06.2 < GATE。"""
    if cid == "GATE":
        return (3, 0, 0)
    if cid == "MAP":
        return (0, 6, 99)
    m = re.match(r"^([TR])(\d+)\.(\d+)$", cid)
    if m:
        return (0 if m.group(1) == "T" else 1, int(m.group(2)), int(m.group(3)))
    return (2, 0, 0)


class PrestartGate:
    """单实例启动前门禁：结果收集 + main.log 写入。"""

    def __init__(self, inst: dict, config_path: str,
                 obsutil: str | None = None, db_path: str | None = None,
                 sample_size: int | None = None):
        self.config_path = config_path
        self.instance_dir = str(Path(config_path).parent)
        self.results: list[dict] = []
        # obsutil：平台模式用 settings；独立模式用参数/环境变量/PATH
        self.obsutil = obsutil or (
            settings.OBSUTIL_PATH if _PLATFORM_MODE and settings
            else os.environ.get("OBSUTIL_PATH", "obsutil"))
        self.db_path = db_path  # 独立模式 R03 版本比对用（平台模式用 get_connection）
        # task.json 抽样：默认 1（同批同模板）；0=全量。平台模式经环境变量
        # TASK_CONFIG_SAMPLE_SIZE 覆盖，独立模式经 --sample 覆盖。
        if sample_size is None:
            try:
                sample_size = int(os.environ.get("TASK_CONFIG_SAMPLE_SIZE", "1"))
            except ValueError:
                sample_size = 1
        self.sample_size = max(0, sample_size)
        try:
            self.create_params = json.loads(inst["create_params"]) \
                if inst.get("create_params") else {}
        except Exception as exc:
            self.create_params = {}
            self.add("GATE", "fail", f"create_params 不是合法 JSON: {exc}")
        try:
            with open(config_path, encoding="utf-8") as f:
                self.cfg = yaml.safe_load(f) or {}
        except Exception as exc:
            self.cfg = {}
            self.add("GATE", "fail", f"实例 config.yaml 读取失败: {exc}")

    # ---------- 基础设施 ----------
    def add(self, cid: str, status: str, detail: str = "") -> None:
        self.results.append({"id": cid,
                             "category": CHECK_CATEGORY.get(cid, "启动前门禁"),
                             "status": status, "detail": detail})

    def safe(self, cid: str):
        """校验点包装：异常直接显示为该点 fail，不中断后续检测。"""
        def deco(fn):
            async def wrapper(*args, **kwargs):
                try:
                    await fn(*args, **kwargs)
                except Exception as exc:
                    self.add(cid, "fail", f"执行报错: {exc!r}")
            return wrapper
        return deco

    def fails(self) -> list[dict]:
        return [r for r in self.results if r["status"] == "fail"]

    # config.yaml 派生值
    def _sandbox(self) -> dict:
        active = self.cfg.get("sandbox_active_key") or "x86_cpu"
        return (self.cfg.get("sandbox") or {}).get(active) or {}

    def _sandbox_env(self) -> dict:
        sb = self._sandbox().get("sandbox") or {}
        return {item.get("name"): item.get("value")
                for item in (sb.get("env") or []) if item.get("name")}

    # obsutil（异步）
    async def _obs(self, *args: str, timeout: float = 180) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            self.obsutil, *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise RuntimeError(f"obsutil {' '.join(args[:2])} 超时({timeout}s)")
        return proc.returncode, (out + err).decode(errors="replace")

    async def obs_ls(self, key: str) -> str:
        bucket = (self.cfg.get("s3") or {}).get("bucket_name") or ""
        rc, out = await self._obs("ls", f"{bucket}/{key}")
        if rc != 0:
            raise RuntimeError(f"obsutil ls {key} 失败: {out.strip()[:200]}")
        return out

    async def obs_names(self, key: str) -> set:
        """ls 列表中的相对名集合（文件与目录，目录名无尾斜杠也收录）。"""
        out = await self.obs_ls(key)
        names = set()
        for m in re.finditer(rf"{re.escape(key)}/(\S+)", out):
            names.add(m.group(1).rstrip("/"))
        # 嵌套对象（dir/file）也视为目录 dir 存在
        for n in list(names):
            if "/" in n:
                names.add(n.split("/", 1)[0])
        return names

    async def obs_text(self, key: str) -> str:
        bucket = (self.cfg.get("s3") or {}).get("bucket_name") or ""
        rc, out = await self._obs("cat", f"{bucket}/{key}")
        if rc != 0:
            raise RuntimeError(f"obsutil cat {key} 失败: {out.strip()[:200]}")
        return out

    # 模型探测（OpenAI 兼容协议；超时/连接错误重试一次，鉴权类错误不重试）
    async def probe_chat(self, client: httpx.AsyncClient, base_url: str,
                         api_key: str, model: str) -> None:
        url = f"{str(base_url).rstrip('/')}/chat/completions"
        body = {"model": model, "max_tokens": 16,
                "messages": [{"role": "user", "content": "回复 OK 就行"}]}
        headers = {"Authorization": f"Bearer {api_key}"}
        last_exc: Exception | None = None
        for _ in range(2):
            try:
                resp = await client.post(url, headers=headers, json=body)
                resp.raise_for_status()
                try:
                    resp.json()
                except Exception as exc:
                    raise RuntimeError(f"响应不是合法 JSON: {exc}") from exc
                return
            except (httpx.TimeoutException, httpx.ConnectError) as exc:
                last_exc = exc
                continue
        raise last_exc  # type: ignore[misc]

    # ---------- 校验点 ----------
    async def run(self) -> None:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT) as client:
            await self._t0_and_material(client)
            await self._r01_models(client)
            await self._r02_tools(client)
            await self._r03_harness_version()
            self._r04_paths()
            self._r05_ttl()
            self._r06_windows()

    async def _t0_and_material(self, client: httpx.AsyncClient) -> None:
        """T0 / T01–T06 / MAP（材料包抽样口径：默认首个 task.json，0=全量）。"""
        task_input = str(((self.cfg.get("run_config") or {}).get("task")
                          or {}).get("task_input_path") or "")
        cp = self.create_params
        files = sorted(f for f in os.listdir(task_input)
                       if f.endswith(".json")) if os.path.isdir(task_input) else []

        # T0.1：目录非空；T0.2：抽样解析（默认第 1 个，同批同模板；0=全量）
        self.add("T0.1", "pass" if files else "fail",
                f"{task_input} 共 {len(files)} 个 task.json" if files
                else f"{task_input} 下未找到 task.json")
        n_sample = len(files) if self.sample_size == 0 \
            else min(self.sample_size, len(files))
        parsed, bad = [], []
        for f in files[:n_sample]:
            try:
                with open(os.path.join(task_input, f), encoding="utf-8") as fh:
                    parsed.append((f, json.load(fh)))
            except Exception as exc:
                bad.append(f"{f}: {exc}")
        self.add("T0.2", "fail" if bad else "pass",
                 "; ".join(bad)[:300] if bad
                 else f"抽样 {len(parsed)}/{len(files)} 个 task.json 均可解析"
                 f"（{'全量' if self.sample_size == 0 else '默认抽 1 个，特殊情况可全量'}）")
        if not parsed:
            return

        src, cfg = parsed[0]
        agents = cfg.get("agents") or []
        names = [a.get("name") for a in agents]
        queries = cfg.get("queries") or []
        input_dir = cfg.get("input_dir") or {}
        ud = input_dir.get("user_dir") or {}
        evals = [q.get("evaluate") for q in queries if q.get("evaluate")]

        # ---- T01 ----
        sys_ok = isinstance(cfg.get("system"), dict) and cfg["system"].get("platform")
        self.add("T01.1", "pass" if sys_ok else "fail",
                 "system 含 platform" if sys_ok else "system 必须是对象且含 platform")
        missing = [f for f in ("harness_type", "gateway_ws_url", "gateway_timeout")
                   if f not in cfg]
        self.add("T01.2", "fail" if missing else "pass",
                 f"缺少 {missing}" if missing else "顶层通信字段齐全")
        badt = [f for f, t in (("input_dir", dict), ("agents", list), ("queries", list))
                if not isinstance(cfg.get(f), t)]
        self.add("T01.3", "fail" if badt else "pass",
                 f"类型错误: {badt}" if badt else "容器类型正确")

        # ---- T02.1 / T02.2：agent md 引用与文件存在性 ----
        md_agents = [(i, a) for i, a in enumerate(agents) if a.get("config")]
        if md_agents:
            agent_dir = input_dir.get("agent_dir")
            self.add("T02.1", "pass" if agent_dir else "fail",
                     f"agents{[i for i, _ in md_agents]} 引用 md，"
                     f"agent_dir={agent_dir!r}" + ("" if agent_dir else " 缺失"))
            md_files = sorted({m for _, a in md_agents for m in a["config"]})

            @self.safe("T02.2")
            async def t02_2():
                rel = cp.get("agent_dir") or ""
                if not rel:
                    self.add("T02.2", "fail",
                             "agents_download_path 为空，无法校验 md 存在性")
                    return
                listing = await self.obs_names(rel)
                miss = [m for m in md_files if m not in listing]
                self.add("T02.2", "fail" if miss else "pass",
                         f"md 不存在于 {rel}: {miss}" if miss
                         else f"{len(md_files)} 个 md 文件均存在")
            await t02_2()
        else:
            self.add("T02.1", "pass", "无 md 引用")
            self.add("T02.2", "pass", "无 md 引用，不适用")

        # ---- T02.5 / T02.6 ----
        dup = len(names) != len(set(names)) or not all(names)
        self.add("T02.5", "fail" if dup else "pass",
                 "agent name 为空或重复" if dup else "agent name 唯一非空")
        has_model = [i for i, a in enumerate(agents) if a.get("model")]
        self.add("T02.6", "warn" if has_model else "pass",
                 f"agents{has_model}.model 应为空" if has_model
                 else "agents[].model 为空")
        skills_needed = sorted({s for a in agents for s in (a.get("skills") or [])})
        skill_dir = input_dir.get("skill_dir")
        if skills_needed:
            self.add("T02.3", "pass" if skill_dir else "fail",
                     f"引用技能 {skills_needed}，skill_dir={skill_dir!r}"
                     if not skill_dir else f"skill_dir={skill_dir!r}")

            @self.safe("T02.4")
            async def t02_4():
                rel = cp.get("skill_dir") or ""
                listing = await self.obs_names(rel)
                miss = [s for s in skills_needed if s not in listing]
                self.add("T02.4", "fail" if miss else "pass",
                         f"技能不存在于 {rel}: {miss}" if miss
                         else f"{len(skills_needed)} 个技能均存在")
            await t02_4()
        else:
            self.add("T02.3", "pass", "无技能引用")
            self.add("T02.4", "skip", "无技能引用，不适用")

        # ---- T03 ----
        bad_ref = [i for i, q in enumerate(queries) if q.get("agent_name") not in names]
        self.add("T03.1", "fail" if bad_ref else "pass",
                 f"queries{bad_ref}.agent_name 未声明" if bad_ref else "均已声明")
        empty = [f"queries[{i}].{f}" for i, q in enumerate(queries)
                 for f in ("agent_name", "session_name", "text") if not q.get(f)]
        self.add("T03.2", "fail" if empty else "pass",
                 f"缺少 {empty}" if empty else "query 三要素齐全")

        # ---- T04 ----
        if any(q.get("use_simulator") for q in queries):
            self.add("T04.1", "pass" if (cfg.get("user_max_turn") or 0) > 1 else "fail",
                     f"user_max_turn={cfg.get('user_max_turn')!r} 必须 >1")
            self.add("T04.2", "pass"
                     if cfg.get("simulator_config") == "configs/user_proxy_model.json"
                     else "fail",
                     f"simulator_config={cfg.get('simulator_config')!r}")
        else:
            self.add("T04.1", "skip", "未启用 use_simulator")
            self.add("T04.2", "skip", "未启用 use_simulator")

        # ---- T05.1–T05.3 ----
        if evals:
            bad_agent = [e.get("agent_name") for e in evals
                         if e.get("agent_name") not in names]
            self.add("T05.1", "fail" if bad_agent else "pass",
                     f"未声明: {bad_agent}" if bad_agent else "评估 agent 已声明")
            miss = [f for e in evals for f in
                    ("agent_name", "session_name", "eval_step", "to_simulator")
                    if not e.get(f)]
            self.add("T05.2", "fail" if miss else "pass",
                     f"evaluate 缺少 {miss}" if miss else "必需字段齐全")
            no_rub = [i for i, e in enumerate(evals)
                      if not (e.get("rubrics") or e.get("rubrics_ref"))]
            self.add("T05.3", "fail" if no_rub else "pass",
                     f"evaluate{no_rub} 缺少 rubrics" if no_rub
                     else "rubrics/rubrics_ref 存在")
        else:
            self.add("T05.1", "skip", "无 evaluate 块")
            self.add("T05.2", "skip", "无 evaluate 块")
            self.add("T05.3", "skip", "无 evaluate 块")

        # ---- T06 / MAP / T05.4-5（OBS：user_profile_download_path） ----
        # 每个校验点必输出一行：user_dir 未配置时 T06.1 fail、其余按依赖 skip
        upd = cp.get("user_profile_dir") or ""
        if not (ud.get("path") and upd):
            reason = ("user_dir.path 未配置" if not ud.get("path")
                      else "user_profile_dir 未配置")
            self.add("T06.1", "fail", f"{reason}，无法定位环境包")
            for cid in ("T06.2", "T06.3", "T06.4"):
                self.add(cid, "skip", f"{reason}，跳过")
            for cid, field in (("T05.4", "rubrics_ref"), ("T05.5", "scoring_ref")):
                refs = [e.get(field) for e in evals if e.get(field)]
                if refs:
                    self.add(cid, "fail", f"{reason}，无法解析 {len(refs)} 个引用")
                else:
                    self.add(cid, "skip", f"{field} 未配置")
        if ud.get("path") and upd:
            env_rel = f"{upd}/{ud['path']}"
            stem = ud["path"].rstrip("/").split("/")[-1]

            @self.safe("T06.1")
            async def t06():
                names_obs = await self.obs_names(env_rel)
                self.add("T06.1", "pass" if names_obs else "fail",
                         f"{env_rel} 共 {len(names_obs)} 个条目" if names_obs
                         else f"OBS 上未找到 {env_rel}")
                # T05.4 / T05.5（编号序在 T06.2 之前）：引用文件存在 + 顶层键
                for cid, field in (("T05.4", "rubrics_ref"), ("T05.5", "scoring_ref")):
                    refs = [e.get(field) for e in evals if e.get(field)]
                    if not refs:
                        self.add(cid, "skip", f"{field} 未配置")
                        continue
                    bad_refs = []
                    for ref in refs:
                        if "#" not in ref or not ref.split("#", 1)[1].startswith("/"):
                            bad_refs.append(f"{ref!r} 非 <文件名>#/<指针> 形态")
                            continue
                        fname, pointer = ref.split("#", 1)
                        top = pointer.lstrip("/").split("/")[0]
                        if fname not in names_obs:
                            bad_refs.append(f"{fname} 不存在于 {env_rel}")
                            continue
                        try:
                            data = json.loads(await self.obs_text(f"{env_rel}/{fname}"))
                        except Exception as exc:
                            bad_refs.append(f"{fname} 不是合法 JSON: {exc}")
                            continue
                        if not isinstance(data, dict) or top not in data:
                            bad_refs.append(f"{fname} 缺失顶层键 {top}")
                    self.add(cid, "fail" if bad_refs else "pass",
                             "; ".join(bad_refs) if bad_refs
                             else f"{len(refs)} 个引用文件均含对应顶层键")
                if ud.get("profile_file"):
                    pf = ud["profile_file"]
                    if pf in names_obs:
                        json.loads(await self.obs_text(f"{env_rel}/{pf}"))
                        self.add("T06.2", "pass", f"{pf} 存在且为合法 JSON")
                    else:
                        self.add("T06.2", "fail", f"{pf} 不存在于 {env_rel}")
                else:
                    self.add("T06.2", "skip", "profile_file 未配置")
                if ud.get("map_file"):
                    mf = ud["map_file"]
                    mapping = {}
                    if mf in names_obs:
                        try:
                            mapping = json.loads(await self.obs_text(f"{env_rel}/{mf}"))
                            self.add("T06.3", "pass", "MAP 为合法 JSON")
                        except Exception as exc:
                            self.add("T06.3", "fail", f"{mf} 不是合法 JSON: {exc}")
                    else:
                        self.add("T06.3", "fail", f"{mf} 不存在于 {env_rel}")
                    # 数据盘目录 = {env_rel}/{stem}（与 user_dir.path 同名子目录），
                    # MAP key 是数据盘子目录下的相对路径
                    disk_names = await self.obs_names(f"{env_rel}/{stem}")
                    self.add("T06.4", "fail" if not disk_names else "pass",
                             f"未找到数据盘目录 {stem}" if not disk_names
                             else f"数据盘目录 {stem} 共 {len(disk_names)} 个条目")
                    miss_keys = [k for k in mapping
                                 if not any(n == k or n.startswith(k + "/")
                                            for n in disk_names)]
                    self.add("MAP", "fail" if miss_keys else "pass",
                             f"MAP key 缺失: {miss_keys}" if miss_keys
                             else f"{len(mapping)} 条映射均存在")
                else:
                    self.add("T06.3", "skip", "map_file 未配置")
                    disk_names = await self.obs_names(f"{env_rel}/{stem}") \
                        if stem in names_obs else set()
                    self.add("T06.4", "pass" if not disk_names else "warn",
                             "无数据盘，map_file 为空" if not disk_names
                             else "存在数据盘目录但 map_file 为空")
            await t06()

    async def _r01_models(self, client: httpx.AsyncClient) -> None:
        """R01：主 Agent / user_simulator / evaluator 模型与结构约束。"""
        cp = self.create_params
        upm_path = os.path.join(self.instance_dir, "user_proxy_model.json")
        upm = {}
        if os.path.isfile(upm_path):
            try:
                with open(upm_path, encoding="utf-8") as f:
                    upm = json.load(f) or {}
            except Exception as exc:
                self.add("R01.2", "fail", f"user_proxy_model.json 不是合法 JSON: {exc}")

        # R01.1 主模型
        @self.safe("R01.1")
        async def r01_1():
            base_url = cp.get("model_base_url") or ""
            model = cp.get("model_id") or ""
            key = cp.get("model_api_key") or ""
            if not base_url or not model:
                raise RuntimeError(
                    f"create_params 缺少 model_base_url/model_id: {base_url!r}/{model!r}")
            await self.probe_chat(client, base_url, key, model)
            self.add("R01.1", "pass", f"主模型 {model} 实打返回 200")

        await r01_1()

        # R01.2 user_simulator（文件存在性 + 实打）
        @self.safe("R01.2")
        async def r01_2():
            sim = upm.get("user_simulator")
            if not sim:
                self.add("R01.2", "fail", "user_simulator 未在 user_proxy_model.json 中定义")
            else:
                self.add("R01.2", "pass", "user_simulator 已定义")
                await self.probe_chat(client, sim.get("base_url") or "",
                                      sim.get("api_key") or "",
                                      sim.get("model") or "")
                self.add("R01.2", "pass", "user_simulator 实打返回 200")

        await r01_2()

        # R01.4：user_simulator 不得含 provider
        sim = upm.get("user_simulator") or {}
        self.add("R01.4", "fail" if ("provider" in sim) else "pass",
                 f"user_simulator 含 provider={sim.get('provider')!r}"
                 if "provider" in sim else "user_simulator 无 provider 字段")

        # R01.3 / R01.5：evaluate agent 键存在 + 实打 + provider 必填
        eval_agents = []
        task_input = str(((self.cfg.get("run_config") or {}).get("task")
                          or {}).get("task_input_path") or "")
        if os.path.isdir(task_input):
            for f in sorted(x for x in os.listdir(task_input) if x.endswith(".json")):
                try:
                    with open(os.path.join(task_input, f), encoding="utf-8") as fh:
                        c = json.load(fh)
                    for q in c.get("queries") or []:
                        if q.get("evaluate"):
                            eval_agents.append(q["evaluate"].get("agent_name"))
                except Exception:
                    continue
        if eval_agents:
            @self.safe("R01.3")
            async def r01_3():
                uniq = sorted(set(a for a in eval_agents if a))
                miss = [a for a in uniq if a not in upm]
                self.add("R01.3", "fail" if miss else "pass",
                         f"evaluate.agent_name 未定义: {miss}" if miss
                         else f"evaluate.agent_name {uniq} 均已定义")
                for a in uniq:
                    if a in upm:
                        ent = upm[a]
                        await self.probe_chat(client, ent.get("base_url") or "",
                                              ent.get("api_key") or "",
                                              ent.get("model") or "")
                        self.add("R01.3", "pass", f"{a} 实打返回 200")
            await r01_3()
            bad_prov = [a for a in set(eval_agents)
                        if a in upm and not (upm[a] or {}).get("provider")]
            self.add("R01.5", "fail" if bad_prov else "pass",
                     f"evaluator 条目缺少非空 provider 字段: {bad_prov}"
                     f"（平台约定取值 local-evaluator）" if bad_prov
                     else f"evaluator provider={ (upm.get(eval_agents[0]) or {}).get('provider')!r }")
        else:
            self.add("R01.3", "skip", "无 evaluate 块")
            self.add("R01.5", "skip", "无 evaluate 块")

    async def _r02_tools(self, client: httpx.AsyncClient) -> None:
        env = self._sandbox_env()

        @self.safe("R02.1")
        async def r02_1():
            url, key = env.get("SERPER_API_URL"), env.get("SERPER_API_KEY")
            if not url or not key:
                raise RuntimeError(f"sandbox.env 缺少 SERPER_API_URL/SERPER_API_KEY")
            resp = await client.post(
                f"{str(url).rstrip('/')}/search",
                headers={"Authorization": f"Bearer {key}"},
                json={"q": "openai", "num": 1})
            resp.raise_for_status()
            self.add("R02.1", "pass", "serper 实打返回 200")

        @self.safe("R02.2")
        async def r02_2():
            flag = str(env.get("IMAGE_READING", "")).lower()
            if flag != "on":
                if flag == "off":
                    self.add("R02.2", "skip",
                             "IMAGE_READING=off（显式关闭，不校验 VL）")
                else:
                    self.add("R02.2", "pass",
                             f"IMAGE_READING={flag!r}（未显式配置，平台默认 off，"
                             f"不校验 VL）")
                return
            missing = [k for k in ("VL_API_URL", "VL_API_KEY", "VL_MODEL_ID")
                       if not env.get(k)]
            if missing:
                raise RuntimeError(
                    f"IMAGE_READING=on 但缺少 {missing}；"
                    "本实例不使用图片理解时应显式置 IMAGE_READING=off")
            try:
                await self.probe_chat(client, env["VL_API_URL"], env["VL_API_KEY"],
                                      env["VL_MODEL_ID"])
            except Exception as exc:
                raise RuntimeError(
                    f"{exc!r}；本实例不使用图片理解时应显式置 IMAGE_READING=off")
            self.add("R02.2", "pass", "VL 实打返回 200")

        await r02_1()
        await r02_2()

    async def _r03_harness_version(self) -> None:
        @self.safe("R03.1")
        async def r03_1():
            cfg_id = self.create_params.get("harness_config_id")
            ver_id = self.create_params.get("harness_config_version_id")
            if not cfg_id or not ver_id:
                self.add("R03.1", "warn", "create_params 缺少 harness 配置标识")
                return
            latest = None
            if _PLATFORM_MODE:
                with get_connection() as conn:
                    row = conn.execute(
                        "SELECT MAX(id) AS m FROM harness_config_versions "
                        "WHERE config_id=? AND status='published'",
                        (cfg_id,)).fetchone()
                latest = row["m"] if row else None
            elif self.db_path:
                conn = sqlite3.connect(self.db_path)
                conn.row_factory = sqlite3.Row
                try:
                    row = conn.execute(
                        "SELECT MAX(id) AS m FROM harness_config_versions "
                        "WHERE config_id=? AND status='published'",
                        (cfg_id,)).fetchone()
                    latest = row["m"] if row else None
                finally:
                    conn.close()
            else:
                self.add("R03.1", "warn",
                         "独立模式未提供 --db-path，跳过 harness 版本比对")
                return
            self.add("R03.1", "pass" if latest == ver_id else "warn",
                     f"当前版本 id={ver_id}，最新已发布 id={latest}"
                     if latest != ver_id else f"版本 id={ver_id} 即最新已发布")

        await r03_1()

    def _r04_paths(self) -> None:
        cp = self.create_params
        bucket = (self.cfg.get("s3") or {}).get("bucket_name") or ""
        bucket_name = re.sub(r"^obs://", "", bucket).strip("/")
        bad = []
        for field in ("traj_save_path", "skill_dir", "user_config_dir",
                      "user_profile_dir", "agents_download_path"):
            val = cp.get(field)
            if not val:
                continue
            if str(val).startswith("obs://") or str(val).startswith(bucket_name):
                bad.append(field)
        self.add("R04.1", "fail" if bad else "pass",
                 f"{bad} 携带 obs:// 或桶前缀" if bad
                 else "路径均为桶内相对路径")
        # R04.2：skill 路径支持两种形态——桶内相对路径 / 沙箱内绝对路径；
        # 若为绝对路径，必须是合法的 Linux /... 或 Windows 盘符形态
        sd = str(cp.get("skill_dir") or "")
        if sd and (sd.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", sd)):
            ok = sd.startswith("/") or re.match(r"^[A-Za-z]:\\", sd)
            self.add("R04.2", "pass" if ok else "fail",
                     f"skill 路径为绝对路径形态: {sd!r}" if ok
                     else f"skill_download_path={sd!r} 既不是桶内相对路径，"
                          f"也不是合法的 Linux / Windows 绝对路径")
        else:
            self.add("R04.2", "pass", "skill 路径为桶内相对路径形态")

    def _r05_ttl(self) -> None:
        sb = self._sandbox()
        mt1, mt2 = sb.get("max_ttl_second"), sb.get("max_ttl_seconds")
        lease = sb.get("lease_ttl_seconds")

        def pos(v):
            return isinstance(v, int) and v > 0

        bad = [f for f, v in (("max_ttl_second", mt1), ("max_ttl_seconds", mt2))
               if not pos(v) or v < 1800]
        self.add("R05.1", "fail" if bad else "pass",
                 f"{bad} 必须为正整数且 >=1800" if bad
                 else f"max_ttl={mt1}/{mt2}（>=1800）")
        self.add("R05.2", "fail" if not (pos(lease) and lease >= 900) else "pass",
                 f"lease_ttl_seconds={lease!r} 必须 >=900" if not pos(lease) or lease < 900
                 else f"lease_ttl_seconds={lease}（>=900）")

    def _r06_windows(self) -> None:
        active = self.cfg.get("sandbox_active_key") or "x86_cpu"
        if "windows" not in str(active):
            self.add("R06.1", "skip", f"sandbox_active_key={active}（非 windows）")
            self.add("R06.2", "skip", f"sandbox_active_key={active}（非 windows）")
            return
        sb = self._sandbox().get("sandbox") or {}
        res = sb.get("resources") or {}

        def cpu(v):
            try:
                return float(str(v).rstrip("m"))
            except Exception:
                return 0.0

        req, lim = res.get("requests") or {}, res.get("limits") or {}
        problems = []
        if cpu(req.get("cpu", 0)) < 16:
            problems.append("requests.cpu")
        mem = str(req.get("memory", "0")).upper().rstrip("IG") if isinstance(
            req.get("memory"), str) else req.get("memory", 0)
        try:
            mem_f = float(re.sub(r"[^0-9.]", "", str(req.get("memory", "0"))) or 0)
        except Exception:
            mem_f = 0.0
        if mem_f < 32:
            problems.append("requests.memory")
        if cpu(lim.get("cpu", 0)) < cpu(req.get("cpu", 0)):
            problems.append("limits.cpu < requests.cpu")
        self.add("R06.1", "fail" if problems else "pass",
                 f"windows 沙箱低于下限: {problems}" if problems else "资源满足下限")
        env_names = {i.get("name") for i in (sb.get("env") or [])}
        need = {"WIN11_LEGACY_API_SECRET", "WIN11_GO_AGENT_VERSION",
                "WIN11_GO_AGENT_BUILD_SHA", "WIN11_GUEST_HTTP_PORTS"}
        missing = sorted(need - env_names)
        self.add("R06.2", "fail" if missing else "pass",
                 f"windows 沙箱 env 缺少 {missing}" if missing
                 else "windows env 变量齐全")

    # ---------- 输出 ----------
    def report_lines(self) -> list[str]:
        """统一报告（表格形式）：全量检测完成后，按 fail → warn → skip → pass
        分组、组内按校验点编号（T0→T06、MAP、R0→R06）排序。

        列宽策略：
        - status / check_id 列只含 ASCII（任何等宽环境恒对齐）；
        - 类别列内容来自固定集合，取本批最长类别定宽，CJK 按双宽（2 格）计——
          在 CJK=2×ASCII 的等宽环境（终端/编辑器/配置了 CJK 等宽字体的前端）
          下严格对齐。前端日志查看器默认字体（Cascadia/Fira + CJK 回退）中
          文格宽≈1.67×ASCII，类别列会在其中错位；配套修复为前端 .log-container
          增加 1:2 CJK 等宽字体（见技能 SKILL.md），或接受该列在前端仅供参考。"""
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        iid = os.path.basename(self.instance_dir)
        n = {s: sum(1 for r in self.results if r["status"] == s)
             for s in ("fail", "warn", "pass", "skip")}
        fails = self.fails()

        def pad_ascii(s: str, w: int) -> str:
            return s + " " * max(0, w - len(s))

        def disp_w(s: str) -> int:
            return sum(2 if ord(c) > 0x2E7F else 1 for c in s)

        def padw(s: str, w: int) -> str:
            return s + " " * max(0, w - disp_w(s))

        W_STATUS, W_ID = 6, 9
        # 类别为固定集合：取最长（本批出现过的）类别定宽
        W_CAT = max((disp_w(r["category"]) for r in self.results), default=4)

        def row(status: str, cid: str, cat: str, detail: str) -> str:
            return (f"| {pad_ascii(status, W_STATUS)} | {pad_ascii(cid, W_ID)} | "
                    f"{padw(cat, W_CAT)} | {detail}")

        sep = ("|" + "-" * (W_STATUS + 2) + "+" + "-" * (W_ID + 2) + "+"
               + "-" * (W_CAT + 2) + "|" + "-" * 40)

        lines = [
            f"{'=' * 24} 启动前门禁 {ts} 实例 {iid} {'=' * 24}",
            "列: status=状态(fail=阻断启动/warn=提示/pass=通过/skip=不适用)、"
            "check_id=校验点、类别、详情；汇总结论行 ✗=未通过、✓=通过",
            row("status", "check_id", "类别", "详情"),
            sep,
        ]
        for r in sorted(self.results,
                        key=lambda r: (STATUS_RANK[r["status"]], _order_key(r["id"]))):
            lines.append(row(r["status"], r["id"], r["category"], r["detail"]))
        lines.append(f"门禁汇总: {n['fail']} fail / {n['warn']} warn / "
                     f"{n['skip']} skip / {n['pass']} pass / {len(self.results)} 项")
        lines.append("门禁结论: ✗ 未通过，停止启动" if fails
                      else "门禁结论: ✓ 通过，继续启动")
        lines.append(f"{'=' * 24} 门禁结束 {'=' * 100}\n\n")
        return lines

    def write_main_log(self) -> str:
        output_dir = os.path.join(self.instance_dir, "outputs",
                                  Path(self.config_path).stem)
        logs_dir = os.path.join(output_dir, "logs")
        os.makedirs(logs_dir, exist_ok=True)
        log_path = os.path.join(logs_dir, "main.log")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write("\n".join(self.report_lines()) + "\n")
        return log_path


async def run_prestart_gate(inst: dict, config_path: str,
                            obsutil: str | None = None,
                            db_path: str | None = None,
                            sample_size: int | None = None) -> dict:
    """执行启动前门禁，返回 {"passed", "error_summary", "results", ...}。

    任一 gate fail → passed=False，调用方应置实例 failed 并停止启动；
    warning/skip 不阻断。校验点详情已由本函数写入实例 main.log。

    平台模式由 _prepare_and_launch 调用（inst 为 task_instances 行 dict，
    obsutil/db_path/sample_size 缺省取平台 settings / 平台 DB /
    环境变量 TASK_CONFIG_SAMPLE_SIZE）；独立模式经命令行对任意实例执行
    （见模块 docstring）。
    """
    gate = PrestartGate(inst, config_path, obsutil=obsutil, db_path=db_path,
                        sample_size=sample_size)
    try:
        await gate.run()
    except Exception as exc:  # 顶层兜底：门禁自身异常按未通过处理
        gate.add("GATE", "fail", f"门禁内部错误: {exc!r}")
    try:
        log_path = gate.write_main_log()
    except Exception as exc:
        log_path = f"(main.log 写入失败: {exc})"
    fails = gate.fails()
    summary = ""
    if fails:
        summary = ("启动前门禁未通过（"
                   + ", ".join(f"{r['id']}:{r['category']}" for r in fails)[:280]
                   + "），详情见 main.log")
    n = {s: sum(1 for r in gate.results if r["status"] == s)
         for s in ("fail", "warn", "pass", "skip")}
    return {"passed": not fails, "error_summary": summary,
            "fail_count": n["fail"], "warn_count": n["warn"],
            "skip_count": n["skip"], "pass_count": n["pass"],
            "total": len(gate.results),
            "results": gate.results, "log_path": log_path,
            "report_lines": gate.report_lines()}


def append_main_log(config_path: str, message: str) -> str:
    """向实例 main.log 追加文本（门禁接线层异常兜底用）。

    正常门禁结果由 PrestartGate.write_main_log 写入；本函数供接线层
    （_prepare_and_launch 的 except 分支）在门禁未能执行时，把异常同样
    落到实例 main.log，保证「门禁详情永远可在主日志追溯」。失败时返回 ""。
    """
    try:
        output_dir = os.path.join(str(Path(config_path).parent), "outputs",
                                  Path(config_path).stem)
        logs_dir = os.path.join(output_dir, "logs")
        os.makedirs(logs_dir, exist_ok=True)
        log_path = os.path.join(logs_dir, "main.log")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(message.rstrip("\n") + "\n")
        return log_path
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# 独立模式 CLI：对平台上任意已创建实例手工执行同一套启动前门禁
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(
        description="启动前门禁（独立模式）：对平台上任意实例执行启动前校验，"
                    "结果写终端与该实例 main.log；exit 0=通过 / 1=未通过")
    ap.add_argument("--config", required=True, help="实例 config.yaml 路径")
    cp_grp = ap.add_mutually_exclusive_group()
    cp_grp.add_argument("--create-params",
                        help="create_params JSON 文件路径或内联 JSON")
    cp_grp.add_argument("--instance-id",
                        help="实例 ID（配合 --db-path 从平台 DB 读取 create_params）")
    ap.add_argument("--db-path", default=None,
                    help="平台 platform.db 路径（--instance-id 取数 与 R03 版本比对用）")
    ap.add_argument("--obsutil", default=None,
                    help="obsutil 路径（缺省取环境变量 OBSUTIL_PATH 或 PATH）")
    ap.add_argument("--sample", type=int, default=None,
                    help="task.json 抽样数：默认 1（第 1 个）；0=全量（特殊情况用）")
    args = ap.parse_args()

    cp_raw = args.create_params or ""
    if args.instance_id:
        if not args.db_path:
            raise SystemExit("--instance-id 须配合 --db-path 使用")
        conn = sqlite3.connect(args.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT create_params, config_path FROM task_instances WHERE id=?",
                (args.instance_id,)).fetchone()
        finally:
            conn.close()
        if not row or not row["create_params"]:
            raise SystemExit(f"DB 中未找到实例 {args.instance_id} 的 create_params")
        cp_raw = row["create_params"]
        config_path = args.config or row["config_path"]
    else:
        p = Path(cp_raw)
        if p.is_file():
            cp_raw = p.read_text(encoding="utf-8")
        if not cp_raw.strip().startswith("{"):
            raise SystemExit("--create-params 须为 JSON 文件或内联 JSON，"
                              "或改用 --instance-id --db-path")
        config_path = args.config

    gate = asyncio.run(run_prestart_gate({"create_params": cp_raw}, config_path,
                                         obsutil=args.obsutil,
                                         db_path=args.db_path,
                                         sample_size=args.sample))
    # 终端输出与 main.log 同一份统一报告（fail→warn→skip→pass 排序 + 符号标识）
    for line in gate["report_lines"]:
        print(line)
    print(f"详情已写入: {gate['log_path']}")
    return 0 if gate["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
