#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""启动前门禁：平台启动链路的强制校验（`api.services.prestart_gate`）。

在实例准备完成后、拉起 hive.py 之前调用`run_prestart_gate(inst, config_path)`
校验点的说明见：http://115.120.48.151:8087/#/wiki/hive_launch_sop
校验点的类别与门禁类型（gate / warn / skip）的唯一数据来源是：platform/settings/prestart_gate_checks.json，
每次门禁执行时重新读取，改完下一次启动即生效、无需重启平台。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import unicodedata
from datetime import datetime
from pathlib import Path
from dotenv import dotenv_values

import httpx
import yaml
from prettytable import PrettyTable, TableStyle

from ..core.config import settings
from ..core.database import get_connection
from ..routers.harness_meta import (
    _PROBE_TIMEOUT,
    _probe_payload,
    _probe_protocols,
    _redact,
)
from ..services.obs_path import strip_bucket
from ..services.proxy import normalize_base_url

logger = logging.getLogger(__name__)

# 校验点状态符号（流式行与失败点表格用）。宽度口径必须统一：
STATUS_SYMBOL = {"fail": "×", "warn": "⚠", "pass": "√", "skip": "–"}

# 模型 / 工具实打最多尝试次数和重试间隔
PROBE_MAX_ATTEMPTS = 3
PROBE_RETRY_INTERVAL_SECONDS = 5.0
_FAIL_DETAIL_MAX_WIDTH = 120

# Windows 沙箱必须注入的 env 变量名（R06.2）
WIN_ENV_REQUIRED = {"WIN11_LEGACY_API_SECRET", "WIN11_GO_AGENT_VERSION",
                    "WIN11_GO_AGENT_BUILD_SHA", "WIN11_GUEST_HTTP_PORTS"}

# 门禁校验点配置（类别 + 门禁类型的唯一数据来源，人工维护）
_CHECKS_DOC = Path(__file__).resolve().parents[2] / "settings" / \
    "prestart_gate_checks.json"


_HIVE_PIPELINE_MODULE = None


def _load_hive_pipeline_module():
    """按文件路径加载 hive 侧的 utils/pipeline.py（平台进程的 sys.path 里没有 hive 根目录，
    且平台自己可能有同名 utils 包，所以不走普通 import）。"""
    global _HIVE_PIPELINE_MODULE
    if _HIVE_PIPELINE_MODULE is None:
        import importlib.util
        path = Path(settings.HIVE_ROOT) / "utils" / "pipeline.py"
        spec = importlib.util.spec_from_file_location("hive_utils_pipeline", path)
        module = importlib.util.module_from_spec(spec)
        # dataclass 装饰器要从 sys.modules 取模块命名空间，必须先登记再执行。
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _HIVE_PIPELINE_MODULE = module
    return _HIVE_PIPELINE_MODULE


def load_check_registry() -> dict[str, tuple[str, str]] | None:
    """读取 prestart_gate_checks.json → {编号: (类别, 门禁类型)}；失败返回 None。"""
    try:
        raw_config = json.loads(_CHECKS_DOC.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw_config, dict):
        return None
    check_registry = {}
    for check_id, entry in raw_config.items():
        if isinstance(entry, dict) and entry.get("type") in ("gate", "warn", "skip"):
            check_registry[check_id] = (str(entry.get("name") or "").strip(),
                                         entry["type"])
    return check_registry or None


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
        with open(path, encoding="utf-8") as json_file:
            return parse_json(json_file.read())
    except Exception as exc:
        return None, str(exc)


def missing_fields(obj: dict, fields) -> list[str]:
    """obj 中取值为空（falsy）的字段名列表。"""
    return [field_name for field_name in fields if not obj.get(field_name)]


def split_pointer_ref(ref: str):
    """解析 `<文件名>#/<指针>` 引用 → (文件名, 指针段列表)；形态不合法返回 None。

    指针段即 JSON Pointer 的 path 段：`user_queries.json#/0/evaluate/0/rubrics`
    → ("user_queries.json", ["0", "evaluate", "0", "rubrics"])。段作用于
    字典还是数组（下标）由下游按实际节点类型区分。
    """
    if "#" not in ref:
        return None
    file_name, pointer = ref.split("#", 1)
    if not file_name or not pointer.startswith("/"):
        return None
    segments = [seg for seg in pointer.strip("/").split("/") if seg]
    return file_name, segments


def cpu_cores(value) -> float:
    """CPU 量归一为核数："16"→16.0；"500m"→0.5（毫核 ÷1000，小于 1 核）。"""
    try:
        text = str(value).strip().lower()
        if text.endswith("m"):
            return float(text[:-1]) / 1000.0
        return float(text)
    except Exception:
        return 0.0


def memory_gb(value) -> float:
    """内存量归一为 GB 数值（'32Gi' / '32G' / 32 → 32.0）。"""
    try:
        return float(re.sub(r"[^0-9.]", "", str(value)) or 0)
    except Exception:
        return 0.0


def _order_key(check_id: str) -> tuple:
    """校验点编号序：T00.1 < T01.1 < … < T06.4 < R01.1 < … < R06.2 < GATE。"""
    if check_id == "GATE":
        return (3, 0, 0)
    match = re.match(r"^([TR])(\d+)\.(\d+)$", check_id)
    if match:
        return (0 if match.group(1) == "T" else 1,
                int(match.group(2)), int(match.group(3)))
    return (2, 0, 0)


def _main_log_path(config_path: str) -> str:
    """实例 main.log 路径：<config.yaml 所在目录>/outputs/<config 名>/logs/main.log。"""
    return os.path.join(str(Path(config_path).parent), "outputs",
                        Path(config_path).stem, "logs", "main.log")


def _display_width(text: str) -> int:
    """文本的终端显示宽度（中文/全角 2 列，其余 1 列，组合符跳过）。"""
    width = 0
    for char in str(text):
        if unicodedata.combining(char):
            continue
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def _wrap_detail(detail: str, width: int) -> str:
    """失败点详情按显示宽度折行（中文占 2 列；空格优先断，长词硬切）。"""
    lines: list[str] = []
    for paragraph in str(detail).split("\n"):
        remaining = paragraph
        while remaining:
            if _display_width(remaining) <= width:
                lines.append(remaining)
                break
            head_width, head_chars = 0, 0
            for index, char in enumerate(remaining):
                char_width = (2 if unicodedata.east_asian_width(char)
                              in ("W", "F") else 1)
                if head_width + char_width > width:
                    break
                head_width += char_width
                head_chars = index + 1
            head_chars = max(head_chars, 1)
            space_at = remaining.rfind(" ", 0, head_chars)
            if space_at > 0:
                lines.append(remaining[:space_at])
                remaining = remaining[space_at + 1:]
            else:
                lines.append(remaining[:head_chars])
                remaining = remaining[head_chars:]
    return "\n".join(lines)


