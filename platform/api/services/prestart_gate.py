#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动前门禁：平台启动链路的强制校验（`api.services.prestart_gate`）。

`_prepare_and_launch` 在实例准备完成后、拉起 hive.py 之前调用
`run_prestart_gate(inst, config_path)`：校验材料包（T0 / T01–T06，抽样口径）
与运行配置（R01–R06）；任一 gate fail → 实例置 failed、不拉起沙箱。
校验点按执行顺序**流式**写入实例 `outputs/config/logs/main.log`（经 logging
FileHandler，fail=ERROR / warn=WARNING / pass·skip=INFO），末尾统一汇总计数与
失败点清单（按校验点编号排序），供用户逐项更正。skip 不计失败、warning 不阻断；
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path

import httpx
import yaml

from ..core.config import settings
from ..core.database import get_connection
from ..services.obs_path import strip_bucket
from ..services.proxy import normalize_base_url

logger = logging.getLogger(__name__)

PROBE_TIMEOUT = 5.0

# 校验点状态 → 日志级别与符号（add() 经 logger.log 按级别写入 main.log）
STATUS_LEVEL = {"fail": logging.ERROR, "warn": logging.WARNING,
                "pass": logging.INFO, "skip": logging.INFO}
STATUS_SYMBOL = {"fail": "✗", "warn": "⚠", "pass": "✓", "skip": "–"}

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

# Windows 沙箱必须注入的 env 变量名（R06.2）
WIN_ENV_REQUIRED = {"WIN11_LEGACY_API_SECRET", "WIN11_GO_AGENT_VERSION",
                    "WIN11_GO_AGENT_BUILD_SHA", "WIN11_GUEST_HTTP_PORTS"}


# ---------------------------------------------------------------------------
# 流式表格版式（main.log 结果行为对齐表格：时间 | 状态 | 校验点 | 类别 | 详情）
# 列宽口径：时间/校验点列只含 ASCII（任何等宽环境恒对齐）；状态列为「符号+ASCII」
# 且每行恰一个符号，各数据行整体一致偏移、互相恒对齐；类别为固定集合，按全部
# 类别的最大显示宽定列；详情在行尾不定宽。CJK 与状态符号均按双宽（2 格）计。
# ---------------------------------------------------------------------------
def _disp_w(s: str) -> int:
    """显示宽度：CJK 与状态符号计 2 格，其余计 1 格（等宽环境下与 ASCII 对齐）。"""
    return sum(2 if ord(c) > 0x2E7F or c in _STATUS_SYMS else 1
               for c in s)


def _pad(s: str, w: int) -> str:
    """按显示宽度右补空格到 w 格。"""
    return s + " " * max(0, w - _disp_w(s))


_STATUS_SYMS = frozenset(STATUS_SYMBOL.values())

_W_TIME, _W_STATUS, _W_ID = 8, 7, 6
_W_CAT = max(_disp_w(c) for c in CHECK_CATEGORY.values())
_TABLE_HEADER = (f"| {_pad('时间', _W_TIME)} | {_pad('状态', _W_STATUS)} | "
                 f"{_pad('校验点', _W_ID)} | {_pad('类别', _W_CAT)} | 详情")
_TABLE_SEP = ("|" + "|".join("-" * (w + 2)
                             for w in (_W_TIME, _W_STATUS, _W_ID, _W_CAT))
              + "|" + "-" * 40)


# ---------------------------------------------------------------------------
# 通用小工具（模块级，无状态，供各校验点复用）
# ---------------------------------------------------------------------------
def parse_json(text: str):
    """解析 JSON 文本 → (data, error)，成功时 error 为空串。"""
    try:
        return json.loads(text), ""
    except Exception as exc:
        return None, str(exc)


def read_json(path: str):
    """读取 JSON 文件 → (data, error)，成功时 error 为空串。"""
    try:
        with open(path, encoding="utf-8") as f:
            return parse_json(f.read())
    except Exception as exc:
        return None, str(exc)


def missing_fields(obj: dict, fields) -> list[str]:
    """obj 中取值为空（falsy）的字段名列表。"""
    return [f for f in fields if not obj.get(f)]


def split_pointer_ref(ref: str):
    """解析 `<文件名>#/<指针>` 引用 → (文件名, 顶层键)；形态不合法返回 None。"""
    if "#" not in ref:
        return None
    fname, pointer = ref.split("#", 1)
    if not fname or not pointer.startswith("/"):
        return None
    return fname, pointer.lstrip("/").split("/")[0]


def cpu_cores(v) -> float:
    """CPU 量归一（"16"→16.0；"16000m" 去尾 m 后按数值参与比较）。"""
    try:
        return float(str(v).rstrip("m"))
    except Exception:
        return 0.0


def memory_gb(v) -> float:
    """内存量归一为 GB 数值（'32Gi' / '32G' / 32 → 32.0）。"""
    try:
        return float(re.sub(r"[^0-9.]", "", str(v)) or 0)
    except Exception:
        return 0.0


def _order_key(cid: str) -> tuple:
    """校验点编号序：T0.1 < T01.1 < … < T06.4 < R01.1 < … < R06.2 < GATE。"""
    if cid == "GATE":
        return (3, 0, 0)
    m = re.match(r"^([TR])(\d+)\.(\d+)$", cid)
    if m:
        return (0 if m.group(1) == "T" else 1, int(m.group(2)), int(m.group(3)))
    return (2, 0, 0)