class PrestartGate:
    """单实例启动前门禁：结果收集 + 校验点按执行顺序流式写 main.log + 末尾汇总。"""

    def __init__(self, inst: dict, config_path: str):
        self.config_path = config_path
        self.instance_dir = str(Path(config_path).parent)
        self.instance_id = os.path.basename(self.instance_dir)
        self.check_results: list[dict] = []
        # 门禁类型注册表（prestart_gate_checks.json，每次门禁执行时重新读取；
        # 解析失败返回 None → 空表，run_prestart_gate 里按 skip 直接放行）
        self.check_registry = load_check_registry() or {}
        # task.json 抽样缓存：((文件名, 配置|None, 错误) | None, 目录内 json 总数)
        self.sampled_task_config: tuple[tuple | None, int] | None = None
        self.main_log_path = _main_log_path(config_path)
        self.gate_logger = logging.Logger(f"prestart_gate.{self.instance_id}",
                                         logging.INFO)
        try:
            os.makedirs(os.path.dirname(self.main_log_path), exist_ok=True)
            file_handler = logging.FileHandler(self.main_log_path, mode="a",
                                              encoding="utf-8")
            file_handler.setFormatter(logging.Formatter("%(message)s"))
            self.gate_logger.addHandler(file_handler)
            self.log_opened = True
            timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.gate_logger.info(
                f"{'=' * 24} 启动前门禁 {timestamp_str} 实例 {self.instance_id} "
                f"{'=' * 24}")
        except Exception as exc:
            self.gate_logger.addHandler(logging.NullHandler())
            self.log_opened = False
            logger.warning("实例 %s main.log 打开失败，校验结果仅保留在内存: %r",
                           self.instance_id, exc)
        # obsutil：凭证只从平台.env 的 IK/KK/EK 读取，
        # 经进程级 OBS_ACCESS_KEY_ID/OBS_SECRET_ACCESS_KEY/OBS_ENDPOINT 注入子进程；
        self.obsutil_path = (getattr(settings, "OBSUTIL_PATH", None)
                            or os.environ.get("OBSUTIL_PATH", "obsutil"))
        platform_env = dotenv_values(
            Path(settings.HIVE_ROOT) / "platform" / ".env")
        self.obsutil_env = os.environ.copy()
        obs_env_names = ("OBS_ACCESS_KEY_ID", "OBS_SECRET_ACCESS_KEY",
                         "OBS_ENDPOINT", "OBS_SECURITY_TOKEN")
        for name in obs_env_names:
            self.obsutil_env.pop(name, None)
        obs_credentials = {
            "OBS_ACCESS_KEY_ID": platform_env.get("IK"),
            "OBS_SECRET_ACCESS_KEY": platform_env.get("KK"),
            "OBS_ENDPOINT": platform_env.get("EK"),
        }
        missing_obs_credentials = [name for name, value in obs_credentials.items()
                                  if not value]
        if missing_obs_credentials:
            raise ValueError(
                "平台 platform/.env 缺少 OBS 凭证: "
                + ", ".join(missing_obs_credentials))
        self.obsutil_env.update(obs_credentials)
        # create_params：兼容 JSON 字符串与 dict 两种形态
        self.create_params: dict = {}
        raw_create_params = inst.get("create_params") if isinstance(inst, dict) \
            else None
        if isinstance(raw_create_params, dict):
            self.create_params = raw_create_params
        elif raw_create_params:
            parsed_params, parse_error = parse_json(str(raw_create_params))
            if parse_error or not isinstance(parsed_params, dict):
                self.add("GATE", "fail",
                               f"create_params 不是合法 JSON: "
                               f"{parse_error or '非 JSON 对象'}")
            else:
                self.create_params = parsed_params
        try:
            with open(config_path, encoding="utf-8") as config_file:
                self.instance_config = yaml.safe_load(config_file) or {}
        except Exception as exc:
            self.instance_config = {}
            self.add("GATE", "fail", f"实例 config.yaml 读取失败: {exc}")

    # ---------- 基础设施：结果收集 + 流式输出 ----------
    @staticmethod
    def _short_detail(detail: str) -> str:
        """fail 流式行的简短报错：完整详情只在末尾失败点表格里出现。

        - 「执行报错: ...」（_guard 对协程异常的兜底）只保留异常类型名，
          如 `执行报错: RuntimeError`；
        - 其余详情取首行并截断到 48 字符（够定位即可），全文见表格。
        """
        if detail.startswith("执行报错: "):
            exc_text = detail[len("执行报错: "):]
            type_name = re.split(r"[(:\s]", exc_text, 1)[0]
            return f"执行报错: {type_name}" if type_name else detail
        first_line = detail.splitlines()[0] if detail else ""
        if len(first_line) > 48:
            first_line = first_line[:47] + "…"
        return first_line

    @staticmethod
    def _format_line(result: dict) -> str:
        """单条校验点结果 → 流式日志行：`时间 | 校验点 | 符号 状态 |[ 详情]`。"""
        timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        status_symbol = STATUS_SYMBOL.get(result["status"], "?")
        line = (f"{timestamp_str} | {result['id']:<5} | "
                f"{status_symbol} {result['status']}")
        if result["status"] == "fail" and result["detail"]:
            return f"{line} | {PrestartGate._short_detail(result['detail'])}"
        if result["status"] == "warn" and result["detail"]:
            return f"{line} | {result['detail']}"
        return f"{line} |"

    def _mode(self, check_id: str) -> str:
        """校验点门禁类型：gate=fail 阻断 / warn=提示 / skip=跳过不执行（未登记默认 gate）。"""
        return self.check_registry.get(check_id, ("", "gate"))[1]

    def _category(self, check_id: str) -> str:
        """校验点类别：来自 prestart_gate_checks.json 的 name；未登记时用编号兜底。"""
        registry_entry = self.check_registry.get(check_id)
        return registry_entry[0] if registry_entry and registry_entry[0] \
            else check_id

    @staticmethod
    def _side(check_id: str) -> str:
        """校验点归属侧：T 系列（task.json / 材料包）= 任务侧；
        GATE / R 系列（create_params / config.yaml / user_proxy_model.json）= 配置侧。"""
        if check_id == "GATE" or check_id.startswith("R"):
            return "配置侧"
        if check_id.startswith("T"):
            return "任务侧"
        return ""

    def _note(self, message: str) -> None:
        """非校验点上下文行（如待校验文件路径）直接写 main.log。"""
        self.gate_logger.info(message)

    def add(self, check_id: str, status: str, detail: str = "") -> None:
        """记录一个校验点结果，并按其状态对应级别经 logging 流式写入 main.log。

        门禁类型（prestart_gate_checks.json，经 _mode）在此统一生效：
          skip → 该校验点任意结果一律改记 skip（不执行校验）；
          warn → fail 降级为 warn（提示不阻断）；
          gate → fail 保持 fail（阻断启动）。
        """
        effective_gate_type = self._mode(check_id)
        if effective_gate_type == "skip":
            status, detail = "skip", \
                "校验点已在 prestart_gate_checks.json 中设为 skip（不执行校验）"
        elif effective_gate_type == "warn" and status == "fail":
            status = "warn"
        # fail/warn 详情统一标注归属侧（任务侧 / 配置侧），定位更快。
        if status in ("fail", "warn") and detail:
            side = self._side(check_id)
            if side and not detail.startswith(side):
                detail = f"{side} {detail}"
        result = {"id": check_id, "category": self._category(check_id),
                  "status": status, "detail": detail}
        self.check_results.append(result)
        self.gate_logger.info(self._format_line(result))

    def check(self, check_id: str, ok: bool, fail_detail: str = "",
                   pass_detail: str = "", fail_status: str = "fail") -> None:
        """通用校验点：ok 时 pass，否则 fail（或 fail_status 指定的状态）。"""
        self.add(check_id, "pass" if ok else fail_status,
                       (pass_detail or fail_detail) if ok else fail_detail)

    async def _guard(self, check_id: str, coro, *,
                         single_check: bool = True) -> None:
        """执行校验点协程：skip 时直接跳过不执行；异常记为该点 fail，不中断后续检测。

        single_check=False 表示协程内部会记录多个校验点（如 t06）：此时即使
        check_id 为 skip 也照常执行，由 add() 逐点按门禁类型映射结果。
        """
        if single_check and self._mode(check_id) == "skip":
            self.add(check_id, "skip",
                           "校验点已在 prestart_gate_checks.json 中设为 skip（不执行校验）")
            return
        try:
            await coro
        except Exception as exc:
            logger.warning("校验点 %s 执行异常: %r", check_id, exc)
            self.add(check_id, "fail",
                           f"执行报错: {type(exc).__name__}: {exc}")

    def fails(self) -> list[dict]:
        return [result for result in self.check_results
                if result["status"] == "fail"]

    # ---------- instance_config（config.yaml）派生值 ----------
    def _sandbox(self) -> dict:
        active_key = self.instance_config.get("sandbox_active_key") or "x86_cpu"
        return (self.instance_config.get("sandbox") or {}).get(active_key) or {}

    def _sandbox_env(self) -> dict:
        sandbox_section = self._sandbox().get("sandbox") or {}
        return {env_item.get("name"): env_item.get("value")
                for env_item in (sandbox_section.get("env") or [])
                if env_item.get("name")}

    def _task_input_dir(self) -> str:
        return str(((self.instance_config.get("run_config") or {}).get("task")
                    or {}).get("task_input_path") or "")

    def _bucket(self) -> str:
        return (self.instance_config.get("s3") or {}).get("bucket_name") or ""

    # ---------- task.json 抽样 ----------
    def _sample(self) -> tuple[tuple | None, int]:
        """抽样 task.json → 固定只取目录内**首个** json 文件（同批任务同模板，无需全量）"""
        if self.sampled_task_config is None:
            task_input_dir = self._task_input_dir()
            first_entry = None
            total_files = 0
            if os.path.isdir(task_input_dir):
                json_file_names = [
                    file_name for file_name in os.listdir(task_input_dir)
                    if file_name.endswith(".json")]
                total_files = len(json_file_names)
                if json_file_names:
                    first_name = json_file_names[0]
                    first_config, first_error = read_json(
                        os.path.join(task_input_dir, first_name))
                    first_entry = (first_name, first_config, first_error)
            self.sampled_task_config = (first_entry, total_files)
        return self.sampled_task_config

    def _checked_obs_path(self, local_file_path: str) -> str:
        """本地抽样 task.json → OBS 全路径（create_params.user_config_dir 为根）。"""
        user_config_dir_rel = strip_bucket(
            self.create_params.get("user_config_dir") or "")
        if not user_config_dir_rel:
            return ""
        relative_path = os.path.relpath(
            local_file_path, os.path.join(self.instance_dir, "configs"))
        if relative_path.startswith(".."):
            return ""
        bucket_name = str(self._bucket() or "").strip()
        bucket_name = bucket_name.removeprefix("obs://").strip("/")
        if bucket_name:
            return f"obs://{bucket_name}/{user_config_dir_rel}/{relative_path}"
        return f"{user_config_dir_rel}/{relative_path}"

    # ---------- obsutil ----------
    async def _obs(self, *args: str,
                         timeout_seconds: float = 180) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            self.obsutil_path, *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env=self.obsutil_env)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(),
                                                    timeout=timeout_seconds)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise RuntimeError(
                f"obsutil {' '.join(args[:2])} 超时({timeout_seconds}s)")
        return proc.returncode, (stdout + stderr).decode(errors="replace")

    async def _obs_call(self, operation: str, obs_key: str,
                        *extra_args: str) -> str:
        return_code, output = await self._obs(
            operation, f"{self._bucket()}/{obs_key}", *extra_args)
        if return_code != 0:
            raise RuntimeError(
                f"obsutil {operation} {obs_key} 失败: {output.strip()[:200]}")
        return output

    async def obs_names(self, obs_key: str) -> set:
        """ls 列表中的相对名集合（文件与目录，嵌套对象也算其顶层目录存在）。"""
        obs_key = obs_key.rstrip("/")
        if not obs_key:
            return set()
        output = await self._obs_call("ls", obs_key, "-limit=0")
        names = {match.group(1).rstrip("/")
                 for match in re.finditer(rf"{re.escape(obs_key)}/(\S+)", output)}
        return names | {name.split("/", 1)[0] for name in names if "/" in name}

    async def obs_text(self, obs_key: str) -> str:
        return await self._obs_call("cat", obs_key)

    # ---------- 模型探测 ----------
    async def probe_chat(self, client: httpx.AsyncClient, base_url: str,
                        api_key: str, model: str, api_type: str = "") -> None:
        """实打一个模型（单次），直接复用平台「验证模型」的实现。引用自 routers/harness_meta.py
        反向依赖说明：services → routers 不是理想方向，但 harness_meta 只
        import settings/security，且本模块只被 instances.py 懒加载引用。
        """
        normalized_base = normalize_base_url(base_url)
        probe_errors: list[str] = []
        for protocol in _probe_protocols(api_type):
            url, headers, body = _probe_payload(protocol, normalized_base,
                                                model, api_key)
            try:
                response = await client.post(url, headers=headers, json=body)
            except Exception as exc:
                probe_errors.append(
                    f"[{protocol}] {url}: {type(exc).__name__}: {exc}")
                continue
            if response.status_code // 100 != 2:
                probe_errors.append(
                    f"[{protocol}] {url}: HTTP {response.status_code} "
                    f"{response.text[:300]}")
                continue
            try:
                response.json()
            except Exception as exc:
                probe_errors.append(
                    f"[{protocol}] {url}: 响应不是合法 JSON "
                    f"{type(exc).__name__}: {exc} body={response.text[:300]!r}")
                continue
            return
        raise RuntimeError(_redact("; ".join(probe_errors), api_key)
                           or "model probe failed")

    async def _probe_chat_with_retry(self, client: httpx.AsyncClient, base_url: str,
                                 api_key: str, model: str,
                                 api_type: str = "") -> int:
        """模型实打（带重试）：最多 PROBE_MAX_ATTEMPTS 次，1 次成功即返回。"""
        last_error: Exception | None = None
        for attempt_no in range(1, PROBE_MAX_ATTEMPTS + 1):
            try:
                await self.probe_chat(client, base_url, api_key, model,
                                     api_type=api_type)
                return attempt_no
            except Exception as exc:
                last_error = exc
                if attempt_no < PROBE_MAX_ATTEMPTS:
                    await asyncio.sleep(PROBE_RETRY_INTERVAL_SECONDS)
        raise last_error if last_error else RuntimeError("model probe failed")

    async def _probe_ok(self, client: httpx.AsyncClient, check_id: str,
                           base_url: str, api_key: str, model: str,
                           label: str, api_type: str = "") -> None:
        """实打一个模型（带重试）；通过时给 check_id 记 pass。

        模型类校验的统一入口（R01.x 主模型 / simulator / evaluator、R02.2
        VL 图片理解模型等）：一律经 _probe_chat_with_retry 最多尝试
        PROBE_MAX_ATTEMPTS 次，1 次成功即通过；以后新增模型类校验点
        直接复用本方法，同样是这套重试逻辑。
        """
        attempt_no = await self._probe_chat_with_retry(client, base_url, api_key,
                                                  model, api_type=api_type)
        attempt_note = "" if attempt_no == 1 else f"（第 {attempt_no} 次尝试成功）"
        self.add(check_id, "pass", f"{label} 实打返回 200{attempt_note}")

    # ---------- 校验点 ----------
    async def run(self) -> None:
        async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT) as client:
            await self._t00_and_material(client)
            await self._r01_models(client)
            await self._r02_tools(client)
            await self._r03_harness_version()
            self._r04_paths()
            self._r05_ttl()
            self._r06_windows()
            self._r07_pipeline()

    async def _t00_and_material(self, client: httpx.AsyncClient) -> None:
        """T00 / T01–T06（材料包抽样口径：只解析首个 task.json，不读全量）。"""
        task_input_dir = self._task_input_dir()
        create_params = self.create_params
        first_entry, total_files = self._sample()

        # 先亮出本次门禁实际校验的任务配置文件：只抽样一个（不读全量），
        if first_entry:
            first_local_path = os.path.join(task_input_dir, first_entry[0])
            obs_path = self._checked_obs_path(first_local_path)
            self._note(f"待校验任务配置: {obs_path or first_local_path}")
        else:
            self._note(f"待校验任务配置: {task_input_dir} 下未找到 task.json")

        # T00.1：config 目录下有 task.json
        self.check("T00.1", total_files > 0,
                        f"{task_input_dir} 下未找到 task.json",
                        f"{task_input_dir} 共 {total_files} 个 task.json")
        # T00.2：抽样文件可解析
        has_sample = first_entry is not None
        sample_name = first_entry[0] if first_entry else ""
        parse_error = first_entry[2] if first_entry else ""
        self.check("T00.2", has_sample and not parse_error,
                        f"{sample_name}: {parse_error}" if has_sample
                        else f"{task_input_dir} 下无 task.json 可解析",
                        f"抽样 {sample_name}（1/{total_files}）为合法 JSON")
        if not has_sample or parse_error:
            return

        task_config = first_entry[1]
        agent_list = task_config.get("agents") or []
        agent_names = [agent.get("name") for agent in agent_list]
        query_list = task_config.get("queries") or []
        input_dir_config = task_config.get("input_dir") or {}
        user_dir_config = input_dir_config.get("user_dir") or {}
        evaluate_blocks = [query.get("evaluate") for query in query_list
                          if query.get("evaluate")]

        # ---- T01：顶层字段 ----
        # input_dir 允许缺失/为空（任务不引用 agent/skill/环境包目录，下游一律
        # `get("input_dir") or {}` 容错）：此时 input_dir 不参与类型校验、整点
        # 记 skip；agents / queries 仍必须存在且为 list，已配置的 input_dir
        # 必须为 dict。
        input_dir_value = task_config.get("input_dir")
        bad_type_fields = [field_name for field_name, field_type in
                         (("agents", list), ("queries", list))
                         if not isinstance(task_config.get(field_name), field_type)]
        if input_dir_value and not isinstance(input_dir_value, dict):
            bad_type_fields.append("input_dir")
        if bad_type_fields:
            self.add("T01.1", "fail", f"类型错误: {bad_type_fields}")
        elif not input_dir_value:
            self.add("T01.1", "skip",
                           "input_dir 未配置（允许为空），agents/queries 为 list")
        else:
            self.add("T01.1", "pass", "容器类型正确")

        # ---- T02.1 / T02.2：agent md 引用与文件存在性 ----
        md_agent_refs = [(index, agent) for index, agent in enumerate(agent_list)
                       if agent.get("config")]
        if md_agent_refs:
            agent_dir = input_dir_config.get("agent_dir")
            self.check("T02.1", bool(agent_dir),
                            f"agents{[index for index, _ in md_agent_refs]} 引用 md，"
                            f"agent_dir={agent_dir!r} 缺失",
                            f"agent_dir={agent_dir!r}")
            md_file_names = sorted({md_name for _, agent in md_agent_refs
                                  for md_name in agent["config"]})

            async def t02_2():
                obs_agent_dir = create_params.get("agent_dir") or ""
                if not obs_agent_dir:
                    self.add("T02.2", "skip",
                                   "agent_dir 未配置，跳过 md 存在性校验")
                    return
                obs_listing = await self.obs_names(obs_agent_dir)
                missing_md_files = [md_name for md_name in md_file_names
                                  if md_name not in obs_listing]
                self.check("T02.2", not missing_md_files,
                                f"md 不存在于 {obs_agent_dir}: {missing_md_files}",
                                f"{len(md_file_names)} 个 md 文件均存在")
            await self._guard("T02.2", t02_2())
        else:
            self.add("T02.1", "pass", "无 md 引用")
            self.add("T02.2", "pass", "无 md 引用，不适用")

        # ---- T02.3 / T02.4：技能引用与存在性 ----
        skills_needed = sorted({skill_name for agent in agent_list
                               for skill_name in (agent.get("skills") or [])})
        skill_dir = input_dir_config.get("skill_dir")
        if skills_needed:
            self.check("T02.3", bool(skill_dir),
                            f"引用技能 {skills_needed}，skill_dir={skill_dir!r}",
                            f"skill_dir={skill_dir!r}")

            async def t02_4():
                obs_skill_dir = create_params.get("skill_dir") or ""
                # skill_dir 是沙箱内本地绝对路径（Linux / 开头 或 Windows 盘符）
                # 时，OBS 上查不到，跳过存在性校验（与 R04.2 的判定一致）。
                if obs_skill_dir.startswith("/") \
                        or re.match(r"^[A-Za-z]:[\\/]", obs_skill_dir):
                    self.add(
                        "T02.4", "skip",
                        f"skill_dir 为沙箱内绝对路径 {obs_skill_dir!r}，"
                        "不在 OBS 校验范围")
                    return
                obs_listing = await self.obs_names(obs_skill_dir)
                missing_skills = [skill_name for skill_name in skills_needed
                                 if skill_name not in obs_listing]
                self.check("T02.4", not missing_skills,
                                f"技能不存在于 {obs_skill_dir}: {missing_skills}",
                                f"{len(skills_needed)} 个技能均存在")
            await self._guard("T02.4", t02_4())
        else:
            self.add("T02.3", "pass", "无技能引用")
            self.add("T02.4", "skip", "无技能引用，不适用")

        # ---- T02.5 / T02.6：name 唯一与 model 为空 ----
        has_dup_names = len(agent_names) != len(set(agent_names)) \
            or not all(agent_names)
        self.check("T02.5", not has_dup_names, "agent name 为空或重复",
                        "agent name 唯一非空")
        model_filled_indexes = [index for index, agent in enumerate(agent_list)
                              if agent.get("model")]
        self.check("T02.6", not model_filled_indexes,
                        f"agents{model_filled_indexes}.model 应为空",
                        "agents[].model 为空")

        # ---- T03：queries ----
        bad_agent_refs = [index for index, query in enumerate(query_list)
                        if query.get("agent_name") not in agent_names]
        self.check("T03.1", not bad_agent_refs,
                        f"queries{bad_agent_refs}.agent_name 未声明", "均已声明")
        empty_query_fields = [
            f"queries[{index}].{field_name}"
            for index, query in enumerate(query_list)
            for field_name in missing_fields(
                query, ("agent_name", "session_name", "text"))]
        self.check("T03.2", not empty_query_fields,
                        f"缺少 {empty_query_fields}", "query 三要素齐全")

        # ---- T04：simulator ----
        if any(query.get("use_simulator") for query in query_list):
            max_turn = task_config.get("user_max_turn")
            if max_turn is None:
                self.add("T04.1", "warn",
                               "user_max_turn 字段缺失，未显式配置轮次上限")
            else:
                self.check("T04.1",
                                isinstance(max_turn, (int, float)) and max_turn >= 1,
                                f"user_max_turn={max_turn!r} 必须 >=1")
            self.check(
                "T04.2",
                task_config.get("simulator_config")
                == "configs/user_proxy_model.json",
                f"simulator_config={task_config.get('simulator_config')!r}")
        else:
            self.add("T04.1", "skip", "未启用 use_simulator")
            self.add("T04.2", "skip", "未启用 use_simulator")

        # ---- T05.1–T05.3：evaluate 块 ----
        if evaluate_blocks:
            undeclared_agents = [block.get("agent_name") for block in evaluate_blocks
                                if block.get("agent_name") not in agent_names]
            self.check("T05.1", not undeclared_agents,
                            f"未声明: {undeclared_agents}", "评估 agent 已声明")
            missing_eval_fields = [
                field_name for block in evaluate_blocks
                for field_name in missing_fields(
                    block, ("agent_name", "session_name", "eval_step",
                            "to_simulator"))]
            self.check("T05.2", not missing_eval_fields,
                            f"evaluate 缺少 {missing_eval_fields}", "必需字段齐全")
            no_rubrics_indexes = [
                index for index, block in enumerate(evaluate_blocks)
                if not (block.get("rubrics") or block.get("rubrics_ref"))]
            self.check("T05.3", not no_rubrics_indexes,
                            f"evaluate{no_rubrics_indexes} 缺少 rubrics",
                            "rubrics/rubrics_ref 存在")
        else:
            for check_id in ("T05.1", "T05.2", "T05.3"):
                self.add(check_id, "skip", "无 evaluate 块")

        # ---- T05.4-5 / T06（OBS：user_profile_download_path） ----
        # 每个校验点必输出一行：
        #   - user_dir.path 未配置（用户主动不引用环境包）→ T06.x 全 skip，
        #     T05.4/5 按引用决定
        #   - user_profile_dir 未配置（平台登记缺失）→ T06.1 fail，
        #     T06.2/3/4 按依赖 skip
        # （编号序：T05.4 → T06.4）
        # user_profile_dir 经 strip_bucket 归一（去首尾斜杠 / 剥 obs:// 前缀）
        user_profile_dir = strip_bucket(create_params.get("user_profile_dir") or "")
        if not (user_dir_config.get("path") and user_profile_dir):
            no_user_dir = not user_dir_config.get("path")
            skip_reason = ("user_dir.path 未配置" if no_user_dir
                          else "user_profile_dir 未配置")
            for check_id, ref_field in (("T05.4", "rubrics_ref"),
                                      ("T05.5", "scoring_ref")):
                declared_refs = [block.get(ref_field) for block in evaluate_blocks
                                if block.get(ref_field)]
                # user_dir.path 未配置但 evaluate 里引用了 rubrics_ref/scoring_ref：
                # 引用是 task.json 显式声明的，必然依赖环境包，仍按 fail 报；
                # 无引用则 skip。
                self.add(
                    check_id, "fail" if declared_refs else "skip",
                    f"{skip_reason}，无法解析 {len(declared_refs)} 个引用"
                    if declared_refs else f"{ref_field} 未配置")
            if no_user_dir:
                self.add("T06.1", "skip",
                               "user_dir.path 未配置，任务不引用环境包")
            else:
                self.add("T06.1", "fail", f"{skip_reason}，无法定位环境包")
            for check_id in ("T06.2", "T06.3", "T06.4"):
                self.add(check_id, "skip", f"{skip_reason}，跳过")
        if user_dir_config.get("path") and user_profile_dir:
            # user_dir.path 同样去首尾斜杠后拼接，杜绝 `//`（OBS 按字面量匹配）
            env_package_rel = f"{user_profile_dir}/" \
                              f"{str(user_dir_config['path']).strip('/')}"
            env_stem_name = user_dir_config["path"].rstrip("/").split("/")[-1]
            # T06.1 语义：user_dir.path 首段（如 environments）必须存在于
            # obs_bucket/{user_profile_download_path}/ 下。首段即 path 按 '/' 切的首段。
            first_path_segment = user_dir_config["path"].lstrip("/").split("/", 1)[0]
            first_segment_rel = f"{user_profile_dir}/{first_path_segment}" \
                if first_path_segment else ""

            async def t06():
                env_obs_names = await self.obs_names(env_package_rel)
                # T05.4 / T05.5（编号序在 T06 之前）：引用文件存在 + 顶层键
                for check_id, ref_field in (("T05.4", "rubrics_ref"),
                                          ("T05.5", "scoring_ref")):
                    declared_refs = [block.get(ref_field) for block in evaluate_blocks
                                    if block.get(ref_field)]
                    if not declared_refs:
                        self.add(check_id, "skip", f"{ref_field} 未配置")
                        continue
                    bad_refs = await self._check_pointer_refs(
                        declared_refs, env_obs_names, env_package_rel)
                    self.check(check_id, not bad_refs, "; ".join(bad_refs),
                                    f"{len(declared_refs)} 个引用文件均含对应顶层键")
                # T06.1：user_dir.path 首段在 obs_bucket/{user_profile_dir}/ 下存在
                first_segment_names = await self.obs_names(first_segment_rel) \
                    if first_segment_rel else set()
                self.check(
                    "T06.1", bool(first_segment_names),
                    f"OBS 上未找到首段目录 {first_segment_rel}",
                    f"首段 {first_segment_rel} 存在，"
                    f"共 {len(first_segment_names)} 个条目")
                # T06.2：画像 JSON
                profile_file = user_dir_config.get("profile_file")
                if not profile_file:
                    self.add("T06.2", "skip", "profile_file 未配置")
                elif profile_file not in env_obs_names:
                    self.add("T06.2", "fail",
                                   f"{profile_file} 不存在于 {env_package_rel}")
                else:
                    _, profile_error = parse_json(
                        await self.obs_text(f"{env_package_rel}/{profile_file}"))
                    self.check("T06.2", not profile_error,
                                    f"{profile_file} 不是合法 JSON: {profile_error}",
                                    f"{profile_file} 存在且为合法 JSON")
                # T06.3（MAP JSON 合法性）/ T06.4（数据盘目录存在性）
                if user_dir_config.get("map_file"):
                    await self._t06_disk(user_dir_config["map_file"],
                                             env_package_rel, env_stem_name,
                                             env_obs_names)
                else:
                    self.add("T06.3", "skip", "map_file 未配置")
                    disk_names = await self.obs_names(f"{env_package_rel}/{env_stem_name}") \
                        if env_stem_name in env_obs_names else set()
                    self.check("T06.4", not disk_names,
                                    "存在数据盘目录但 map_file 为空",
                                    "无数据盘，map_file 为空", fail_status="warn")
            # single_check=False：t06 内部还记录 T05.4/T05.5/T06.2–T06.4，
            # 即使 T06.1 关闭也要执行，由 add() 逐点按门禁类型映射。
            await self._guard("T06.1", t06(), single_check=False)

    async def _check_pointer_refs(self, ref_list: list, env_obs_names: set,
                               env_package_rel: str) -> list[str]:
        """校验 `<文件名>#/<指针>` 引用串 → 问题文案列表（空 = 全部通过）。"""
        bad_refs = []
        for ref in ref_list:
            pointer_ref = split_pointer_ref(str(ref))
            if pointer_ref is None:
                bad_refs.append(f"{ref!r} 非 <文件名>#/<指针> 形态")
                continue
            file_name, segments = pointer_ref
            if file_name not in env_obs_names:
                bad_refs.append(f"{file_name} 不存在于 {env_package_rel}")
                continue
            ref_data, ref_error = parse_json(
                await self.obs_text(f"{env_package_rel}/{file_name}"))
            if ref_error:
                bad_refs.append(f"{file_name} 不是合法 JSON: {ref_error}")
                continue
            node = ref_data
            for segment in segments:
                if isinstance(node, dict) and segment in node:
                    node = node[segment]
                elif isinstance(node, list) and str(segment).isdigit() \
                        and int(segment) < len(node):
                    node = node[int(segment)]
                else:
                    bad_refs.append(
                        f"{ref} 解引用失败：{file_name} 段 {segment!r} 处"
                        "无对应键/下标")
                    break
        return bad_refs

    async def _t06_disk(self, map_file: str, env_package_rel: str,
                            env_stem_name: str, env_obs_names: set) -> None:
        """T06.3：MAP JSON 存在且合法；T06.4：数据盘目录存在。

        数据盘目录 = {env_package_rel}/{env_stem_name}（与 user_dir.path 同名子目录）。
        """
        if map_file not in env_obs_names:
            self.add("T06.3", "fail",
                           f"{map_file} 不存在于 {env_package_rel}")
        else:
            _, map_error = parse_json(
                await self.obs_text(f"{env_package_rel}/{map_file}"))
            self.check("T06.3", not map_error,
                            f"{map_file} 不是合法 JSON: {map_error}",
                            "MAP 为合法 JSON")
        disk_names = await self.obs_names(f"{env_package_rel}/{env_stem_name}")
        self.check("T06.4", bool(disk_names),
                        f"未找到数据盘目录 {env_stem_name}",
                        f"数据盘目录 {env_stem_name} 共 {len(disk_names)} 个条目")

    async def _r01_models(self, client: httpx.AsyncClient) -> None:
        """R01：主 Agent / user_simulator / evaluator 模型与结构约束。"""
        create_params = self.create_params
        user_proxy_model_path = os.path.join(self.instance_dir,
                                          "user_proxy_model.json")
        user_proxy_model: dict = {}
        if os.path.isfile(user_proxy_model_path):
            user_proxy_model, upm_error = read_json(user_proxy_model_path)
            if upm_error:
                self.add("R01.2", "fail",
                               f"user_proxy_model.json 不是合法 JSON: {upm_error}")
                user_proxy_model = {}

        async def r01_1():
            base_url = create_params.get("model_base_url") or ""
            model = create_params.get("model_id") or ""
            if not base_url or not model:
                raise RuntimeError(
                    f"create_params 缺少 model_base_url/model_id: "
                    f"{base_url!r}/{model!r}")
            await self._probe_ok(
                client, "R01.1", base_url, create_params.get("model_api_key") or "",
                model, f"主模型 {model}",
                api_type=create_params.get("model_api_type") or "")
        await self._guard("R01.1", r01_1())

        async def r01_2():
            simulator_conf = user_proxy_model.get("user_simulator")
            if not simulator_conf:
                self.add(
                    "R01.2", "fail",
                    "user_simulator 未在 用户模拟配置 中定义")
                return
            self.add("R01.2", "pass", "user_simulator 已定义")
            await self._probe_ok(
                client, "R01.2", simulator_conf.get("base_url") or "",
                simulator_conf.get("api_key") or "",
                simulator_conf.get("model") or "", "user_simulator",
                api_type=simulator_conf.get("api")
                or simulator_conf.get("api_type") or "")
        await self._guard("R01.2", r01_2())

        # R01.3：evaluate agent 键存在 + 实打（复用 T00 抽样，不重读全量）
        first_task_entry, _ = self._sample()
        sampled_config = first_task_entry[1] if first_task_entry else None
        evaluate_agent_names = [
            query["evaluate"].get("agent_name")
            for query in (sampled_config.get("queries") or [])
            if query.get("evaluate")] if sampled_config else []
        if evaluate_agent_names:
            async def r01_3():
                unique_agent_names = sorted(set(name for name in evaluate_agent_names
                                              if name))
                undefined_agents = [name for name in unique_agent_names
                                   if name not in user_proxy_model]
                self.check("R01.3", not undefined_agents,
                                f"evaluate.agent_name 未配置，"
                                f"{undefined_agents} 未在 user_proxy_model.json 中定义",
                                f"evaluate.agent_name {unique_agent_names} 均已定义")
                for agent_name in unique_agent_names:
                    if agent_name in user_proxy_model:
                        evaluator_conf = user_proxy_model[agent_name] or {}
                        await self._probe_ok(
                            client, "R01.3", evaluator_conf.get("base_url") or "",
                            evaluator_conf.get("api_key") or "",
                            evaluator_conf.get("model") or "", agent_name,
                            api_type=evaluator_conf.get("api")
                            or evaluator_conf.get("api_type") or "")
            await self._guard("R01.3", r01_3())
        else:
            self.add("R01.3", "skip", "无 evaluate 块")

        # R01.4：user_simulator 不得含 provider
        simulator_conf = user_proxy_model.get("user_simulator") or {}
        self.check("R01.4", "provider" not in simulator_conf,
                        f"user_simulator 含 "
                        f"provider={simulator_conf.get('provider')!r}",
                        "user_simulator 无 provider 字段")

        # R01.5：evaluator provider 必填
        if evaluate_agent_names:
            bad_provider_agents = [
                agent_name for agent_name in set(evaluate_agent_names)
                if agent_name in user_proxy_model
                and not (user_proxy_model[agent_name] or {}).get("provider")]
            self.check(
                "R01.5", not bad_provider_agents,
                f"evaluator 条目缺少非空 provider 字段: {bad_provider_agents}"
                "（平台约定取值 local-evaluator）",
                f"evaluator provider="
                f"{(user_proxy_model.get(evaluate_agent_names[0]) or {}).get('provider')!r}")
        else:
            self.add("R01.5", "skip", "无 evaluate 块")

    async def _r02_tools(self, client: httpx.AsyncClient) -> None:
        """R02：serper / image-reading（VL）工具凭证连通性。"""
        sandbox_env_vars = self._sandbox_env()

        async def r02_1():
            serper_url = sandbox_env_vars.get("SERPER_API_URL")
            serper_key = sandbox_env_vars.get("SERPER_API_KEY")
            if not serper_url or not serper_key:
                raise RuntimeError(
                    "sandbox.env 缺少 SERPER_API_URL/SERPER_API_KEY")
            # serper 偶发 read_timeout / 上游 5xx，重试 3 次更稳妥；
            # 4xx 凭证/参数错误不重试，直接报错。
            target_url = f"{str(serper_url).rstrip('/')}/search"
            request_headers = {"Authorization": f"Bearer {serper_key}"}
            request_body = {"q": "openai", "num": 1}
            last_error: Exception | None = None
            for attempt_no in range(3):
                try:
                    response = await client.post(target_url, headers=request_headers,
                                                 json=request_body)
                    response.raise_for_status()
                    self.add("R02.1", "pass",
                                   f"serper 实打返回 200（第 {attempt_no + 1} 次）")
                    return
                except (httpx.TimeoutException, httpx.ConnectError) as exc:
                    last_error = exc
                except httpx.HTTPStatusError as exc:
                    if 500 <= exc.response.status_code < 600:
                        last_error = exc
                    else:
                        # 4xx 凭证 / 参数错误：不重试，直接抛出
                        raise
            raise last_error if last_error else RuntimeError("serper probe failed")
        await self._guard("R02.1", r02_1())

        async def r02_2():
            image_reading_flag = str(sandbox_env_vars.get("IMAGE_READING", "")).lower()
            if image_reading_flag != "on":
                if image_reading_flag == "off":
                    self.add("R02.2", "skip",
                                   "IMAGE_READING=off（显式关闭，不校验 VL）")
                else:
                    self.add(
                        "R02.2", "pass",
                        f"IMAGE_READING={image_reading_flag!r}"
                        "（未显式配置，平台默认 off，不校验 VL）")
                return
            missing_vl_fields = missing_fields(
                sandbox_env_vars, ("VL_API_URL", "VL_API_KEY", "VL_MODEL_ID"))
            if missing_vl_fields:
                raise RuntimeError(
                    f"IMAGE_READING=on 但缺少 {missing_vl_fields}；"
                    "本实例不使用图片理解时应显式置 IMAGE_READING=off")
            # VL 也是模型类校验：与 R01.x 同一入口，带重试（3 次内 1 次成功即过）
            try:
                await self._probe_ok(
                    client, "R02.2", sandbox_env_vars["VL_API_URL"],
                    sandbox_env_vars["VL_API_KEY"],
                    sandbox_env_vars["VL_MODEL_ID"], "VL")
            except Exception as exc:
                raise RuntimeError(
                    f"{exc!r}；本实例不使用图片理解时应显式置 IMAGE_READING=off")
        await self._guard("R02.2", r02_2())

    async def _r03_harness_version(self) -> None:
        """R03：harness 配置版本是否为最新已发布版本（门禁类型默认 warn 不阻断）。"""
        async def r03_1():
            harness_config_id = self.create_params.get("harness_config_id")
            harness_version_id = self.create_params.get("harness_config_version_id")
            if not harness_config_id or not harness_version_id:
                self.check("R03.1", False,
                                "create_params 缺少 harness 配置标识")
                return
            with get_connection() as conn:
                latest_row = conn.execute(
                    "SELECT MAX(id) AS m FROM harness_config_versions "
                    "WHERE config_id=? AND status='published'",
                    (harness_config_id,)).fetchone()
            latest_version_id = latest_row["m"] if latest_row else None
            self.check("R03.1", latest_version_id == harness_version_id,
                            f"当前版本 id={harness_version_id}，"
                            f"最新已发布 id={latest_version_id}",
                            f"版本 id={harness_version_id} 即最新已发布")
        await self._guard("R03.1", r03_1())

    def _r04_paths(self) -> None:
        """R04：提交体路径形态（桶内相对路径 / 沙箱绝对路径）。"""
        create_params = self.create_params
        config_bucket_name = strip_bucket(self._bucket())
        bad_path_fields = [
            field_name for field_name in
            ("traj_save_path", "skill_dir", "user_config_dir",
             "user_profile_dir", "agents_download_path")
            if create_params.get(field_name)
            and (str(create_params[field_name]).startswith("obs://")
                 or (bool(config_bucket_name)
                     and str(create_params[field_name]).startswith(config_bucket_name)))]
        self.check("R04.1", not bad_path_fields,
                        f"{bad_path_fields} 携带 obs:// 或桶前缀",
                        "路径均为桶内相对路径")
        # R04.2：skill 路径支持桶内相对路径 / 沙箱绝对路径两种形态
        skill_dir_path = str(create_params.get("skill_dir") or "")
        if skill_dir_path and (skill_dir_path.startswith("/")
                             or re.match(r"^[A-Za-z]:[\\/]", skill_dir_path)):
            valid_absolute = skill_dir_path.startswith("/") \
                or re.match(r"^[A-Za-z]:\\", skill_dir_path)
            self.check(
                "R04.2", bool(valid_absolute),
                f"skill_download_path={skill_dir_path!r} 既不是桶内相对路径，"
                "也不是合法的 Linux / Windows 绝对路径",
                f"skill 路径为绝对路径形态: {skill_dir_path!r}")
        else:
            self.add("R04.2", "pass", "skill 路径为桶内相对路径形态")

    def _r05_ttl(self) -> None:
        """R05：沙箱 TTL 下限（max_ttl >=1800，lease_ttl >=900）。"""
        sandbox_conf = self._sandbox()

        def is_positive_int(value) -> bool:
            return isinstance(value, int) and value > 0

        bad_ttl_fields = [
            field_name for field_name, ttl_value in
            (("max_ttl_second", sandbox_conf.get("max_ttl_second")),
             ("max_ttl_seconds", sandbox_conf.get("max_ttl_seconds")))
            if not is_positive_int(ttl_value) or ttl_value < 1800]
        self.check(
            "R05.1", not bad_ttl_fields,
            f"{bad_ttl_fields} 必须为正整数且 >=1800",
            f"max_ttl={sandbox_conf.get('max_ttl_second')}/"
            f"{sandbox_conf.get('max_ttl_seconds')}（>=1800）")
        lease_ttl = sandbox_conf.get("lease_ttl_seconds")
        self.check("R05.2", is_positive_int(lease_ttl) and lease_ttl >= 900,
                        f"lease_ttl_seconds={lease_ttl!r} 必须 >=900",
                        f"lease_ttl_seconds={lease_ttl}（>=900）")

    def _r06_windows(self) -> None:
        """R06：Windows 沙箱资源下限与必备 env 变量。"""
        active_key = self.instance_config.get("sandbox_active_key") or "x86_cpu"
        if "windows" not in str(active_key):
            skip_reason = f"sandbox_active_key={active_key}（非 windows）"
            self.add("R06.1", "skip", skip_reason)
            self.add("R06.2", "skip", skip_reason)
            return
        sandbox_section = self._sandbox().get("sandbox") or {}
        resources = sandbox_section.get("resources") or {}
        request_spec = resources.get("requests") or {}
        limit_spec = resources.get("limits") or {}
        resource_problems = [
            problem_name for problem_name, is_bad in (
                ("requests.cpu",
                 cpu_cores(request_spec.get("cpu", 0)) < 16),
                ("requests.memory",
                 memory_gb(request_spec.get("memory", "0")) < 32),
                ("limits.cpu < requests.cpu",
                 cpu_cores(limit_spec.get("cpu", 0))
                 < cpu_cores(request_spec.get("cpu", 0))))
            if is_bad]
        self.check("R06.1", not resource_problems,
                        f"windows 沙箱低于下限: {resource_problems}",
                        "资源满足下限")
        env_var_names = {env_item.get("name")
                       for env_item in (sandbox_section.get("env") or [])}
        missing_env_vars = sorted(WIN_ENV_REQUIRED - env_var_names)
        self.check("R06.2", not missing_env_vars,
                        f"windows 沙箱 env 缺少 {missing_env_vars}",
                        "windows env 变量齐全")

    def _r07_pipeline(self) -> None:
        """R07：多步骤流水线配置（run_config.pipeline）。

        R07.1 用 hive 自己的解析器（utils/pipeline.py）校验，与运行时同一套规则，
              避免平台判过、hive 启动即退出；
        R07.2 各步骤代码包已在准备阶段打好（门禁在准备之后执行）。
        """
        raw_pipeline = (self.instance_config.get("run_config") or {}).get("pipeline")
        if not raw_pipeline:
            self.add("R07.1", "skip", "未启用流水线")
            self.add("R07.2", "skip", "未启用流水线")
            return
        task_section = (self.instance_config.get("run_config") or {}).get("task") or {}
        # 与 hive.py main() 取沙箱类型的方式一致：sandbox 段的第一个键。
        sandbox_keys = list((self.instance_config.get("sandbox") or {}).keys())
        active_key = sandbox_keys[0] if sandbox_keys else "x86_cpu"
        try:
            hive_pipeline = _load_hive_pipeline_module()
            steps = hive_pipeline.parse_pipeline(
                raw_pipeline,
                default_tar=str(task_section.get("main_code_tar") or ""),
                default_python_file=str(task_section.get("main_python_file") or ""),
                sandbox_type=str(active_key),
            )
        except Exception as exc:
            self.add("R07.1", "fail", f"流水线配置不合法: {exc}")
            self.add("R07.2", "skip", "R07.1 未通过")
            return
        self.add("R07.1", "pass", " -> ".join(f"{s.id}({s.sandbox})" for s in steps))
        missing_tars = [f"{s.id}: {s.code_tar}" for s in steps
                        if s.code_tar and not os.path.isfile(s.code_tar)]
        self.check("R07.2", not missing_tars,
                   f"步骤代码包不存在: {missing_tars}", "各步骤代码包就绪")

    # ---------- 汇总与输出 ----------
    def _counts(self) -> dict:
        return {status: sum(1 for result in self.check_results
                            if result["status"] == status)
                for status in ("fail", "warn", "pass", "skip")}

    def summary_lines(self) -> list[str]:
        """末尾汇总：状态图例 + 计数 + 失败点表格（prettytable 框线）+ 结论。"""
        counts = self._counts()
        lines = [
            f"门禁汇总: {counts['fail']} fail / {counts['warn']} warn / "
            f"{counts['skip']} skip / {counts['pass']} pass / "
            f"{len(self.check_results)} 项",
        ]
        failed_results = self.fails()
        # 总开关 GATE.type=warn 时校验点照常全部执行并如实报错，
        # 但整体不阻断启动——结论行要如实反映「不阻断」。
        master_type = self.check_registry.get("GATE", ("", "gate"))[1]
        if failed_results:
            fail_table = PrettyTable()
            fail_table.field_names = ["校验点", "类别", "详情"]
            for result in sorted(failed_results,
                                 key=lambda r: _order_key(r["id"])):
                fail_table.add_row([
                    result["id"], result["category"],
                    _wrap_detail(result["detail"], _FAIL_DETAIL_MAX_WIDTH)])
            fail_table.set_style(TableStyle.DOUBLE_BORDER)
            fail_table.align = "l"
            table_lines = fail_table.get_string().splitlines()
            # 标题栏：与表格同宽，「失败点汇总」居中、两侧 ─ 填充
            table_width = _display_width(table_lines[0])
            title = "失败点汇总"
            fill = max(0, table_width - _display_width(title) - 2)
            lines.append("─" * (fill // 2) + f" {title} "
                         + "─" * (fill - fill // 2))
            lines += table_lines
            if master_type == "warn":
                lines.append(f"门禁结论: ⚠ GATE.type=warn："
                             f"{len(failed_results)} 个校验点未通过，不阻断启动，继续启动")
            else:
                lines.append("门禁结论: × 未通过，停止启动。请逐项更正后重新启动，涉及任务侧修改请上传到新的obs路径。")
        else:
            lines.append("门禁结论: √ 通过，继续启动")
        return lines

    def write_main_log(self) -> str:
        """把末尾汇总写入 main.log 并关闭日志句柄；返回 main.log 路径。"""
        if not self.log_opened:
            raise RuntimeError("main.log 未打开（目录不可写或磁盘异常）")
        self.gate_logger.info("\n".join(self.summary_lines()))
        timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.gate_logger.info(
            f"{'=' * 24} 门禁结束 {timestamp_str} 实例 {self.instance_id} "
            f"{'=' * 24}\n")
        for log_handler in self.gate_logger.handlers:
            log_handler.flush()
            log_handler.close()
        return self.main_log_path


async def run_prestart_gate(inst: dict, config_path: str) -> dict:
    """执行启动前门禁 → {"passed", "error_summary", "results", ...}。

    1. 解析 prestart_gate_checks.json 配置，按配置执行各校验点；
    2. 生成 main.log，记录门禁执行过程与结果；
    3. 返回门禁结果字典，供接线层（_prepare_and_launch）判断是否继续启动。

    总开关 GATE.type：gate=按结果定成败（任一 fail → passed=False）；
    warn=**仍逐个执行全部校验点并如实报错**，但整体不阻断生产（passed 恒
    True）；skip=不执行任何校验点，直接放行。
    """
    gate = PrestartGate(inst, config_path)
    master_type = gate.check_registry.get("GATE", ("", "gate"))[1]
    if not gate.check_registry or master_type == "skip":
        # 总开关 skip（或配置缺失/损坏）：门禁整体不执行，直接放行。
        # 注意 warn 不走这条捷径——仍逐个执行全部校验点、如实报错，
        # 只是不阻断启动（passed 恒 True）。
        skip_reason = ("校验点配置缺失/解析失败，按 skip 处理"
                       if not gate.check_registry
                       else "总开关 GATE.type=skip")
        gate._note(f"门禁跳过：{skip_reason}，直接放行，不执行校验点")
        try:
            log_path = gate.write_main_log()
        except Exception as exc:
            log_path = f"(main.log 写入失败: {exc})"
        return {"passed": True, "error_summary": "",
                "fail_count": 0, "warn_count": 0, "skip_count": 0,
                "pass_count": 0, "total": 0, "results": [],
                "log_path": log_path}
    try:
        await gate.run()
    except Exception as exc:  # 顶层兜底：门禁自身异常按未通过处理
        logger.exception("实例 %s 启动前门禁内部错误", gate.instance_id)
        gate.add("GATE", "fail", f"门禁内部错误: {exc!r}")
    try:
        log_path = gate.write_main_log()
    except Exception as exc:
        log_path = f"(main.log 写入失败: {exc})"
    failed_results = gate.fails()
    if master_type == "warn":
        # 总开关 warn：校验点已照常逐个执行、结果如实记录（含 fail），
        # 但整体不影响生产——passed 恒 True，只把失败清单带回提示。
        passed = True
        error_summary = ("门禁 GATE.type=warn（不阻断启动），校验点未通过: "
                         + ", ".join(f"{result['id']}:{result['category']}"
                                     for result in failed_results)[:280]
                         + "，详情见 main.log") if failed_results else ""
    else:
        # gate：任一 fail（含被门禁类型降级后仍为 fail 的点）→ 未通过；
        # warn/skip 不阻断。需要临时放行某个校验点时，改其 type 即可。
        passed = not failed_results
        error_summary = ("启动前门禁未通过（"
                        + ", ".join(f"{result['id']}:{result['category']}"
                                    for result in failed_results)[:280]
                        + "），详情见 main.log") if failed_results else ""
    counts = gate._counts()
    return {"passed": passed, "error_summary": error_summary,
            "fail_count": counts["fail"], "warn_count": counts["warn"],
            "skip_count": counts["skip"], "pass_count": counts["pass"],
            "total": len(gate.check_results),
            "results": gate.check_results, "log_path": log_path}


def append_main_log(config_path: str, message: str) -> str:
    """向实例 main.log 追加文本（门禁接线层异常兜底用）。"""
    try:
        log_path = _main_log_path(config_path)
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as log_file:
            log_file.write(message.rstrip("\n") + "\n")
        return log_path
    except Exception as exc:
        logger.warning("append_main_log 失败 (%s): %r", config_path, exc)
        return ""