def _main_log_path(config_path: str) -> str:
    """实例 main.log 路径：<config.yaml 所在目录>/outputs/<config 名>/logs/main.log。"""
    return os.path.join(str(Path(config_path).parent), "outputs",
                        Path(config_path).stem, "logs", "main.log")


class PrestartGate:
    """单实例启动前门禁：结果收集 + 校验点按执行顺序流式写 main.log + 末尾汇总。"""

    def __init__(self, inst: dict, config_path: str):
        self.config_path = config_path
        self.instance_dir = str(Path(config_path).parent)
        self.instance_id = os.path.basename(self.instance_dir)
        self.results: list[dict] = []
        # 实例专属 logger：独立 Logger（不进全局注册表，门禁结束即回收）
        # + FileHandler 追加写 main.log；失败退化为 NullHandler（仅内存收集）
        self.main_log = _main_log_path(config_path)
        self._log = logging.Logger(f"prestart_gate.{self.instance_id}",
                                   logging.INFO)
        try:
            os.makedirs(os.path.dirname(self.main_log), exist_ok=True)
            handler = logging.FileHandler(self.main_log, mode="a",
                                          encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._log.addHandler(handler)
            self._log_ok = True
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._log.info(
                f"{'=' * 24} 启动前门禁 {ts} 实例 {self.instance_id} {'=' * 24}\n"
                f"{_TABLE_HEADER}\n{_TABLE_SEP}")
        except Exception as exc:
            self._log.addHandler(logging.NullHandler())
            self._log_ok = False
            logger.warning("实例 %s main.log 打开失败，校验结果仅保留在内存: %r",
                           self.instance_id, exc)
        # obsutil：优先平台 settings，其次环境变量，最后 PATH
        self.obsutil = (getattr(settings, "OBSUTIL_PATH", None)
                        or os.environ.get("OBSUTIL_PATH", "obsutil"))
        # task.json 抽样：默认 1（同批同模板）；0=全量（TASK_CONFIG_SAMPLE_SIZE）
        try:
            self.sample_size = max(0, int(
                os.environ.get("TASK_CONFIG_SAMPLE_SIZE", "1")))
        except ValueError:
            self.sample_size = 1
        # create_params：兼容 JSON 字符串与 dict 两种形态
        self.create_params: dict = {}
        raw = inst.get("create_params") if isinstance(inst, dict) else None
        if isinstance(raw, dict):
            self.create_params = raw
        elif raw:
            data, err = parse_json(str(raw))
            if err or not isinstance(data, dict):
                self.add("GATE", "fail",
                         f"create_params 不是合法 JSON: {err or '非 JSON 对象'}")
            else:
                self.create_params = data
        try:
            with open(config_path, encoding="utf-8") as f:
                self.cfg = yaml.safe_load(f) or {}
        except Exception as exc:
            self.cfg = {}
            self.add("GATE", "fail", f"实例 config.yaml 读取失败: {exc}")

    # ---------- 基础设施：结果收集 + 流式输出 ----------
    @staticmethod
    def _format_line(result: dict) -> str:
        """单条校验点结果 → 表格行（时间 | 状态 | 校验点 | 类别 | 详情，流式对齐）。"""
        ts = datetime.now().strftime("%H:%M:%S")
        sym = STATUS_SYMBOL.get(result["status"], "?")
        status_cell = _pad(f"{sym} {result['status']}", _W_STATUS)
        return (f"| {ts:<{_W_TIME}} | {status_cell} | "
                f"{result['id']:<{_W_ID}} | "
                f"{_pad(result['category'], _W_CAT)} | {result['detail']}")

    def add(self, cid: str, status: str, detail: str = "") -> None:
        """记录一个校验点结果，并按其状态对应级别经 logging 流式写入 main.log。"""
        result = {"id": cid, "category": CHECK_CATEGORY.get(cid, "启动前门禁"),
                  "status": status, "detail": detail}
        self.results.append(result)
        self._log.log(STATUS_LEVEL[status], self._format_line(result))

    def check(self, cid: str, ok: bool, fail_detail: str = "",
              pass_detail: str = "", fail_status: str = "fail") -> None:
        """通用校验点：ok 时 pass，否则 fail（或 fail_status 指定的状态）。

        pass_detail 省略时沿用 fail_detail（详情与成败无关的校验点只需一份文案）。
        """
        self.add(cid, "pass" if ok else fail_status,
                 (pass_detail or fail_detail) if ok else fail_detail)

    async def _guard(self, cid: str, coro) -> None:
        """执行校验点协程：异常记为该点 fail，不中断后续检测。"""
        try:
            await coro
        except Exception as exc:
            logger.warning("校验点 %s 执行异常: %r", cid, exc)
            self.add(cid, "fail", f"执行报错: {exc!r}")

    def fails(self) -> list[dict]:
        return [r for r in self.results if r["status"] == "fail"]

    # ---------- config.yaml 派生值 ----------
    def _sandbox(self) -> dict:
        active = self.cfg.get("sandbox_active_key") or "x86_cpu"
        return (self.cfg.get("sandbox") or {}).get(active) or {}

    def _sandbox_env(self) -> dict:
        sb = self._sandbox().get("sandbox") or {}
        return {item.get("name"): item.get("value")
                for item in (sb.get("env") or []) if item.get("name")}

    def _task_input_dir(self) -> str:
        return str(((self.cfg.get("run_config") or {}).get("task")
                    or {}).get("task_input_path") or "")

    def _read_task_configs(self, task_input: str) -> list[tuple]:
        """列出并解析 task_input 下全部 task.json → [(文件名, 配置|None, 错误)]。"""
        if not os.path.isdir(task_input):
            return []
        out = []
        for f in sorted(x for x in os.listdir(task_input) if x.endswith(".json")):
            cfg, err = read_json(os.path.join(task_input, f))
            out.append((f, cfg, err))
        return out

    # ---------- obsutil ----------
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

    def _bucket(self) -> str:
        return (self.cfg.get("s3") or {}).get("bucket_name") or ""

    async def _obs_call(self, op: str, key: str) -> str:
        rc, out = await self._obs(op, f"{self._bucket()}/{key}")
        if rc != 0:
            raise RuntimeError(f"obsutil {op} {key} 失败: {out.strip()[:200]}")
        return out

    async def obs_names(self, key: str) -> set:
        """ls 列表中的相对名集合（文件与目录，嵌套对象也算其顶层目录存在）。"""
        out = await self._obs_call("ls", key)
        names = {m.group(1).rstrip("/")
                 for m in re.finditer(rf"{re.escape(key)}/(\S+)", out)}
        return names | {n.split("/", 1)[0] for n in names if "/" in n}

    async def obs_text(self, key: str) -> str:
        return await self._obs_call("cat", key)

    # ---------- 模型探测 ----------
    @staticmethod
    def _probe_protocols(api_type: str) -> list[str]:
        """按 api_type 决定尝试顺序；未指定则先 anthropic 再 openai。

        与 routers.harness_meta._probe_protocols 同规则（避免 services → routers 反向依赖，
        这里复制一份）。子串 + 忽略大小写匹配：openjiuwen 的选项值是 Anthropic/OpenAI，
        其余 harness 是 anthropic-messages/openai-completions。
        """
        text = (api_type or "").strip().lower()
        if "anthropic" in text:
            return ["anthropic"]
        if "openai" in text:
            return ["openai"]
        return ["anthropic", "openai"]

    @staticmethod
    def _probe_payload(proto: str, base: str, model: str, api_key: str) -> tuple:
        """返回 (url, headers, json_body)。base 已 normalize（无 /v1 后缀）。"""
        body = {"model": model, "max_tokens": 16,
                "messages": [{"role": "user", "content": "回复 OK 就行"}]}
        if proto == "anthropic":
            return (
                f"{base}/v1/messages",
                {"x-api-key": api_key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
                body,
            )
        return (
            f"{base}/v1/chat/completions",
            {"Authorization": f"Bearer {api_key}", "content-type": "application/json"},
            body,
        )

    async def probe_chat(self, client: httpx.AsyncClient, base_url: str,
                         api_key: str, model: str, api_type: str = "") -> None:
        """与平台「验证模型」同逻辑：按 api_type 决定协议顺序实打。

        每协议一次；网络错误 / HTTP 非 2xx / 响应非 JSON 都吞掉进下一协议。
        所有协议都失败时把每次失败的汇总文本作为 RuntimeError 抛出。
        base_url 用 normalize_base_url 剥尾斜杠与 /v1，由 _probe_payload 补回协议子路径。
        """
        base = normalize_base_url(base_url)
        protocols = self._probe_protocols(api_type)
        errors: list[str] = []
        for proto in protocols:
            url, headers, body = self._probe_payload(proto, base, model, api_key)
            try:
                resp = await client.post(url, headers=headers, json=body)
            except Exception as exc:
                errors.append(f"[{proto}] {url}: {type(exc).__name__}: {exc}")
                continue
            if resp.status_code // 100 != 2:
                errors.append(
                    f"[{proto}] {url}: HTTP {resp.status_code} {resp.text[:200]}")
                continue
            try:
                resp.json()
            except Exception as exc:
                errors.append(
                    f"[{proto}] {url}: 响应不是合法 JSON {type(exc).__name__}: {exc} "
                    f"body={resp.text[:200]!r}")
                continue
            return
        raise RuntimeError("; ".join(errors) or "model probe failed")

    async def _probe_ok(self, client: httpx.AsyncClient, cid: str,
                        base_url: str, api_key: str, model: str,
                        label: str, api_type: str = "") -> None:
        """实打一个模型；通过时给 cid 记 pass（异常交给 _guard 记 fail）。"""
        await self.probe_chat(client, base_url, api_key, model, api_type=api_type)
        self.add(cid, "pass", f"{label} 实打返回 200")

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
        """T0 / T01–T06（材料包抽样口径：默认首个 task.json，0=全量）。"""
        task_input = self._task_input_dir()
        cp = self.create_params
        entries = self._read_task_configs(task_input)
        files = [f for f, _, _ in entries]

        # T0.1：目录非空；T0.2：抽样解析（默认第 1 个，同批同模板；0=全量）
        self.check("T0.1", bool(files), f"{task_input} 下未找到 task.json",
                   f"{task_input} 共 {len(files)} 个 task.json")
        n_sample = len(files) if self.sample_size == 0 \
            else min(self.sample_size, len(files))
        sampled = entries[:n_sample]
        bad = [f"{f}: {err}" for f, c, err in sampled if err]
        parsed = [(f, c) for f, c, err in sampled if c is not None]
        sampled_names = ", ".join(f for f, _, _ in sampled)
        self.check("T0.2", not bad, "; ".join(bad)[:300],
                   f"抽样 {len(parsed)}/{len(files)} 个 task.json 均可解析"
                   f"（{'全量' if self.sample_size == 0 else '默认抽 1 个，特殊情况可全量'}）"
                   f"；抽到: {sampled_names}")
        if not parsed:
            return

        cfg = parsed[0][1]
        agents = cfg.get("agents") or []
        names = [a.get("name") for a in agents]
        queries = cfg.get("queries") or []
        input_dir = cfg.get("input_dir") or {}
        ud = input_dir.get("user_dir") or {}
        evals = [q.get("evaluate") for q in queries if q.get("evaluate")]

        # ---- T01：顶层字段 ----
        system = cfg.get("system")
        self.check("T01.1",
                   isinstance(system, dict) and bool((system or {}).get("platform")),
                   "system 必须是对象且含 platform", "system 含 platform")
        missing = [f for f in ("harness_type", "gateway_ws_url", "gateway_timeout")
                   if f not in cfg]
        self.check("T01.2", not missing, f"缺少 {missing}", "顶层通信字段齐全")
        badt = [f for f, t in (("input_dir", dict), ("agents", list),
                               ("queries", list))
                if not isinstance(cfg.get(f), t)]
        self.check("T01.3", not badt, f"类型错误: {badt}", "容器类型正确")

        # ---- T02.1 / T02.2：agent md 引用与文件存在性 ----
        md_agents = [(i, a) for i, a in enumerate(agents) if a.get("config")]
        if md_agents:
            agent_dir = input_dir.get("agent_dir")
            self.check("T02.1", bool(agent_dir),
                       f"agents{[i for i, _ in md_agents]} 引用 md，"
                       f"agent_dir={agent_dir!r} 缺失",
                       f"agent_dir={agent_dir!r}")
            md_files = sorted({m for _, a in md_agents for m in a["config"]})

            async def t02_2():
                rel = cp.get("agent_dir") or ""
                if not rel:
                    self.add("T02.2", "fail",
                             "agents_download_path 为空，无法校验 md 存在性")
                    return
                listing = await self.obs_names(rel)
                miss = [m for m in md_files if m not in listing]
                self.check("T02.2", not miss, f"md 不存在于 {rel}: {miss}",
                           f"{len(md_files)} 个 md 文件均存在")
            await self._guard("T02.2", t02_2())
        else:
            self.add("T02.1", "pass", "无 md 引用")
            self.add("T02.2", "pass", "无 md 引用，不适用")

        # ---- T02.3 / T02.4：技能引用与存在性 ----
        skills_needed = sorted({s for a in agents for s in (a.get("skills") or [])})
        skill_dir = input_dir.get("skill_dir")
        if skills_needed:
            self.check("T02.3", bool(skill_dir),
                       f"引用技能 {skills_needed}，skill_dir={skill_dir!r}",
                       f"skill_dir={skill_dir!r}")

            async def t02_4():
                rel = cp.get("skill_dir") or ""
                listing = await self.obs_names(rel)
                miss = [s for s in skills_needed if s not in listing]
                self.check("T02.4", not miss, f"技能不存在于 {rel}: {miss}",
                           f"{len(skills_needed)} 个技能均存在")
            await self._guard("T02.4", t02_4())
        else:
            self.add("T02.3", "pass", "无技能引用")
            self.add("T02.4", "skip", "无技能引用，不适用")

        # ---- T02.5 / T02.6：name 唯一与 model 为空 ----
        dup = len(names) != len(set(names)) or not all(names)
        self.check("T02.5", not dup, "agent name 为空或重复",
                   "agent name 唯一非空")
        has_model = [i for i, a in enumerate(agents) if a.get("model")]
        self.check("T02.6", not has_model, f"agents{has_model}.model 应为空",
                   "agents[].model 为空", fail_status="warn")

        # ---- T03：queries ----
        bad_ref = [i for i, q in enumerate(queries)
                  if q.get("agent_name") not in names]
        self.check("T03.1", not bad_ref,
                   f"queries{bad_ref}.agent_name 未声明", "均已声明")
        empty = [f"queries[{i}].{f}" for i, q in enumerate(queries)
                 for f in missing_fields(q, ("agent_name", "session_name", "text"))]
        self.check("T03.2", not empty, f"缺少 {empty}", "query 三要素齐全")

        # ---- T04：simulator ----
        if any(q.get("use_simulator") for q in queries):
            self.check("T04.1", (cfg.get("user_max_turn") or 0) > 1,
                       f"user_max_turn={cfg.get('user_max_turn')!r} 必须 >1")
            self.check("T04.2",
                       cfg.get("simulator_config") == "configs/user_proxy_model.json",
                       f"simulator_config={cfg.get('simulator_config')!r}")
        else:
            self.add("T04.1", "skip", "未启用 use_simulator")
            self.add("T04.2", "skip", "未启用 use_simulator")

        # ---- T05.1–T05.3：evaluate 块 ----
        if evals:
            bad_agent = [e.get("agent_name") for e in evals
                         if e.get("agent_name") not in names]
            self.check("T05.1", not bad_agent, f"未声明: {bad_agent}",
                       "评估 agent 已声明")
            miss = [f for e in evals for f in missing_fields(
                e, ("agent_name", "session_name", "eval_step", "to_simulator"))]
            self.check("T05.2", not miss, f"evaluate 缺少 {miss}", "必需字段齐全")
            no_rub = [i for i, e in enumerate(evals)
                      if not (e.get("rubrics") or e.get("rubrics_ref"))]
            self.check("T05.3", not no_rub, f"evaluate{no_rub} 缺少 rubrics",
                       "rubrics/rubrics_ref 存在")
        else:
            for cid in ("T05.1", "T05.2", "T05.3"):
                self.add(cid, "skip", "无 evaluate 块")

        # ---- T05.4-5 / T06（OBS：user_profile_download_path） ----
        # 每个校验点必输出一行：
        #   - user_dir.path 未配置（用户主动不引用环境包）→ T06.x 全 skip，T05.4/5 按引用决定
        #   - user_profile_dir 未配置（平台登记缺失）→ T06.1 fail，T06.2/3/4 按依赖 skip
        # （编号序：T05.4 → T06.4）
        upd = cp.get("user_profile_dir") or ""
        if not (ud.get("path") and upd):
            no_user_dir = not ud.get("path")
            reason = ("user_dir.path 未配置" if no_user_dir
                      else "user_profile_dir 未配置")
            for cid, field in (("T05.4", "rubrics_ref"), ("T05.5", "scoring_ref")):
                refs = [e.get(field) for e in evals if e.get(field)]
                # user_dir.path 未配置但 evaluate 里引用了 rubrics_ref/scoring_ref：
                # 引用是 task.json 显式声明的，必然依赖环境包，仍按 fail 报；
                # 无引用则 skip。
                self.add(cid, "fail" if refs else "skip",
                         f"{reason}，无法解析 {len(refs)} 个引用"
                         if refs else f"{field} 未配置")
            if no_user_dir:
                self.add("T06.1", "skip", "user_dir.path 未配置，任务不引用环境包")
            else:
                self.add("T06.1", "fail", f"{reason}，无法定位环境包")
            for cid in ("T06.2", "T06.3", "T06.4"):
                self.add(cid, "skip", f"{reason}，跳过")
        if ud.get("path") and upd:
            env_rel = f"{upd}/{ud['path']}"
            stem = ud["path"].rstrip("/").split("/")[-1]
            # T06.1 语义：user_dir.path 首段（如 environments）必须存在于
            # obs_bucket/{user_profile_download_path}/ 下。首段即 ud.path 按 '/' 切的首段。
            first_seg = ud["path"].lstrip("/").split("/", 1)[0]
            first_seg_rel = f"{upd}/{first_seg}" if first_seg else ""

            async def t06():
                names_obs = await self.obs_names(env_rel)
                # T05.4 / T05.5（编号序在 T06 之前）：引用文件存在 + 顶层键
                for cid, field in (("T05.4", "rubrics_ref"),
                                   ("T05.5", "scoring_ref")):
                    refs = [e.get(field) for e in evals if e.get(field)]
                    if not refs:
                        self.add(cid, "skip", f"{field} 未配置")
                        continue
                    bad_refs = self._check_pointer_refs(refs, names_obs, env_rel)
                    self.check(cid, not bad_refs, "; ".join(bad_refs),
                               f"{len(refs)} 个引用文件均含对应顶层键")
                # T06.1：user_dir.path 首段在 obs_bucket/{upd}/ 下存在
                first_seg_names = await self.obs_names(first_seg_rel) \
                    if first_seg_rel else set()
                self.check("T06.1", bool(first_seg_names),
                           f"OBS 上未找到首段目录 {first_seg_rel}",
                           f"首段 {first_seg_rel} 存在，共 {len(first_seg_names)} 个条目")
                # T06.2：画像 JSON
                pf = ud.get("profile_file")
                if not pf:
                    self.add("T06.2", "skip", "profile_file 未配置")
                elif pf not in names_obs:
                    self.add("T06.2", "fail", f"{pf} 不存在于 {env_rel}")
                else:
                    _, err = parse_json(await self.obs_text(f"{env_rel}/{pf}"))
                    self.check("T06.2", not err, f"{pf} 不是合法 JSON: {err}",
                               f"{pf} 存在且为合法 JSON")
                # T06.3（MAP JSON 合法性）/ T06.4（数据盘目录存在性）
                if ud.get("map_file"):
                    await self._t06_disk(ud["map_file"], env_rel, stem, names_obs)
                else:
                    self.add("T06.3", "skip", "map_file 未配置")
                    disk_names = await self.obs_names(f"{env_rel}/{stem}") \
                        if stem in names_obs else set()
                    self.check("T06.4", not disk_names,
                               "存在数据盘目录但 map_file 为空",
                               "无数据盘，map_file 为空", fail_status="warn")
            await self._guard("T06.1", t06())

    async def _check_pointer_refs(self, refs: list, names_obs: set,
                                  env_rel: str) -> list[str]:
        """校验 `<文件名>#/<指针>` 引用串 → 问题文案列表（空 = 全部通过）。"""
        bad_refs = []
        for ref in refs:
            pr = split_pointer_ref(str(ref))
            if pr is None:
                bad_refs.append(f"{ref!r} 非 <文件名>#/<指针> 形态")
                continue
            fname, top = pr
            if fname not in names_obs:
                bad_refs.append(f"{fname} 不存在于 {env_rel}")
                continue
            data, err = parse_json(await self.obs_text(f"{env_rel}/{fname}"))
            if err:
                bad_refs.append(f"{fname} 不是合法 JSON: {err}")
            elif not isinstance(data, dict) or top not in data:
                bad_refs.append(f"{fname} 缺失顶层键 {top}")
        return bad_refs

    async def _t06_disk(self, mf: str, env_rel: str, stem: str,
                        names_obs: set) -> None:
        """T06.3：MAP JSON 存在且合法；T06.4：数据盘目录存在。

        数据盘目录 = {env_rel}/{stem}（与 user_dir.path 同名子目录）。
        """
        if mf not in names_obs:
            self.add("T06.3", "fail", f"{mf} 不存在于 {env_rel}")
        else:
            _, err = parse_json(await self.obs_text(f"{env_rel}/{mf}"))
            self.check("T06.3", not err, f"{mf} 不是合法 JSON: {err}",
                       "MAP 为合法 JSON")
        disk_names = await self.obs_names(f"{env_rel}/{stem}")
        self.check("T06.4", bool(disk_names), f"未找到数据盘目录 {stem}",
                   f"数据盘目录 {stem} 共 {len(disk_names)} 个条目")

    async def _r01_models(self, client: httpx.AsyncClient) -> None:
        """R01：主 Agent / user_simulator / evaluator 模型与结构约束。"""
        cp = self.create_params
        upm_path = os.path.join(self.instance_dir, "user_proxy_model.json")
        upm: dict = {}
        if os.path.isfile(upm_path):
            upm, err = read_json(upm_path)
            if err:
                self.add("R01.2", "fail",
                         f"user_proxy_model.json 不是合法 JSON: {err}")
                upm = {}

        async def r01_1():
            base_url = cp.get("model_base_url") or ""
            model = cp.get("model_id") or ""
            if not base_url or not model:
                raise RuntimeError(f"create_params 缺少 model_base_url/"
                                   f"model_id: {base_url!r}/{model!r}")
            await self._probe_ok(client, "R01.1", base_url,
                                 cp.get("model_api_key") or "", model,
                                 f"主模型 {model}",
                                 api_type=cp.get("model_api_type") or "")
        await self._guard("R01.1", r01_1())

        async def r01_2():
            sim = upm.get("user_simulator")
            if not sim:
                self.add("R01.2", "fail",
                         "user_simulator 未在 user_proxy_model.json 中定义")
                return
            self.add("R01.2", "pass", "user_simulator 已定义")
            await self._probe_ok(client, "R01.2", sim.get("base_url") or "",
                                 sim.get("api_key") or "", sim.get("model") or "",
                                 "user_simulator",
                                 api_type=sim.get("api") or sim.get("api_type") or "")
        await self._guard("R01.2", r01_2())

        # R01.3：evaluate agent 键存在 + 实打
        eval_agents = [q["evaluate"].get("agent_name")
                       for _, c, _ in self._read_task_configs(self._task_input_dir())
                       if c for q in c.get("queries") or [] if q.get("evaluate")]
        if eval_agents:
            async def r01_3():
                uniq = sorted(set(a for a in eval_agents if a))
                miss = [a for a in uniq if a not in upm]
                self.check("R01.3", not miss,
                           f"evaluate.agent_name 未定义: {miss}",
                           f"evaluate.agent_name {uniq} 均已定义")
                for a in uniq:
                    if a in upm:
                        ea = upm[a] or {}
                        await self._probe_ok(
                            client, "R01.3", ea.get("base_url") or "",
                            ea.get("api_key") or "",
                            ea.get("model") or "", a,
                            api_type=ea.get("api") or ea.get("api_type") or "")
            await self._guard("R01.3", r01_3())
        else:
            self.add("R01.3", "skip", "无 evaluate 块")

        # R01.4：user_simulator 不得含 provider
        sim = upm.get("user_simulator") or {}
        self.check("R01.4", "provider" not in sim,
                   f"user_simulator 含 provider={sim.get('provider')!r}",
                   "user_simulator 无 provider 字段")

        # R01.5：evaluator provider 必填
        if eval_agents:
            bad_prov = [a for a in set(eval_agents)
                        if a in upm and not (upm[a] or {}).get("provider")]
            self.check("R01.5", not bad_prov,
                       f"evaluator 条目缺少非空 provider 字段: {bad_prov}"
                       "（平台约定取值 local-evaluator）",
                       f"evaluator provider="
                       f"{(upm.get(eval_agents[0]) or {}).get('provider')!r}")
        else:
            self.add("R01.5", "skip", "无 evaluate 块")

    async def _r02_tools(self, client: httpx.AsyncClient) -> None:
        """R02：serper / image-reading（VL）工具凭证连通性。"""
        env = self._sandbox_env()

        async def r02_1():
            url, key = env.get("SERPER_API_URL"), env.get("SERPER_API_KEY")
            if not url or not key:
                raise RuntimeError(
                    "sandbox.env 缺少 SERPER_API_URL/SERPER_API_KEY")
            # serper 偶发 ReadTimeout / 上游 5xx，重试 3 次更稳妥；
            # 4xx 凭证/参数错误不重试，直接报错。
            target = f"{str(url).rstrip('/')}/search"
            headers = {"Authorization": f"Bearer {key}"}
            body = {"q": "openai", "num": 1}
            last_exc: Exception | None = None
            for attempt in range(3):
                try:
                    resp = await client.post(target, headers=headers, json=body)
                    resp.raise_for_status()
                    self.add("R02.1", "pass",
                             f"serper 实打返回 200（第 {attempt + 1} 次）")
                    return
                except (httpx.TimeoutException, httpx.ConnectError) as exc:
                    last_exc = exc
                except httpx.HTTPStatusError as exc:
                    if 500 <= exc.response.status_code < 600:
                        last_exc = exc
                    else:
                        # 4xx 凭证 / 参数错误：不重试，直接抛出
                        raise
            raise last_exc if last_exc else RuntimeError("serper probe failed")
        await self._guard("R02.1", r02_1())

        async def r02_2():
            flag = str(env.get("IMAGE_READING", "")).lower()
            if flag != "on":
                if flag == "off":
                    self.add("R02.2", "skip",
                             "IMAGE_READING=off（显式关闭，不校验 VL）")
                else:
                    self.add("R02.2", "pass",
                             f"IMAGE_READING={flag!r}（未显式配置，平台默认 off，"
                             "不校验 VL）")
                return
            missing = missing_fields(env, ("VL_API_URL", "VL_API_KEY",
                                            "VL_MODEL_ID"))
            if missing:
                raise RuntimeError(
                    f"IMAGE_READING=on 但缺少 {missing}；"
                    "本实例不使用图片理解时应显式置 IMAGE_READING=off")
            try:
                await self.probe_chat(client, env["VL_API_URL"],
                                      env["VL_API_KEY"], env["VL_MODEL_ID"])
            except Exception as exc:
                raise RuntimeError(
                    f"{exc!r}；本实例不使用图片理解时应显式置 IMAGE_READING=off")
            self.add("R02.2", "pass", "VL 实打返回 200")
        await self._guard("R02.2", r02_2())

    async def _r03_harness_version(self) -> None:
        """R03：harness 配置版本是否为最新已发布版本（不一致记 warn 不阻断）。"""
        async def r03_1():
            cfg_id = self.create_params.get("harness_config_id")
            ver_id = self.create_params.get("harness_config_version_id")
            if not cfg_id or not ver_id:
                self.add("R03.1", "warn", "create_params 缺少 harness 配置标识")
                return
            with get_connection() as conn:
                row = conn.execute(
                    "SELECT MAX(id) AS m FROM harness_config_versions "
                    "WHERE config_id=? AND status='published'",
                    (cfg_id,)).fetchone()
            latest = row["m"] if row else None
            self.check("R03.1", latest == ver_id,
                       f"当前版本 id={ver_id}，最新已发布 id={latest}",
                       f"版本 id={ver_id} 即最新已发布", fail_status="warn")
        await self._guard("R03.1", r03_1())

    def _r04_paths(self) -> None:
        """R04：提交体路径形态（桶内相对路径 / 沙箱绝对路径）。"""
        cp = self.create_params
        bucket_name = strip_bucket(self._bucket())
        bad = [f for f in ("traj_save_path", "skill_dir", "user_config_dir",
                           "user_profile_dir", "agents_download_path")
               if cp.get(f)
               and (str(cp[f]).startswith("obs://")
                    or (bool(bucket_name)
                        and str(cp[f]).startswith(bucket_name)))]
        self.check("R04.1", not bad, f"{bad} 携带 obs:// 或桶前缀",
                   "路径均为桶内相对路径")
        # R04.2：skill 路径支持桶内相对路径 / 沙箱绝对路径两种形态
        sd = str(cp.get("skill_dir") or "")
        if sd and (sd.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", sd)):
            ok = sd.startswith("/") or re.match(r"^[A-Za-z]:\\", sd)
            self.check("R04.2", bool(ok),
                       f"skill_download_path={sd!r} 既不是桶内相对路径，"
                       "也不是合法的 Linux / Windows 绝对路径",
                       f"skill 路径为绝对路径形态: {sd!r}")
        else:
            self.add("R04.2", "pass", "skill 路径为桶内相对路径形态")

    def _r05_ttl(self) -> None:
        """R05：沙箱 TTL 下限（max_ttl >=1800，lease_ttl >=900）。"""
        sb = self._sandbox()

        def pos(v) -> bool:
            return isinstance(v, int) and v > 0

        bad = [f for f, v in (("max_ttl_second", sb.get("max_ttl_second")),
                              ("max_ttl_seconds", sb.get("max_ttl_seconds")))
               if not pos(v) or v < 1800]
        self.check("R05.1", not bad, f"{bad} 必须为正整数且 >=1800",
                   f"max_ttl={sb.get('max_ttl_second')}/{sb.get('max_ttl_seconds')}"
                   "（>=1800）")
        lease = sb.get("lease_ttl_seconds")
        self.check("R05.2", pos(lease) and lease >= 900,
                   f"lease_ttl_seconds={lease!r} 必须 >=900",
                   f"lease_ttl_seconds={lease}（>=900）")

    def _r06_windows(self) -> None:
        """R06：Windows 沙箱资源下限与必备 env 变量。"""
        active = self.cfg.get("sandbox_active_key") or "x86_cpu"
        if "windows" not in str(active):
            reason = f"sandbox_active_key={active}（非 windows）"
            self.add("R06.1", "skip", reason)
            self.add("R06.2", "skip", reason)
            return
        sb = self._sandbox().get("sandbox") or {}
        res = sb.get("resources") or {}
        req, lim = res.get("requests") or {}, res.get("limits") or {}
        problems = [name for name, bad in (
            ("requests.cpu", cpu_cores(req.get("cpu", 0)) < 16),
            ("requests.memory", memory_gb(req.get("memory", "0")) < 32),
            ("limits.cpu < requests.cpu",
             cpu_cores(lim.get("cpu", 0)) < cpu_cores(req.get("cpu", 0))))
            if bad]
        self.check("R06.1", not problems, f"windows 沙箱低于下限: {problems}",
                   "资源满足下限")
        env_names = {i.get("name") for i in (sb.get("env") or [])}
        missing = sorted(WIN_ENV_REQUIRED - env_names)
        self.check("R06.2", not missing, f"windows 沙箱 env 缺少 {missing}",
                   "windows env 变量齐全")

    # ---------- 汇总与输出 ----------
    def _counts(self) -> dict:
        return {s: sum(1 for r in self.results if r["status"] == s)
                for s in ("fail", "warn", "pass", "skip")}

    def summary_lines(self) -> list[str]:
        """末尾汇总：状态图例 + 计数 + 失败点清单（按编号排序）+ 结论。"""
        n = self._counts()
        lines = ["状态: ✗ fail=阻断启动 / ⚠ warn=提示 / ✓ pass=通过 / – skip=不适用"
                 "（末尾失败点汇总同标记）",
                 f"门禁汇总: {n['fail']} fail / {n['warn']} warn / "
                 f"{n['skip']} skip / {n['pass']} pass / {len(self.results)} 项"]
        fails = self.fails()
        if fails:
            lines.append("失败点汇总（请逐项更正后重新启动）:")
            lines += [f"  {STATUS_SYMBOL['fail']} {r['id']} "
                      f"{r['category']}: {r['detail']}"
                      for r in sorted(fails, key=lambda r: _order_key(r["id"]))]
        lines.append("门禁结论: ✗ 未通过，停止启动" if fails
                     else "门禁结论: ✓ 通过，继续启动")
        return lines

    def write_main_log(self) -> str:
        """把末尾汇总写入 main.log 并关闭日志句柄；返回 main.log 路径。"""
        if not self._log_ok:
            raise RuntimeError("main.log 未打开（目录不可写或磁盘异常）")
        self._log.info("\n".join(self.summary_lines()))
        self._log.info(f"{'=' * 24} 门禁结束 {'=' * 100}\n")
        for h in self._log.handlers:
            h.flush()
            h.close()
        return self.main_log


async def run_prestart_gate(inst: dict, config_path: str) -> dict:
    """执行启动前门禁 → {"passed", "error_summary", "results", ...}。

    任一 gate fail → passed=False，调用方应置实例 failed 并停止启动；
    warning/skip 不阻断。校验点详情已按执行顺序流式写入实例 main.log，
    末尾附失败点汇总。
    """
    gate = PrestartGate(inst, config_path)
    try:
        await gate.run()
    except Exception as exc:  # 顶层兜底：门禁自身异常按未通过处理
        logger.exception("实例 %s 启动前门禁内部错误", gate.instance_id)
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
    n = gate._counts()
    return {"passed": not fails, "error_summary": summary,
            "fail_count": n["fail"], "warn_count": n["warn"],
            "skip_count": n["skip"], "pass_count": n["pass"],
            "total": len(gate.results),
            "results": gate.results, "log_path": log_path}


def append_main_log(config_path: str, message: str) -> str:
    """向实例 main.log 追加文本（门禁接线层异常兜底用）。

    正常门禁结果由 PrestartGate 流式写入；本函数供接线层
    （_prepare_and_launch 的 except 分支）在门禁未能执行时，把异常同样
    落到实例 main.log，保证「门禁详情永远可在主日志追溯」。失败时返回 ""。
    """
    try:
        log_path = _main_log_path(config_path)
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(message.rstrip("\n") + "\n")
        return log_path
    except Exception as exc:
        logger.warning("append_main_log 失败 (%s): %r", config_path, exc)
        return ""
