"""
Agent Distillation Task Runner

A configuration-driven task orchestration system for running AI Agent tasks
in remote sandboxed environments (k8s/docker). 
- openclaw
- openclaw-tui
- hermes
- claude-code
"""

from __future__ import annotations

import argparse
import asyncio
import contextvars
import copy
import json
import logging
import os
import re
import random
import shlex
import shutil
import subprocess
import tarfile
import threading
import time
import traceback
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field, fields
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from typing import Optional, List

import aiofiles
from omegaconf import OmegaConf, DictConfig

from execution_client.client.client import ExecutionClient, make
from execution_client.core.error_code import ErrorCode
from execution_client.core.logger import init_logger, get_logger
from execution_client.core.utils import generate_random_port #  get_obsutil_downloader_command, get_obsutil_uploader_command
from execution_client.models.request import EnvMakeRequest, ExtendExecCommand, ExtendUploadFile
from execution_client.models.response import Result

from env_sdk.compat.legacy_adapter import build_make_config   # 安装新版sdk, 新增导入该项
from prepare_config import (
    _FRAMEWORK_LAYOUTS,
    load_yaml_config,
    prepare_local_agent_config,
    adapt_layout_for_windows,
    taichu_agent_root,
    HiveError,
    _log_sandbox_detail,
    _classify_task_stdout,
    ERROR_CATALOG,
)
from utils.harmony_pc_x86_util import (
    HarmonyPcX86ExecutionClient,
    _setup_harmony_obsutil,
    adapt_layout_for_harmony,
    collect_guest_env,
)
from utils.throttle import ThrottleController, build_from_config
from utils.pipeline import (
    EXTRA_CONFIG_FILE,
    STEPS_DIR_NAME,
    UPLOAD_MARK_STEP,
    PipelineConfigError,
    PortSpec,
    StepConfig,
    build_step_input,
    code_extract_dir,
    code_root_of,
    compute_resume_points,
    extra_config_env,
    import_env,
    import_inputs,
    normalize_result,
    parse_pipeline,
    resolve_output,
    restore_plan,
    restore_source_root,
    step_dir,
    upstream_dir,
)
from utils.llm_proxy import (
    PROXY_CONFIG_NAME,
    PROXY_DIR_NAME,
    ProxyConfigError,
    build_proxy_config_and_rewrite,
)
from utils.win_util import (
    ps_command,
    ps_copy_skill_command,
    _setup_windows_obsutil,
    _start_llm_proxy_windows,
    _gen_proxy_summary_windows,
    _windows_env_assign,
    _start_openclaw_gateway_windows,
    _start_jiuwenswarm_gateway_windows,
    _stop_jiuwenswarm_gateway_windows,
    _run_main_script_windows,
    _read_remote_log,
    _patch_taichu_image_reading
)
# Module-level logger
logger = get_logger()

# Async lock for file writes
_file_lock = asyncio.Lock()

# ContextVar for per-task log routing
_current_task_idx = contextvars.ContextVar('current_task_idx', default=None)

# Default timeout for OBS download operations (seconds)
OBS_DOWNLOAD_TIMEOUT = 1200
OBS_UPLOAD_TIMEOUT = 900
THROTTLE_FLOOR = 50

# 本地网关（llm_proxy_lite）随 main_code_tar 分发，并非所有代码包都带它：
# 历史 openclaw-task 版本和 DSH 分支都没有这个模块（实测 60 个 tar 里只有少数几个有）。
# proxy_enable 默认开启后，必须先确认代码包真的自带该模块，否则改写 URL 到
# 127.0.0.1:5001 会把任务全跑挂，所以按 tar 路径缓存一次索引扫描结果。
_PROXY_TAR_CACHE: dict[str, bool] = {}


_TAR_TOP_DIR_CACHE: dict[str, str] = {}


def _tar_top_dir(tar_path: str) -> str:
    """tar 里唯一的顶层目录名（流水线后续步骤自带代码仓时的 cwd）。读不出就退回 tar stem。"""
    cached = _TAR_TOP_DIR_CACHE.get(tar_path)
    if cached is not None:
        return cached
    top = Path(tar_path).stem
    try:
        with tarfile.open(tar_path, "r:*") as tf:
            heads = {n.lstrip("./").split("/", 1)[0] for n in tf.getnames() if n.lstrip("./")}
        if len(heads) == 1:
            top = heads.pop()
    except (OSError, tarfile.TarError):
        pass
    _TAR_TOP_DIR_CACHE[tar_path] = top
    return top


def _code_tar_has_llm_proxy(tar_path: str) -> bool:
    """main_code_tar 里是否包含 llm_proxy_lite/app.py。

    只看 tar 的文件名索引（不读内容），单个 tar 约 1 MB、几十毫秒；
    结果按路径缓存，一个实例（多 task）只扫一次。异常一律当「没有」，
    宁可少一层网关，也不要让任务因为探测失败而中止。
    """
    if not tar_path:
        return False
    cached = _PROXY_TAR_CACHE.get(tar_path)
    if cached is not None:
        return cached
    ok = False
    try:
        with tarfile.open(tar_path, "r:*") as tf:
            ok = any(n.endswith("llm_proxy_lite/app.py") for n in tf.getnames())
    except Exception:
        ok = False
    _PROXY_TAR_CACHE[tar_path] = ok
    return ok


@dataclass(frozen=True)
class TaskOutcome:
    """单个任务的最终结果，供并发控制器消费。"""

    status: str
    error_code: str = ""
    detail: str = ""


def _throttle_enabled(run_cfg) -> bool:
    """只读取 run_config.throttle.enabled；配置缺失或无效时默认关闭。"""
    try:
        cfg = run_cfg.get("throttle")
        return bool(cfg and cfg.get("enabled", False))
    except Exception:
        return False


# ============================================================================
# Agent framework — module-level switch
# ============================================================================

# 每框架的目录布局 — 数据源在 prepare_config._FRAMEWORK_LAYOUTS, 此处仅按当前框架
# 选取布局快照 (运行时可变, set_agent_framework 切换)。框架名不再做模块级全局,
# 由 main() 注入 SandboxConfig.harness_type (同 sandbox_type), 方法读
# self.config.sandbox_config.harness_type。
_FW: dict = _FRAMEWORK_LAYOUTS["openclaw"]
_JIUWENSWARM_TYPES = {"jiuwenswarm", "jiuwenswarm-dev", "jiuwenswarm-xiaoyi"}


def _sandbox_home(sandbox_type: str) -> str:
    """Return the fixed home directory for the selected sandbox platform."""
    if sandbox_type == "windows":
        return r"C:\Users\win11admin"
    if sandbox_type == "harmony_pc_x86":
        return "/data/local/tmp/taichu-pc/home/ma-user"
    return "/home/ma-user"


def set_agent_framework(name: str, sandbox_type: str = "x86_cpu", home: str = "/home/ma-user") -> str:
    """Set the module-level framework layout switch. Called from ``main()`` exactly once.

    sandbox_type == "windows" 时先对布局做 adapt_layout_for_windows 转换。
    返回规范化后的框架名, 供 main() 注入 SandboxConfig.harness_type。
    """
    global _FW
    name = (name or "").strip().lower()
    if name not in _FRAMEWORK_LAYOUTS:
        raise RuntimeError(
            f"harness_type 必须是 {_FRAMEWORK_LAYOUTS.keys()}, got {name!r}"
        )
    layout = _FRAMEWORK_LAYOUTS[name]
    if sandbox_type == "windows":
        layout = adapt_layout_for_windows(layout, home)
    elif sandbox_type == "harmony_pc_x86":
        layout = adapt_layout_for_harmony(layout, home)
    _FW = layout
    return name


def get_obsutil_downloader_command(
    s3_config, objects_storage_path, bucket_path, *, incremental=False, jobs=None
):
    command = f"{s3_config.s3_download_script} cp {s3_config.bucket_name}/{bucket_path} {objects_storage_path} -r -f"
    if incremental:
        command += " -u"
    if jobs is not None:
        command += f" -j={jobs}"
    return command


def get_obsutil_uploader_command(s3_config, local_folder_absolute_path, bucket_path):
    command = f"{s3_config.s3_download_script} cp {local_folder_absolute_path} {s3_config.bucket_name}/{bucket_path} -r -f"
    return command


# obsutil 把进度条和摘要写进 stderr（成功时也写）, 直接判定「stderr 非空即告警」
# 会在每次成功上传时刷一串 WARNING。这里只剔除这些已知噪音行。
_OBSUTIL_STDERR_NOISE = re.compile(
    r"^\[[#\-]+\]"                      # 进度条行: [----] / [####] 开头
    r"|\d+\.\d+%\s"                     # 任意进度百分比
    r"|\btps:\S*"                       # ... tps:0.00 ?/s
    r"|\bTotal Size\b"                  # 摘要: Total Size
    r"|\bUpload successfully\b"         # 摘要: Upload successfully
    r"|\bCost \[\d+\]"                  # 摘要: cost [41], status [200]
)


def _meaningful_stderr(stderr: str) -> str:
    """剔除 obsutil 进度条/摘要行, 只留真正的报错文本。"""
    return "\n".join(
        line for line in (stderr or "").splitlines()
        if line.strip() and not _OBSUTIL_STDERR_NOISE.search(line)
    )


class TaskFileHandler(logging.Handler):
    """Routes log records to per-task files based on ContextVar."""

    def __init__(self, log_dir):
        super().__init__()
        self.log_dir = log_dir
        self._files = {}

    def emit(self, record):
        task_idx = _current_task_idx.get()
        if task_idx is None:
            return
        try:
            if task_idx not in self._files:
                path = os.path.join(self.log_dir, f"task-{task_idx}.log")
                self._files[task_idx] = open(path, 'a', encoding='utf-8')
            msg = self.format(record)
            self._files[task_idx].write(msg + '\n')
            self._files[task_idx].flush()
        except Exception:
            self.handleError(record)

    def close(self):
        for f in self._files.values():
            f.close()
        self._files.clear()
        super().close()


class DropSandboxDetailFilter(logging.Filter):
    """
    过滤器: 丢掉带 record.sandbox_detail=True 的记录。
    应用在控制台 StreamHandler 上——沙箱执行 stdout/stderr 详情只写 task-<idx>.log,
    不刷进 nohup.log, 也不出现在门禁专用 main.log（后者本就不再接收 hive 日志）。
    """
    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(record, "sandbox_detail", False)


# ============================================================================
# Configuration Dataclasses
# ============================================================================

@dataclass
class ObsBucketConfig:
    """OBS bucket configuration for traj and skill storage."""
    download_timeout: int = OBS_DOWNLOAD_TIMEOUT
    upload_timeout: int = OBS_UPLOAD_TIMEOUT
    s3_download_script: str = "obsutil"
    traj_save_bucket: str = "obs://rl-agentdata"
    traj_save_path: str = ""
    skill_download_path: str = "skills/260325/skill_localize/skills_library"
    user_profile_download_path: str = ""
    user_config_download_path: str = ""
    agents_download_path: str = ""
    default_skills: list = field(default_factory=list)

    def __post_init__(self):
        for field_name, field_value in self.__dataclass_fields__.items():
            value = getattr(self, field_name)
            if isinstance(value, str):
                setattr(self, field_name, re.sub(r'\s+', '', value))


@dataclass
class SandboxConfig:
    """Sandbox environment configuration."""
    sandbox_type: str = "x86_cpu"   # "x86_cpu"(Linux) | "windows" | "harmony_pc_x86"
    harness_type: str = "openclaw"  # 框架名(openclaw/hermes/opencode/...), 注入自 run_cfg.harness_type
    home: str = ""
    workspace: str = ""
    result_workdir: str = ""
    result_log: str = "run.log"
    data_config_path: str = ""
    harness_dir: str = field(default_factory=lambda: _FW["harness_dir"])
    default_skill_path: str = ""
    harness_sandbox_config_file: str = field(default_factory=lambda: _FW["harness_sandbox_config"])
    harness_local_config_file: str = field(default_factory=lambda: _FW["harness_local_config"])
    # 沙箱镜像全名。仅用于按镜像决定是否执行镜像专属的辅助步骤
    image: str = ""
    # openclaw用于启动gateway
    openclaw_bash: str = "/usr/local/node24/bin/openclaw"
    gateway_log: str = "gateway.log"
    proxy_log: str = "proxy.log"
    openclaw_gateway_port: int = 18789  # 固定端口(task config 模板 gateway_ws_url 的默认值)
    openclaw_start_timeout: int = 10
    user_proxy_model_local_file: str = "uploads/user_proxy_model.json"
    user_proxy_model_remote_file: str = "configs/user_proxy_model.json"

    def __post_init__(self):
        # 路径按 sandbox_type 选 Pure*Path 派生; Linux 结果与旧类体默认值逐字节一致。
        if not self.home:
            self.home = _sandbox_home(self.sandbox_type)
        cls = PureWindowsPath if self.sandbox_type == "windows" else PurePosixPath
        if not self.workspace:
            self.workspace = str(cls(self.home, "workspace"))
        if not self.result_workdir:
            self.result_workdir = str(cls(self.workspace, "workdir"))
        if not self.data_config_path:
            self.data_config_path = str(cls(self.workspace, "config"))
        if not self.default_skill_path:
            if self.harness_type in _JIUWENSWARM_TYPES:
                self.default_skill_path = str(cls(_FW["workspace_base"], "skills"))
            elif self.harness_type == "taichu":
                # 默认技能落到 main 分身的 meta_data/skills
                self.default_skill_path = str(cls(taichu_agent_root("main", self.home, cls),
                                                  "meta_data", "skills"))
            else:
                self.default_skill_path = str(cls(self.harness_dir, "skills"))
        if self.sandbox_type == "windows":
            self.openclaw_bash = "openclaw"


@dataclass
class TaskConfig:
    """Main task configuration."""
    run_config_file: str
    task_input_path: str = "uploads/configs"
    task_output_path: str = "outputs"
    task_complete_record: str = "complete.jsonl"
    task_failed_record: str = "failed.jsonl"
    # 「重跑失败」从源实例继承来的成功名单。单独成文件，不进 complete.jsonl ——
    # 平台按 complete.jsonl 行数算 completed_tasks，混在一起会让新实例一开始
    # 就顶着源实例的成功数。这里只作为跳过名单读取。
    task_inherited_record: str = "complete.inherited.jsonl"
    # 多节点流水线的下一阶段：平台写入上一阶段通过的样本名单，存在时只跑名单里的 config。
    task_include_record: str = "include.jsonl"
    task_download_path: str = "downloads"
    main_code_tar: str = "uploads/openclaw-task.tar"
    main_code_dir: str = ""
    main_python_file: str = "harness_automation.py"
    main_python_timeout: int = 36000
    # 单 query 超时(秒)。>0 时由 _upload_data_config 在上传副本里覆盖
    # queries[].timeout; <=0 表示沿用任务配置自带的原值。平台侧按
    # 沙箱 max_ttl_second - 1200s 算出该值并写进 config.yaml, 注入点在 hive 侧
    # —— 原始任务配置不被改写。
    query_timeout: int = 0
    openclaw_gateway_timeout: int = 300
    simple_bash_timeout: int = 20
    suffix_api_keys: bool = False  # true: 给模型 key 追加沙箱标识后缀(自部署模型 user_id)
    enable_pip_install: bool = False  # true: 起主脚本前先 pip install -r requirements.txt
    model_api_key: str = ""  # 主 agent 原始 key(平台传入), suffix_api_keys 时在 hive 里打后缀
    model_base_url: str = ""  # 主 agent 原始 URL（前端表单写入实例 config.yaml）
    harness_md: list = field(default_factory=list)  # 平台选定 harness 配置 md 的本地绝对路径列表
    proxy_enable: bool = False  # true: 启动 openclaw-task/llm_proxy_lite
    obs_config: ObsBucketConfig = None  # field(default_factory=ObsBucketConfig)
    sandbox_config: SandboxConfig = field(default_factory=SandboxConfig)
    run_input_config_files: set = field(default_factory=set)
    run_output_complete_record: set = field(default_factory=set)
    # 上一轮遗留的 failed.jsonl 内容（累计语义）。运行结束时与本轮结果合并重写。
    run_previous_failed: set = field(default_factory=set)
    # 本轮真正跑出来的结果，供 _rewrite_failed_record 合并用。
    # 不能复用 run_output_complete_record —— 它初始化时已含历史成功记录。
    run_round_success: set = field(default_factory=set)
    run_round_failed: set = field(default_factory=set)
    # 多步骤流水线（run_config.pipeline，见 utils/pipeline.py）。为空 = 原有单步流程。
    pipeline_steps: list = field(default_factory=list)
    # 按步限流：step_id -> asyncio.Semaphore，只给配置了 max_concurrency 的步骤建。
    step_semaphores: dict = field(default_factory=dict)
    task_steps_record: str = "steps.jsonl"
    # 步骤级续跑（run_config.pipeline.resume_steps，只给多节点流水线的阶段实例打开）：
    # config 文件名 -> ResumePoint，由 run_tasks 按 steps.jsonl 算出。
    pipeline_resume_steps: bool = False
    pipeline_resume: dict = field(default_factory=dict)


@dataclass
class DataConfig:
    """Data configuration parsed from JSON config files."""
    system: dict = field(default_factory=dict)
    input_dir: dict = field(default_factory=dict)
    agents: list[dict] = field(default_factory=list)
    queries: list[dict] = field(default_factory=list)
    gateway_ws_url: str = ""
    api_key: Optional[str] = None
    workspace_base: str = ""
    simulator_config: str = ""
    harness_type: str = ""


# ============================================================================
# Utility Functions
# ============================================================================

def run_cmd_stream(cmd: List[str], timeout: Optional[int] = None) -> int:
    """
    流式执行命令，实时打印 stdout 和 stderr。
    返回命令的退出码（0 表示成功）。
    """
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    # 定义读取函数
    def read_stream(stream, prefix):
        for line in iter(stream.readline, ''):
            if line:
                logger.info(f"{prefix}{line}")
        stream.close()

    # 创建两个线程分别读取 stdout 和 stderr
    t1 = threading.Thread(target=read_stream, args=(process.stdout, "[OUT] "))
    t2 = threading.Thread(target=read_stream, args=(process.stderr, "[ERR] "))
    t1.daemon = True
    t2.daemon = True
    t1.start()
    t2.start()

    # 等待进程结束，支持超时
    try:
        retcode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.terminate()          # 尝试终止
        try:
            process.wait(timeout=5)  # 给进程5秒清理
        except subprocess.TimeoutExpired:
            process.kill()           # 强制杀死
        raise                        # 重新抛出超时异常

    return retcode


def parse_data_config(data_config_file: str) -> DataConfig:
    """Parse a data config JSON file into a DataConfig dataclass."""
    with open(data_config_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    known = {f.name for f in fields(DataConfig)}
    return DataConfig(**{k: v for k, v in data.items() if k in known})


def check_bucket_path(bucket_path: str) -> str:
    if bucket_path and not bucket_path.endswith("/"):
        bucket_path += "/"
    return bucket_path


# ============================================================================
# Task Execution
# ============================================================================

class OpenClawDistillationTask:
    """Executes a single distillation task in a sandboxed environment."""

    # Windows 专属方法: 函数体在 utils/win_util.py, 这里挂成类属性让 self 自动绑定。
    _setup_windows_obsutil = _setup_windows_obsutil
    _patch_taichu_image_reading = _patch_taichu_image_reading
    _setup_harmony_obsutil = _setup_harmony_obsutil
    _start_llm_proxy_windows = _start_llm_proxy_windows
    _gen_proxy_summary_windows = _gen_proxy_summary_windows
    _windows_env_assign = _windows_env_assign
    _start_openclaw_gateway_windows = _start_openclaw_gateway_windows
    _start_jiuwenswarm_gateway_windows = _start_jiuwenswarm_gateway_windows
    _stop_jiuwenswarm_gateway_windows = _stop_jiuwenswarm_gateway_windows
    _run_main_script_windows = _run_main_script_windows
    _read_remote_log = _read_remote_log

    def _proxy_active(self) -> bool:
        """本地网关是否真正生效：开关打开 **且** 代码包自带 llm_proxy_lite。

        proxy_enable 现在默认开启（新建/复制实例都默认带上网关日志），但历史
        openclaw-task 版本和 DSH 分支的 tar 里没有 llm_proxy_lite。那种情况必须
        整体跳过：_prepare_local_configs 会先把 base_url 改写到 127.0.0.1:5001，
        再在沙箱里 python llm_proxy_lite/app.py —— 模块不存在时每个任务都会 C005，
        模型流量也会指向不存在的本地端口，等于把整个实例跑挂。
        跳过一次只警告一行，避免多 task 刷屏。
        """
        if not self.config.proxy_enable:
            return False
        if _code_tar_has_llm_proxy(self.config.main_code_tar):
            return True
        if not self._proxy_warned:
            self._proxy_warned = True
            self.logger.warning(
                "proxy_enable=true 但 main_code_tar 不含 llm_proxy_lite，已跳过本地网关: "
                f"{self.config.main_code_tar}"
            )
        return False

    def _active_sandbox_env(self):
        """当前 sandbox 模板的 env 列表，供鸿蒙 guest 显式注入。

        鸿蒙模拟器内的 shell 不继承 Pod 的 sandbox.env（只拿到 env.sh 里的少量
        变量），所以由 hive 侧读出配置里的 env，交给客户端在每条 guest 命令前
        export —— 与 Windows 的 _windows_env_assign 同一思路。
        """
        sandbox_type = self.config.sandbox_config.sandbox_type
        try:
            template = self.global_config.sandbox[sandbox_type].sandbox
            env = template.get("env") if template is not None else None
        except (KeyError, AttributeError, TypeError):
            return []
        return list(env or [])

    def __init__(self, config: TaskConfig):
        self.logger = logger
        self.config = config
        self.complete_record_file: str = ""
        self.failed_record_file: str = ""
        self._proxy_warned = False

        yaml_config = load_yaml_config(self.config.run_config_file)
        self.global_config = yaml_config
        self.client_config = self._init_config(yaml_config)
        self.execution_client: Optional[ExecutionClient] = None

        # 每个任务一个沙箱(=一个 env_id), 取 uuid 作为 key 后缀。
        # env_id = f"{sandbox_id_prefix}-{uuid4().hex}"
        self.sandbox_suffix: str = self.client_config.env_make.env_id.rsplit("-", 1)[-1]
        # 主 agent 原始 key(平台传入), 保持原样; 后缀在 _prepare_local_configs 里做文件内容替换
        self.model_api_key: str = self.config.model_api_key or ""
        # 本地配置路径(共享模板)。每个任务复制成独立副本再改写上传, 副本路径由 _prepare_local_configs 生成。
        self.local_config_file: str = self.config.sandbox_config.harness_local_config_file
        self.local_model_config_file: str = self.config.sandbox_config.user_proxy_model_local_file
        self.local_proxy_config_file: str = ""
        self.proxy_ports: list[int] = []
        # 流水线第一步注入到主脚本命令前的 `export ...; ` 与超时覆盖；单步流程保持空值。
        self._step_env_prefix: str = ""
        # 流水线第一步要导入的上游结果（_execute_task 里在启动 harness 前下载）；未启用时为空。
        self._step_imports: list = []
        self._main_script_timeout: int = 0


    def _init_config(self, yaml_config: DictConfig) -> DictConfig:
        """Initialize and return the client config with runtime values."""
        s3 = yaml_config.s3
        sandbox_id_prefix = yaml_config.sandbox_id_prefix
        config = copy.deepcopy(yaml_config)
        config = build_make_config(self.config.sandbox_config.sandbox_type, config=yaml_config)
        config.s3 = s3
        config.env_make.env_id = f"{sandbox_id_prefix}-{uuid.uuid4().hex}"

        # Ensure output directories exist
        self.complete_record_file = os.path.join(
            self.config.task_output_path, self.config.task_complete_record
        )
        record_dir = os.path.dirname(self.complete_record_file)
        if record_dir:
            Path(record_dir).mkdir(parents=True, exist_ok=True)

        self.failed_record_file = os.path.join(
            self.config.task_output_path, self.config.task_failed_record
        )
        return config

    async def _save_record(self, file_path: str, config: str) -> None:
        """Append a config filename to a record file, and track this round's result.

        累加到 run_round_success / run_round_failed 是给 _rewrite_failed_record 用的：
        它要在运行结束时算出「累计失败 ∪ 本轮失败 − 本轮成功」。
        不能事后重读 complete.jsonl 来判断本轮成功 —— 那里面还有历史成功记录。
        """
        if not config:
            self.logger.error(f"save_record error: config={config}, file_path={file_path}")
            return

        config_basename = os.path.basename(config)
        is_success = file_path == self.complete_record_file
        bucket = (
            self.config.run_round_success if is_success
            else self.config.run_round_failed
        )
        bucket.add(config_basename)

        async with _file_lock:
            async with aiofiles.open(file_path, "a", encoding="utf-8") as f:
                await f.write(config_basename + "\n")

    async def _upload_file(self, file_info: str, local_path: str, remote_path: str) -> None:
        """Upload a file to the sandbox."""
        upload_request = ExtendUploadFile(upload_path=local_path, remote_path=remote_path)
        result = await self.execution_client.extend(args=upload_request.to_dict())
        if result.code != ErrorCode.SUCCESS[0]:
            detail = f"{file_info}: {local_path} -> {remote_path}"
            self.logger.error(f"[C002] upload failed: {detail}")
            _log_sandbox_detail(self.logger, f"upload_file failed — {detail}",
                                result, level=logging.ERROR)
            raise HiveError("C002", detail=detail, sandbox_result=result)

    def _prepare_local_configs(self, data_config_file: Optional[str] = None, port: Optional[str] = None) -> None:
        """每个任务复制出两份独立副本(harness 配置 + user_proxy_model.json), 再在副本上
        改写代理 URL / 打 key 后缀 / 写主 key / 写端口。副本按 env_id 隔离, 无需锁。
        """
        env_id = self.client_config.env_make.env_id
        local_dir = Path(self.config.task_output_path) / "sandbox_harness_configs" / env_id
        local_dir.mkdir(parents=True, exist_ok=True)
        self.local_config_file = str(local_dir / Path(self.config.sandbox_config.harness_local_config_file).name)
        self.local_model_config_file = str(local_dir / Path(self.config.sandbox_config.user_proxy_model_local_file).name)
        shutil.copy2(self.config.sandbox_config.harness_local_config_file, self.local_config_file)
        shutil.copy2(self.config.sandbox_config.user_proxy_model_local_file, self.local_model_config_file)

        # 1) 可选代理 URL 改写：和 suffix_api_keys 一样只修改当前沙箱副本。
        if self._proxy_active():
            self.local_proxy_config_file = str(local_dir / PROXY_CONFIG_NAME)
            try:
                proxy_config = build_proxy_config_and_rewrite(
                    self.local_config_file,
                    self.local_model_config_file,
                    self.local_proxy_config_file,
                    main_base_url=self.config.model_base_url,
                )
            except ProxyConfigError as exc:
                raise HiveError("C005", detail=f"llm proxy config: {exc}") from exc
            self.proxy_ports = [
                int(entry["local_ip"].rsplit(":", 1)[1])
                for entry in proxy_config.values()
            ]

        # 2) user_proxy_model.json 读取再追加后缀(provider 注入前做, 保证注入的 provider 也带后缀)
        if bool(self.config.suffix_api_keys):
            model_cfg = json.loads(Path(self.local_model_config_file).read_text(encoding="utf-8"))
            for agent in model_cfg.values():
                if isinstance(agent, dict) and agent.get("api_key"):
                    agent["api_key"] = agent["api_key"] + f"_{self.sandbox_suffix}"
            Path(self.local_model_config_file).write_text(
                json.dumps(model_cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )

        # 3) provider 注入 + agent 预注册 + 路径本地化, 全部走 prepare_config
        oc_agent_names = (
            self._derive_agent_names(data_config_file)
            if self.config.sandbox_config.harness_type in {"openclaw", "openclaw-tui"}
            and data_config_file else []
        )
        sandbox_cfg = self.config.sandbox_config
        prepare_local_agent_config(
            self.config.sandbox_config.harness_type,
            data_config_file,
            self.local_config_file,
            self.local_model_config_file,
            home=sandbox_cfg.home,
            sandbox_type=sandbox_cfg.sandbox_type,
            oc_agent_names=oc_agent_names,
        )

        # 4) 主 key 后缀: 用「原始 key + 后缀」直接替换文件里出现的原始 key
        if self.model_api_key and bool(self.config.suffix_api_keys):
            suffixed = self.model_api_key + f"_{self.sandbox_suffix}"
            content = Path(self.local_config_file).read_text(encoding="utf-8")
            content = content.replace(self.model_api_key, suffixed)
            Path(self.local_config_file).write_text(content, encoding="utf-8")

        # 5) 端口本地写进 openclaw.json 副本再上传
        if port is not None:
            data = json.loads(Path(self.local_config_file).read_text(encoding="utf-8"))
            if "gateway" in data:
                data["gateway"]["port"] = int(port)
            Path(self.local_config_file).write_text(
                json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )

        self.logger.info(
            f"local config copies: agent={self.local_config_file}\nmodel={self.local_model_config_file}"
        )

    async def _upload_proxy_config(self) -> None:
        """Upload per-sandbox proxy_config.json into the extracted main code."""
        if not self._proxy_active():
            return
        PathCls = (
            PureWindowsPath
            if self.config.sandbox_config.sandbox_type == "windows"
            else PurePosixPath
        )
        code_stem = Path(self.config.main_code_tar).stem
        remote_config = str(PathCls(
            self.config.sandbox_config.workspace,
            code_stem,
            PROXY_DIR_NAME,
            PROXY_CONFIG_NAME,
        ))
        await self._upload_file(
            "llm proxy config", self.local_proxy_config_file, remote_config
        )

    async def _setup_llm_proxy(self, data_config_file: str, sandbox_type: str) -> None:
        """Prepare configs, upload routing and start the optional proxy plugin."""
        if not self._proxy_active():
            return
        await asyncio.to_thread(self._prepare_local_configs, data_config_file, None)
        await self._upload_proxy_config()
        await self._start_llm_proxy(sandbox_type)

    async def _copy_agent_config(self, data_config_file, port: Optional[str] = None) -> None:
        """复制两份独立副本 → 改写 → 上传 agent config + user_proxy_model。

        每任务一份副本(env_id 隔离), 无需锁; port 不为 None(openclaw)时把端口写进副本。
        taichu 会额外生成并上传每个 agent 的 .taichu.<persona>.json 专属配置。
        """
        await asyncio.to_thread(self._prepare_local_configs, data_config_file, port)
        remote_path = self.config.sandbox_config.harness_sandbox_config_file
        await self._upload_file("agent config", self.local_config_file, remote_path)
        if self.config.sandbox_config.harness_type == "pi":
            # 平台方案文件叫 pi_settings.json，实例创建时已规范化为 settings.json；
            # Pi 运行时只读取与 models.json 同级的 settings.json（压缩策略在这里配）。
            source_settings = (Path(self.config.sandbox_config.harness_local_config_file)
                               .parent / "settings.json")
            if source_settings.is_file():
                path_cls = (PureWindowsPath
                            if self.config.sandbox_config.sandbox_type == "windows"
                            else PurePosixPath)
                remote_settings = path_cls(remote_path).parent / "settings.json"
                await self._upload_file("pi settings", str(source_settings),
                                        str(remote_settings))
            else:
                self.logger.debug(
                    f"pi settings.json 不存在，跳过上传: {source_settings}")
        await self._upload_user_proxy_model_config()
        if self.config.sandbox_config.harness_type == "taichu":
            await self._upload_taichu_persona_configs()
        self.logger.info(f"Copied agent config: {self.local_config_file} -> {remote_path}")

    async def _upload_taichu_persona_configs(self) -> None:
        """上传 taichu 每个 persona 的专属配置 .taichu.<persona>.json。"""
        config_dir = Path(self.local_config_file).parent
        # 远端路径是 Windows 形态时必须用 PureWindowsPath 取父目录：
        # POSIX Path 不把反斜杠当分隔符，parent 会塌缩成 "."，沙箱会拒绝相对路径。
        path_cls = (PureWindowsPath if self.config.sandbox_config.sandbox_type == "windows"
                    else PurePosixPath)
        remote_cfg_dir = path_cls(
            self.config.sandbox_config.harness_sandbox_config_file).parent
        model_cfg = json.loads(Path(self.local_model_config_file).read_text(encoding="utf-8"))
        uploaded = 0
        for agent_name in model_cfg:
            if agent_name == "user_simulator":
                continue
            local_persona = config_dir / f".taichu.{agent_name}.json"
            if not local_persona.is_file():
                self.logger.warning(
                    f"taichu persona config 缺失（_prepare_taichu 未生成）: {local_persona}")
                continue
            remote_persona = remote_cfg_dir / f".taichu.{agent_name}.json"
            await self._upload_file(
                f"taichu persona config {agent_name}",
                str(local_persona),
                str(remote_persona))
            self.logger.info(
                f"taichu persona config: {local_persona} -> {remote_persona}")
            uploaded += 1
        self.logger.info(
            f"Uploaded {uploaded} taichu persona configs -> {remote_cfg_dir}")

    # ---- 临时补丁: Linux 镜像缺的 obsutil 凭据 / 辅助目录 -------------------------
    # TODO: 稳定后并入 utils/win_util.py 的 _WINDOWS_AUX_DIRS_BY_IMAGE（改成跨平台表）。
    _LINUX_AUX_DIRS_BY_IMAGE = {
        "swr.cn-east-4.myhuaweicloud.com/rl_team/taichu-cli-linux:0.2.0": [
            ("/root/sandbox-log/windows/skills/serper",
             "taichu/user/agent_instances/sys_celia_main/meta_data/skills/serper"),
        ],
    }

    async def _setup_linux_obsutil(self) -> None:
        """Linux 沙箱补丁: 1) 用 platform/.env 的 IK/KK/EK 配置 obsutil; 2) 上传镜像缺的辅助目录。

        只对 _LINUX_AUX_DIRS_BY_IMAGE 里登记的镜像生效, 其他 Linux 镜像原样跳过。
        """
        from utils.win_util import _read_obs_credentials, _build_windows_aux_tar

        image = (self.config.sandbox_config.image or "").strip()
        aux_dirs = self._LINUX_AUX_DIRS_BY_IMAGE.get(image)
        if aux_dirs is None:
            return
        home = self.config.sandbox_config.home

        # 1) obsutil 凭据。镜像以 65532 运行且 HOME=/tmp, obsutil 默认读 $HOME/.obsutilconfig,
        #    这里不传 -config, 写到默认位置, 后续 hive 的 obsutil 调用无需额外参数。
        obsutil_exe = self.client_config.s3.s3_download_script
        ik, kk, ek = _read_obs_credentials()
        result = await self.execution_client.extend(args=ExtendExecCommand(
            command=["/bin/bash", "-c", f"{obsutil_exe} config -i={ik} -k={kk} -e={ek}"],
            timeout=self.config.simple_bash_timeout,
        ).to_dict())
        if result.code != ErrorCode.SUCCESS[0] or result.data["exit_code"] != 0:
            _log_sandbox_detail(self.logger, "obsutil config failed", result, level=logging.ERROR)
            raise HiveError("C001", detail="obsutil config", sandbox_result=result)
        self.logger.info(f"obsutil configured: {obsutil_exe} (endpoint={ek})")

        # 2) 辅助目录: tar 打包上传后在 home 下解压（ExtendUploadFile 不能直接传目录）
        if not any(os.path.isdir(src) for src, _ in aux_dirs):
            self.logger.warning(f"linux aux dirs not found locally, skip: {[s for s, _ in aux_dirs]}")
            return
        tar_name = "hive_aux_dirs.tar"
        tar_local = _build_windows_aux_tar(aux_dirs)
        try:
            await self._upload_file("linux aux dirs", tar_local, f"{home}/{tar_name}")
            result = await self.execution_client.extend(args=ExtendExecCommand(
                command=["/bin/bash", "-c", f"cd {home} && tar -xf {tar_name} && rm -f {tar_name}"],
                timeout=self.config.simple_bash_timeout,
            ).to_dict())
            if result.code != ErrorCode.SUCCESS[0] or result.data["exit_code"] != 0:
                _log_sandbox_detail(self.logger, "extract linux aux dirs failed", result, level=logging.ERROR)
                raise HiveError("C001", detail="extract linux aux dirs", sandbox_result=result)
            self.logger.info(
                f"uploaded linux aux dirs -> {home}: {', '.join(arc for _, arc in aux_dirs)}"
            )
        finally:
            os.unlink(tar_local)

    async def _upload_and_extract_code(
        self, sandbox_type, tar_path: Optional[str] = None, dest_dir: Optional[str] = None,
    ) -> None:
        """Upload and extract a code tarball in sandbox (default: main_code_tar → workspace).

        流水线后续步骤自带代码仓时传 tar_path + dest_dir（仅 Linux）：平台打出的包都叫
        openclaw-task.tar，放到 workspace 会覆盖第一步的代码目录，所以单独解压到 dest_dir。
        """
        tar_path = tar_path or self.config.main_code_tar
        tar_basename = os.path.basename(tar_path)
        workspace = dest_dir or self.config.sandbox_config.workspace
        if dest_dir:
            rc, _ = await self._sandbox_bash(
                f"mkdir -p {shlex.quote(dest_dir)}", self.config.simple_bash_timeout, "mkdir code dir")
            if rc != 0:
                raise HiveError("C001", detail=f"mkdir {dest_dir}")
        if sandbox_type == "windows":
            remote_path = str(PureWindowsPath(workspace, tar_basename))
        else:
            remote_path = os.path.join(workspace, tar_basename)
        await self._upload_file("code tarball", tar_path, remote_path)

        # Extract code in sandbox
        command = f"cd {self.config.sandbox_config.workspace} && tar -xf {tar_basename}"
        if sandbox_type == "windows":
            command = ["cmd.exe", "/c", f"cd /d {workspace} && tar -xf {tar_basename}"]
        else:
            command = ["/bin/bash", "-c", f"cd {workspace} && tar -xf {tar_basename}"]
        exec_request = ExtendExecCommand(
            command=command,
            timeout=self.config.simple_bash_timeout,
        )
        result = await self.execution_client.extend(args=exec_request.to_dict())
        if result.code != ErrorCode.SUCCESS[0] or result.data["exit_code"] != 0:
            self.logger.error("[C001] extract code failed")
            _log_sandbox_detail(self.logger, "extract code failed",
                                result, level=logging.ERROR)
            raise HiveError("C001", detail=os.path.basename(tar_basename),
                            sandbox_result=result)
        self.logger.info("Code extracted successfully")

    async def _start_llm_proxy(self, sandbox_type: str) -> None:
        """Start openclaw-task's bundled llm_proxy_lite module in the sandbox."""
        if not self._proxy_active():
            return
        if not self.proxy_ports:
            raise HiveError("C005", detail="llm proxy config has no listener ports")

        workspace = self.config.sandbox_config.workspace
        PathCls = PureWindowsPath if sandbox_type == "windows" else PurePosixPath
        code_stem = Path(self.config.main_code_tar).stem
        project_dir = str(PathCls(workspace, code_stem))

        if sandbox_type == "windows":
            await self._start_llm_proxy_windows(project_dir)
            self.logger.info(f"llm proxy ready: ports={self.proxy_ports}")
            return

        # proxy.log 与 gateway.log 同一待遇: 写到 result_workdir, 供日志导出。
        workdir = self.config.sandbox_config.result_workdir
        proxy_log_path = os.path.join(workdir, self.config.sandbox_config.proxy_log)
        launch_command = [
            "/bin/bash", "-c",
            f"cd '{project_dir}' || exit 1; "
            f"mkdir -p '{workdir}'; "
            f"nohup python {PROXY_DIR_NAME}/app.py --sandbox-id {self.sandbox_suffix} "
            f"--config '{PROXY_DIR_NAME}/{PROXY_CONFIG_NAME}' "
            f"> '{proxy_log_path}' 2>&1 &",
        ]

        launch_result = await self._exec_sandbox(
            launch_command, self.config.simple_bash_timeout,
        )
        launch_data = launch_result.data or {}
        if (launch_result.code != ErrorCode.SUCCESS[0] or launch_data.get("exit_code") != 0):
            _log_sandbox_detail(self.logger, "start llm proxy failed", launch_result, level=logging.ERROR)
            raise HiveError("C005", detail="start llm_proxy_lite", sandbox_result=launch_result)
        self.logger.info(f"llm proxy ready: ports={self.proxy_ports}")

    async def _gen_proxy_summary(self, sandbox_type: str, project_dir: str) -> None:
        """主脚本结束后、上传 OBS 前生成 llm_proxy_lite 用量统计。

        这是全链路唯一正确时机: harness 已结束(proxy 停止写入)、沙箱还活着;
        harness 崩溃/超时时 openclaw-task 侧收尾不会执行, 由这里的兜底覆盖。
        统计脚本读 cwd 相对路径 logs_proxy/traj, 必须 cd 到项目目录跑;
        输出写 logs_proxy/proxy_summary.txt, 随该目录整传进 OBS。
        尽力而为: 失败只告警, 不抛错, 不影响轨迹上传。
        """
        try:
            if sandbox_type == "windows":
                await self._gen_proxy_summary_windows(project_dir)
                return
            stats_cmd = [
                "/bin/bash", "-c",
                f"cd '{project_dir}' && "
                f"mkdir -p logs_proxy && "
                f"python llm_proxy_lite/print_stats_summary.py "
                f"> logs_proxy/proxy_summary.txt 2>&1",
            ]
            stats_result = await self._exec_sandbox(
                stats_cmd, max(self.config.simple_bash_timeout, 120)
            )
            stats_data = stats_result.data or {}
            if stats_result.code != ErrorCode.SUCCESS[0] or stats_data.get("exit_code") != 0:
                self.logger.warning(
                    "[proxy_summary] 统计脚本执行失败(不影响上传): "
                    f"code={stats_result.code} exit={stats_data.get('exit_code')}"
                )
            else:
                self.logger.info("[proxy_summary] 用量统计已写入 logs_proxy/proxy_summary.txt")
        except Exception as e:
            self.logger.warning(f"[proxy_summary] 执行异常(不影响上传): {e}")

    async def _upload_data_config(self, config_file: str, port: Optional[str] = None) -> None:
        """集中改写 task config，保存独立副本后上传沙箱。

        所有运行时字段都在这里注入：
        - system: platform 按 sandbox_type 取 windows/linux，python 缺省
          3.12、tools 缺省空列表（存在则复用）；
        - harness_type: 当前 run_config.harness_type；
        - agents[].config: 仅给 queries[].agent_name 对应的 agent 插入
          harness_md 的 __default__ 路径；
        - gateway_ws_url: port 不为空时写入本次 OpenClaw gateway 端口，
          否则存在则复用、缺失补默认 ws://127.0.0.1:18789/gateway；
        - gateway_timeout: 存在则复用、缺失补默认 7200。

        改写后的文件保存在 task_output_path/sandbox_task_configs/，
        不修改原始 task config。
        """
        sandbox_type = self.config.sandbox_config.sandbox_type
        if sandbox_type == "windows":
            remote_path = str(PureWindowsPath(
                self.config.sandbox_config.data_config_path, os.path.basename(config_file)
            ))
        else:
            remote_path = os.path.join(
                self.config.sandbox_config.data_config_path, os.path.basename(config_file)
            )

        data = json.loads(Path(config_file).read_text(encoding="utf-8"))
        # system 块：platform 总是按沙箱类型写（windows/linux）；
        # python / tools 存在则复用、缺失补默认（3.12 / 空列表）。
        system_conf = data.setdefault("system", {})
        _PLATFORM_MAP = {
            "windows": "windows",
            "x86_cpu": "linux",
            "harmony_pc_x86": "harmony_pc_x86",
        }
        system_conf["platform"] = [_PLATFORM_MAP.get(sandbox_type, "linux")]
        system_conf.setdefault("python", "3.12")
        system_conf.setdefault("tools", [])
        # harness_type 按平台选择注入（总是写平台值）。
        data["harness_type"] = self.config.sandbox_config.harness_type
        # 顶层通信字段「存在则复用、缺失则补默认」：
        #   gateway_ws_url：port 注入优先（本次 gateway 端口），否则默认 18789；
        #   gateway_timeout：缺省 7200。
        if port is not None:
            data["gateway_ws_url"] = f"ws://127.0.0.1:{port}/gateway"
        data.setdefault("gateway_ws_url", "ws://127.0.0.1:18789/gateway")
        data.setdefault("gateway_timeout", 7200)

        harness_configs = [
            f"__default__/{os.path.basename(md_path)}"
            for md_path in (self.config.harness_md or [])
            if md_path and os.path.isfile(md_path)
        ]
        # 去重并保持 harness_md 的配置顺序。
        harness_configs = list(dict.fromkeys(harness_configs))
        query_agent_names = list(dict.fromkeys(
            str(query.get("agent_name") or "").strip()
            for query in (data.get("queries") or [])
            if isinstance(query, dict) and str(query.get("agent_name") or "").strip()
        ))
        if harness_configs:
            for agent in data.get("agents") or []:
                if not isinstance(agent, dict):
                    continue
                agent_name = str(agent.get("name") or "").strip()
                if agent_name not in query_agent_names:
                    continue
                agent_configs = agent.get("config") or []
                if not isinstance(agent_configs, list):
                    self.logger.warning(
                        f"agent config is not a list, replace it: {agent_name}"
                    )
                    agent_configs = []
                # 重试上传时也保证幂等：先移除旧的同路径项，再统一放到首部。
                agent["config"] = harness_configs + [
                    item for item in agent_configs if item not in harness_configs
                ]

        # 单 query 超时: 只改上传副本, 原始任务配置保持原样。
        # 放在这里而不是平台侧的配置准备流程, 是因为这是所有运行时
        # 字段(platform/harness_type/port/...)的统一注入点 —— 改完即上传, 沙箱拿到的
        # 就是最终值, 不必依赖平台先物化一份私有目录再原地重写。
        query_timeout = int(getattr(self.config, "query_timeout", 0) or 0)
        if query_timeout > 0:
            queries = data.get("queries")
            if isinstance(queries, list):
                applied = 0
                for query in queries:
                    if isinstance(query, dict):
                        query["timeout"] = query_timeout
                        applied += 1
                self.logger.info(
                    f"Applied query_timeout={query_timeout}s to {applied} queries"
                )

        local_dir = Path(self.config.task_output_path) / "sandbox_task_configs"
        local_dir.mkdir(parents=True, exist_ok=True)
        local_path = local_dir / Path(config_file).name
        local_path.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        self.logger.info(
            f"Patched data config: platform={data['system']['platform']}, "
            f"harness_type={data['harness_type']}, "
            f"harness_md={len(harness_configs)}, "
            f"query_agents={query_agent_names}, port={port or '-'}"
        )
        self.logger.info(
            f"Data config paths: source={Path(config_file).resolve()}, "
            f"copy={local_path.resolve()}, remote={remote_path}"
        )
        await self._upload_file("data config", str(local_path), remote_path)
        self.logger.info(f"Uploaded data config: {local_path} -> {remote_path}")


    async def _upload_user_proxy_model_config(self) -> None:
        # 本地文件此时已被 _copy_agent_config 还原, 这里只负责上传(顺序上跟在它后面)
        local_path = self.local_model_config_file
        code_stem = Path(self.config.main_code_tar).stem
        sandbox_type = self.config.sandbox_config.sandbox_type
        if sandbox_type == "windows":
            remote_path = str(PureWindowsPath(
                self.config.sandbox_config.workspace,
                code_stem,
                self.config.sandbox_config.user_proxy_model_remote_file
            ))
        else:
            remote_path = os.path.join(
                self.config.sandbox_config.workspace,
                code_stem,
                self.config.sandbox_config.user_proxy_model_remote_file
            )
        await self._upload_file("user_proxy_model config", local_path, remote_path)
        self.logger.info(f"Copied user_proxy_model config: {local_path} -> {remote_path}")


    async def _start_openclaw_gateway(self, config_file: str) -> None:
        """Start the OpenClaw gateway in the sandbox.

        固定端口 + 就绪轮询(与 jiuwenswarm 同一思路): 沙箱网络命名空间隔离,
        固定端口不会跨沙箱冲突, 也不再撞内核临时端口段。改为启动后台进程后循环
        读日志, 直到 listening 标记或 S002 超时, 慢启动只是多等几轮。
        端口占用(残留进程)→ kill 后重启, 受 max_wait 约束。
        """
        port = str(self.config.sandbox_config.openclaw_gateway_port)
        start_time = asyncio.get_running_loop().time()
        max_wait = self.config.openclaw_gateway_timeout
        gateway_log_path = os.path.join(
            self.config.sandbox_config.result_workdir, self.config.sandbox_config.gateway_log
        )

        # 固定端口: 配置只写一次, 重试不必重传
        await self._copy_agent_config(config_file, port=port)
        await self._upload_data_config(config_file, port=port)

        def _cleanup_cmd() -> list:
            # 残留清理必须单独立一次 exec
            return [
                "/bin/bash", "-c",
                "pkill -f '[o]penclaw gateway' 2>/dev/null; sleep 1; echo CLEANED"
            ]

        def _launch_cmd() -> list:
            # 启动命令本身不含 pkill, 无自杀风险
            return [
                "/bin/bash", "-c",
                f"mkdir -p {self.config.sandbox_config.result_workdir} && "
                f"nohup {self.config.sandbox_config.openclaw_bash} gateway --port {port} "
                f"> {gateway_log_path} 2>&1 & echo LAUNCHED"
            ]

        def _check_cmd() -> list:
            return [
                "/bin/bash", "-c",
                f"cat {gateway_log_path} 2>/dev/null | tail -n 50"
            ]

        launched = False
        while True:
            elapsed = asyncio.get_running_loop().time() - start_time
            if elapsed > max_wait:
                self.logger.error(f"[S002] gateway startup timeout ({max_wait}s)")
                tail_result = await self._exec_sandbox(_check_cmd(), 30)
                _log_sandbox_detail(
                    self.logger, f"gateway startup timeout — port {port}",
                    tail_result, level=logging.ERROR,
                )
                raise HiveError("S002", detail=f"{max_wait}s port={port}")

            if not launched:
                # 先清残留(独立 exec, 防自杀), 再启动
                cleanup_result = await self._exec_sandbox(
                    _cleanup_cmd(), self.config.simple_bash_timeout
                )
                cleanup_data = cleanup_result.data or {}
                if cleanup_result.code != ErrorCode.SUCCESS[0] or cleanup_data.get("exit_code") != 0:
                    self.logger.warning(
                        f"[S001] gateway 残留清理异常(忽略, 继续启动): "
                        f"code={cleanup_result.code} exit={cleanup_data.get('exit_code')}"
                    )
                result = await self._exec_sandbox(
                    _launch_cmd(), self.config.simple_bash_timeout
                )
                launch_data = result.data or {}
                if result.code != ErrorCode.SUCCESS[0] or launch_data.get("exit_code") != 0:
                    self.logger.error(f"[S001] gateway start failed on port {port}")
                    _log_sandbox_detail(self.logger, f"gateway start failed — port {port}",
                                        result, level=logging.ERROR)
                    raise HiveError("S001", detail=f"port={port}", sandbox_result=result)
                launched = True
                await asyncio.sleep(self.config.sandbox_config.openclaw_start_timeout)
                continue

            result = await self._exec_sandbox(_check_cmd(), 30)
            stdout = (result.data or {}).get("stdout", "") or ""
            if "http server listening" in stdout:
                _log_sandbox_detail(self.logger, f"gateway startup OK — port {port}", result)
                break
            if f"Port {port} is already in use" in stdout:
                self.logger.warning(f"[S003] port {port} occupied (stale gateway?), kill & relaunch")
                launched = False  # 下一轮走 _launch_cmd 的 pkill 分支
                await asyncio.sleep(2)
                continue
            await asyncio.sleep(5)

        self.logger.info(f"Gateway started on port {port}")


    async def _start_jiuwenswarm_gateway(self, config_file: str) -> None:
        """在沙箱中启动 JiuwenSwarm 网关 (gateway + agent server)。

        TUI 网关固定监听 19001 (客户端默认 JIUWENSWARM_GATEWAY_URL), 端口不随机。
        先上传 jw_config.yaml (含注入的模型) 到 ~/.jiuwenswarm/config/config.yaml,
        再 nohup 启动 jiuwenswarm-start app, 等其输出「服务已启动」或
        「Gateway server started」后返回。
        """
        # 上传 jw_config.yaml → ~/.jiuwenswarm/config/config.yaml (含注入的模型配置)
        await self._copy_agent_config(config_file)

        # jiuwenswarm 是 pip install --user 装的, console script 在 ~/.local/bin/,
        # 不在非交互 shell 的 PATH 里, 所以必须用全路径调用。
        jiuwenswarm_bin = os.path.join(
            self.config.sandbox_config.home, ".local", "bin", "jiuwenswarm-start"
        )
        poll_interval = 5
        max_polls = max(1, self.config.sandbox_config.openclaw_start_timeout // poll_interval)
        ready_marker = "__HIVE_JIUWENSWARM_READY__"

        start_time = asyncio.get_running_loop().time()
        max_wait = self.config.openclaw_gateway_timeout

        while True:
            elapsed = asyncio.get_running_loop().time() - start_time
            if elapsed > max_wait:
                self.logger.error(f"[S002] jiuwenswarm gateway startup timeout ({max_wait}s)")
                raise HiveError("S002", detail=f"{max_wait}s / config={os.path.basename(config_file)}")

            gateway_log_path = os.path.join(
                self.config.sandbox_config.result_workdir, self.config.sandbox_config.gateway_log
            )
            gateway_pid_path = os.path.join(
                self.config.sandbox_config.result_workdir, "jiuwenswarm-gateway.pid"
            )
            gateway_cmd = [
                "/bin/bash", "-c",
                # mkdir 必须独占一条语句、以 ';' 收尾。原写法 `mkdir -p X && nohup ... &`
                # 中 '&' 的优先级低于 '&&'，整个 `mkdir && nohup` 被丢到后台，紧接着的
                # 前台 `echo $! > X/pid` 在目录尚未创建时执行，报
                # "cannot create .../jiuwenswarm-gateway.pid: Directory nonexistent"。
                f"mkdir -p {self.config.sandbox_config.result_workdir}; "
                # 独立进程组 + PID 文件，任务结束后可先停止整个 JiuwenSwarm 服务树。
                f"nohup setsid {jiuwenswarm_bin} > {gateway_log_path} 2>&1 & "
                f"echo $! > {gateway_pid_path}; "
                # 轮询就绪(每 5s grep 一次), 就绪即退出, 而非固定 sleep 180s
                f"ready=0; "
                f"for i in $(seq 1 {max_polls}); do sleep {poll_interval}; "
                f"if grep -qE 'Gateway server started|服务已启动' {gateway_log_path}; "
                f"then ready=1; break; fi; done; "
                # 哨兵必须先于日志输出, 就绪后只打印到标识行为止(不 tail 全量)。
                f"if [ \"$ready\" -eq 1 ]; then echo {ready_marker}; "
                f"awk '/Gateway server started|服务已启动/ {{print; exit}} {{print}}' {gateway_log_path}; "
                f"else echo __HIVE_JIUWENSWARM_NOT_READY__; "
                f"tail -n 200 {gateway_log_path}; exit 124; fi"
            ]
            exec_request = ExtendExecCommand(
                command=gateway_cmd,
                timeout=self.config.sandbox_config.openclaw_start_timeout + 5
            )
            result = await self.execution_client.extend(args=exec_request.to_dict())

            result_data = result.data or {}
            stdout = result_data.get("stdout", "") or ""
            exit_code = result_data.get("exit_code")

            if result.code == ErrorCode.SUCCESS[0] and exit_code == 124:
                self.logger.error(
                    f"[S002] jiuwenswarm gateway startup timeout "
                    f"({self.config.sandbox_config.openclaw_start_timeout}s)"
                )
                _log_sandbox_detail(self.logger, "jiuwenswarm gateway startup timeout",
                                    result, level=logging.ERROR)
                raise HiveError(
                    "S002",
                    detail=(f"{self.config.sandbox_config.openclaw_start_timeout}s / "
                            f"config={os.path.basename(config_file)}"),
                    sandbox_result=result,
                )

            if result.code != ErrorCode.SUCCESS[0] or exit_code != 0:
                self.logger.error("[S001] jiuwenswarm gateway start failed")
                _log_sandbox_detail(self.logger, "jiuwenswarm gateway start failed",
                                    result, level=logging.ERROR)
                raise HiveError("S001", detail=os.path.basename(config_file), sandbox_result=result)

            if ready_marker in stdout:
                _log_sandbox_detail(self.logger, "jiuwenswarm gateway startup OK", result)
                break

            self.logger.error("[S003] jiuwenswarm gateway unexpected output")
            _log_sandbox_detail(self.logger, "jiuwenswarm gateway unexpected output",
                                result, level=logging.ERROR)
            raise HiveError("S003", detail=os.path.basename(config_file), sandbox_result=result)

        self.logger.info("JiuwenSwarm gateway started (TUI on 19001)")


    async def _stop_jiuwenswarm_gateway(self) -> None:
        """停止本任务启动的 JiuwenSwarm 进程组，使会话文件稳定后再上传。"""
        result_workdir = self.config.sandbox_config.result_workdir
        pid_path = os.path.join(result_workdir, "jiuwenswarm-gateway.pid")

        # 第一阶段只发 TERM；等待放在 SDK 命令外，避免长时间占用一次 extend 调用。
        term_script = (
            f"pid_file='{pid_path}'; "
            "if [ -s \"$pid_file\" ]; then "
            "pid=$(cat \"$pid_file\"); "
            "if kill -0 -- \"-$pid\" 2>/dev/null; then "
            "kill -TERM -- \"-$pid\" 2>/dev/null || true; "
            "elif kill -0 \"$pid\" 2>/dev/null; then "
            "kill -TERM \"$pid\" 2>/dev/null || true; fi; "
            "echo HIVE_JIUWENSWARM_TERM_PID=$pid; "
            "else "
            # 兼容旧启动方式或 PID 文件意外丢失；沙箱内仅运行当前任务。
            "pkill -TERM -f '[j]iuwenswarm-start|[j]iuwenswarm.start_services' 2>/dev/null || true; "
            "echo HIVE_JIUWENSWARM_TERM_FALLBACK; fi"
        )
        term_result = await self._exec_sandbox(
            ["/bin/bash", "-c", term_script], self.config.simple_bash_timeout
        )
        _log_sandbox_detail(self.logger, "jiuwenswarm gateway stop TERM", term_result)

        await asyncio.sleep(5)

        # 第二阶段清理仍存活的进程组；正常退出时这里只删除 PID 文件。
        kill_script = (
            f"pid_file='{pid_path}'; forced=0; "
            "if [ -s \"$pid_file\" ]; then "
            "pid=$(cat \"$pid_file\"); "
            "if kill -0 -- \"-$pid\" 2>/dev/null; then "
            "kill -KILL -- \"-$pid\" 2>/dev/null || true; forced=1; "
            "elif kill -0 \"$pid\" 2>/dev/null; then "
            "kill -KILL \"$pid\" 2>/dev/null || true; forced=1; fi; fi; "
            "rm -f \"$pid_file\"; echo HIVE_JIUWENSWARM_STOPPED forced=$forced"
        )
        kill_result = await self._exec_sandbox(
            ["/bin/bash", "-c", kill_script], self.config.simple_bash_timeout
        )
        _log_sandbox_detail(self.logger, "jiuwenswarm gateway stopped", kill_result)
        kill_data = kill_result.data or {}
        if (kill_result.code != ErrorCode.SUCCESS[0]
                or kill_data.get("exit_code") not in (None, 0)):
            raise RuntimeError(
                f"stop jiuwenswarm gateway failed: "
                f"exit_code={kill_data.get('exit_code')} stderr={kill_data.get('stderr', '')}"
            )
        self.logger.info("JiuwenSwarm gateway stopped before OBS upload")


    async def _run_main_script(self, config_file: str, task_idx: int) -> None:
        """Execute the main Python script in the sandbox."""
        python_file = os.path.basename(self.config.main_python_file)
        config_path = os.path.join(
            self.config.sandbox_config.data_config_path, os.path.basename(config_file)
        )
        code_stem = Path(self.config.main_code_tar).stem
        log_path = self.config.sandbox_config.result_workdir

        # enable_pip_install=false 时跳过依赖安装(镜像里已预装, 可省 ~几十秒/任务)。
        pip_step = "pip install -r requirements.txt && " if self.config.enable_pip_install else ""
        command = (
            # 流水线第一步的进程级环境变量(HIVE_STEP_INPUT 等)；未启用流水线时为空串。
            f"{self._step_env_prefix}"
            f"cd {self.config.sandbox_config.workspace} && "
            f"mkdir -p {log_path} && cd {code_stem} && "
            f"{pip_step}"
            f"python {python_file} --config {config_path} --harness {self.config.sandbox_config.harness_type}"
            f" 2>&1 | "
            f"tee {log_path}/{self.config.sandbox_config.result_log}"
        )

        exec_request = ExtendExecCommand(
            command=["/bin/bash", "-c", command],
            timeout=self._main_script_timeout or self.config.main_python_timeout,
            # mode="stream",
        )
        result = await self.execution_client.extend(args=exec_request.to_dict())
        stdout = ((result.data or {}).get("stdout") or "") if (result and result.data) else ""
        sandbox_failed = (result.code != ErrorCode.SUCCESS[0]
                         or result.data["exit_code"] != 0)

        # 无论成功/失败, 沙箱执行详情都进 task-<idx>.log (控制台/其余 handler 已过滤掉)
        title = ("script execution failed" if sandbox_failed else "script execution OK")
        _log_sandbox_detail(self.logger, f"{title} — {python_file}", result,
                            level=(logging.ERROR if sandbox_failed else logging.INFO))

        # ---- 分类优先级: 具体 T-code > T010 (Traceback 兜底) > S008 (沙箱兜底) ----
        t_code, phrase = _classify_task_stdout(stdout)

        if t_code:
            self.logger.error(
                f"[{t_code}] task failure — {ERROR_CATALOG[t_code]}"
                + (f" — matched: {phrase!r}" if phrase else "")
            )
            raise HiveError(t_code, detail=phrase or python_file,
                            sandbox_result=result)

        if sandbox_failed:
            # 非零退出但 stdout 里没有可识别的业务失败线索 → 真·沙箱层故障
            self.logger.error(f"[S008] script execution failed: {python_file}")
            raise HiveError("S008", detail=python_file, sandbox_result=result)
        self.logger.info(f"Script completed: {python_file}")

    async def _download_s3_skills(self, data_config_file: str, sandbox_type: str) -> None:
        """Fetch task/default skills into the sandbox.

        skill_download_path 以 "/" 开头或为 Windows 绝对路径 → 沙箱本地路径,
        否则视为 OBS bucket 前缀。
        """
        data_cfg = parse_data_config(data_config_file)

        code_stem = Path(self.config.main_code_tar).stem
        if sandbox_type == "windows":
            project_dir = str(PureWindowsPath(self.config.sandbox_config.workspace, code_stem))
        else:
            project_dir = os.path.join(self.config.sandbox_config.workspace, code_stem)
        skill_src = self.config.obs_config.skill_download_path
        skill_dir = (data_cfg.input_dir or {}).get("skill_dir", "skills")
        if not isinstance(skill_dir, str):
            skill_dir = "skills"
        # task_skills → workspace/<project>/<skill_dir>; default_skills → default_skill_path
        if sandbox_type == "windows":
            task_target_path = str(PureWindowsPath(project_dir, skill_dir))
        else:
            task_target_path = os.path.join(project_dir, skill_dir)
        default_target_path = self.config.sandbox_config.default_skill_path

        # 按需选取: task config 指定的 task_skills + 配置的 default_skills
        task_skills = [skill for agent in data_cfg.agents if agent.get("skills") for skill in agent["skills"]]
        default_skills = self.config.obs_config.default_skills or []
        if not task_skills and not default_skills:
            self.logger.warning("No skills found, skipping download")
            return

        # skill_src 以 "/" 开头 → 沙箱本地路径, 逐个 cp; 否则 → OBS 前缀, 逐个 obsutil
        if not skill_src:
            self.logger.warning("skill_download_path is empty, skipping skill download")
            return
        is_local = skill_src.startswith("/") or (
            sandbox_type == "windows" and PureWindowsPath(skill_src).is_absolute()
        )

        async def download_skill(skill_path: str, target_path: str) -> None:
            if is_local:
                # 只 cp 需要的单个 skill。目标目录本身已是新沙箱, 且 openclaw-task
                # 里一般没有 skills 目录, 不需要先删 —— 两个 workspace 并发复制同一个
                # skill 时, 多余的 rm -rf 会让另一条链撞上 "Directory not empty" 而失败。
                if sandbox_type == "windows":
                    src = str(PureWindowsPath(skill_src, skill_path))
                    inner = ps_copy_skill_command(src, target_path)
                else:
                    src = os.path.join(skill_src.rstrip("/"), skill_path)
                    inner = (f"mkdir -p {target_path} && cp -r {src} {target_path}/")
            else:
                bucket_path = os.path.join(skill_src, skill_path) + "/"
                obs_cmd = get_obsutil_downloader_command(
                    self.client_config.s3,
                    objects_storage_path=target_path,
                    bucket_path=bucket_path,
                    incremental=True,
                    jobs=2,
                )
                if sandbox_type == "windows":
                    inner = ["cmd.exe", "/c", f'mkdir "{target_path}" & {obs_cmd}']
                else:
                    inner = f"mkdir -p {target_path} && {obs_cmd}"
            await self._run_skill_cmd(inner, detail=skill_path)

        start_time = time.time()
        unique_task_skills = list(dict.fromkeys(task_skills))
        unique_default_skills = list(dict.fromkeys(default_skills))
        downloads = [
            ("task", skill, task_target_path) for skill in unique_task_skills
        ] + [
            ("default", skill, default_target_path) for skill in unique_default_skills
        ]
        for index, (kind, skill, target_path) in enumerate(downloads, 1):
            self.logger.info(
                f"Downloading skill sequentially ({index}/{len(downloads)}): "
                f"kind={kind} skill={skill}"
            )
            await download_skill(skill, target_path)
        mode = "local-cp" if is_local else "obsutil"
        self.logger.info(
            f"Downloaded skills ({mode}: task={len(unique_task_skills)}, "
            f"default={len(unique_default_skills)}) in {time.time() - start_time:.1f}s"
        )

    async def _run_skill_cmd(self, command: str | list[str], *, detail: str) -> None:
        """在沙箱里执行 skill 命令；瞬时失败重试，耗尽后抛出 S005。"""
        skill_download_retries = 3
        attempts = skill_download_retries + 1

        for attempt in range(1, attempts + 1):
            exec_request = ExtendExecCommand(
                command=["/bin/bash", "-c", command]
                if isinstance(command, str) else command,
                timeout=self.config.obs_config.download_timeout,
                mode="stream",
            )
            try:
                result = await self.execution_client.extend(args=exec_request.to_dict())
                data = (result.data or {}) if result else {}
                exit_code = data.get("exit_code")
                if result and result.code == ErrorCode.SUCCESS[0] and exit_code == 0:
                    if attempt > 1:
                        self.logger.info(
                            f"Skill fetch recovered: {detail}, attempt={attempt}/{attempts}"
                        )
                    return
                if attempt == attempts:
                    _log_sandbox_detail(
                        self.logger,
                        f"skill fetch failed after {attempts} attempts — {detail}",
                        result,
                        level=logging.ERROR,
                    )
            except Exception as exc:
                if attempt == attempts:
                    self.logger.error(
                        f"Skill fetch failed after {attempts} attempts: "
                        f"{detail}: {type(exc).__name__}: {exc}"
                    )

            if attempt < attempts:
                # 与上传重试保持一致：随机错开并发任务，削弱 OBS 流量高峰。
                delay = random.uniform(0, 60)
                await asyncio.sleep(delay)

        failure_detail = f"{detail}; attempts={attempts}"
        self.logger.error(f"[S005] skill fetch failed: {failure_detail}")
        raise HiveError("S005", detail=failure_detail)

    async def _download_s3_user_profile(self, data_config_file: str, sandbox_type: str) -> None:
        """Download user profile from S3 to sandbox."""
        if not self.config.obs_config.user_profile_download_path:
            logger.warning("no user profile path found")
            return

        data_cfg = parse_data_config(data_config_file)
        user_profile_path = (data_cfg.input_dir or {}).get("user_dir", {})
        if isinstance(user_profile_path, dict):
            user_profile_path = user_profile_path.get("path", "")
        if not user_profile_path:
            user_profile_path = ""

        if not user_profile_path:
            self.logger.warning("No user profile path found in task config, skipping")
            return

        code_stem = Path(self.config.main_code_tar).stem
        if sandbox_type == "windows":
            objects_storage_path = str(PureWindowsPath(self.config.sandbox_config.workspace, code_stem))
        else:
            objects_storage_path = os.path.join(
                self.config.sandbox_config.workspace,
                code_stem
            )
        user_dir = os.path.dirname(user_profile_path)
        if user_dir:
            if sandbox_type == "windows":
                objects_storage_path = str(PureWindowsPath(objects_storage_path, user_dir))
            else:
                objects_storage_path = os.path.join(
                    objects_storage_path,
                    user_dir
                )

        bucket_path = check_bucket_path(os.path.join(
            self.config.obs_config.user_profile_download_path,
            user_profile_path
        ))

        command = get_obsutil_downloader_command(
            self.client_config.s3,
            objects_storage_path=objects_storage_path,
            bucket_path=bucket_path
        )
        if sandbox_type == "windows":
            exec_command = ["cmd.exe", "/c", f"mkdir {objects_storage_path} & {command}"]
        else:
            exec_command = ["/bin/bash", "-c", f"mkdir -p {objects_storage_path} && {command}"]
        exec_request = ExtendExecCommand(
            command=exec_command,
            timeout=self.config.obs_config.download_timeout,
            mode="stream",
        )
        start_time = time.time()
        result = await self.execution_client.extend(args=exec_request.to_dict())
        if result.code != ErrorCode.SUCCESS[0] or result.data["exit_code"] != 0:
            self.logger.error(f"[S006] user profile download failed: {user_profile_path}")
            _log_sandbox_detail(self.logger, "user profile download failed",
                                result, level=logging.ERROR)
            raise HiveError("S006", detail=user_profile_path, sandbox_result=result)
        self.logger.info(f"Downloaded user profile in {time.time() - start_time:.1f}s")

    async def _download_s3_agents(self, sandbox_type) -> None:
        """Download agent configs from S3 to sandbox."""
        bucket_path = self.config.obs_config.agents_download_path
        if not bucket_path:
            logger.warning("No agent bucket path found")
            return

        bucket_path = check_bucket_path(bucket_path)

        code_stem = Path(self.config.main_code_tar).stem
        if sandbox_type == "windows":
            objects_storage_path = str(PureWindowsPath(self.config.sandbox_config.workspace, code_stem))
        else:
            objects_storage_path = os.path.join(self.config.sandbox_config.workspace, code_stem)

        command = get_obsutil_downloader_command(
            self.client_config.s3,
            objects_storage_path=objects_storage_path,
            bucket_path=bucket_path,
        )
        if sandbox_type == "windows":
            exec_command = ["cmd.exe", "/c", f"mkdir {objects_storage_path} & {command}"]
        else:
            exec_command = ["/bin/bash", "-c", f"mkdir -p {objects_storage_path} && {command}"]
        exec_request = ExtendExecCommand(
            command=exec_command,
            timeout=self.config.obs_config.download_timeout,
            mode="stream",
        )
        start_time = time.time()
        result = await self.execution_client.extend(args=exec_request.to_dict())
        if result.code != ErrorCode.SUCCESS[0] or result.data["exit_code"] != 0:
            self.logger.error(f"[S007] agents download failed: {bucket_path}")
            _log_sandbox_detail(self.logger, "agents download failed",
                                result, level=logging.ERROR)
            raise HiveError("S007", detail=bucket_path, sandbox_result=result)
        self.logger.info(f"Downloaded agents in {time.time() - start_time:.1f}s")

    async def _upload_harness_md(self, config_file: str, sandbox_type: str) -> None:
        """harness_md 非空时, 先把其 md 上传到沙箱 agent 源目录作兜底。

        run_config.harness_md 是平台选定的 harness 配置 md(AGENTS.md/SOUL.md/USER.md...)
        的本地绝对路径。逐个上传到
        workspace/<code_stem>/<agent_dir>/__default__/<basename>;
        在 _download_s3_agents 之前执行, OBS agents 下载若有同名文件则覆盖之,
        之后各 harness 的 _copy_agent_configs 再把它拷进 agent workspace。空则完全跳过。
        """
        harness_md = self.config.harness_md or []
        if not harness_md:
            return

        data_cfg = parse_data_config(config_file)
        agent_dir = (data_cfg.input_dir or {}).get("agent_dir") or ""
        if not agent_dir:
            self.logger.warning(
                "harness_md set but task config has no input_dir.agent_dir, skip"
            )
            return

        code_stem = Path(self.config.main_code_tar).stem
        if sandbox_type == "windows":
            target_dir = str(PureWindowsPath(
                self.config.sandbox_config.workspace, code_stem, agent_dir, "__default__"
            ))
        else:
            target_dir = os.path.join(
                self.config.sandbox_config.workspace, code_stem, agent_dir, "__default__"
            )

        uploaded = 0
        for md_path in harness_md:
            if not md_path or not os.path.isfile(md_path):
                self.logger.warning(f"harness_md file missing, skip: {md_path}")
                continue
            name = os.path.basename(md_path)
            if sandbox_type == "windows":
                remote_path = str(PureWindowsPath(target_dir, name))
            else:
                remote_path = os.path.join(target_dir, name)
            await self._upload_file("harness md", md_path, remote_path)
            uploaded += 1
        self.logger.info(
            f"Uploaded harness md ({uploaded}/{len(harness_md)}) -> {target_dir}"
        )

    def _derive_agent_names(self, config_file: str) -> list[str]:
        """从 task config 的 agents[].name 提取去重后的 agent 名列表。"""
        data_cfg = parse_data_config(config_file)
        return list({
            agent.get("name", "").strip()
            for agent in data_cfg.agents
            if isinstance(agent, dict) and agent.get("name")
        })

    def _derive_per_agent_workspaces(self, config_file: str) -> list[str]:
        """按 task config 的 agents[].name 派生 per-agent workspace 绝对路径。

        按 sandbox_type 选 Pure*Path: hive 跑在 Linux 主机上, 用 Path("C:\\...")
        会把整串当成一个相对文件名, 结果既不能拼出沙箱路径, 也会与
        prepare_config.agent_workspace() 的派生不一致。
        """
        ws_base = _FW.get("workspace_base")
        if not ws_base:
            return []
        cls = PureWindowsPath if self.config.sandbox_config.sandbox_type == "windows" else PurePosixPath
        base = cls(ws_base)
        return [
            str(base if n == "main" else base.parent / f"{base.name}-{n}")
            for n in self._derive_agent_names(config_file)
        ]

    async def _exec_sandbox(self, exec_command, timeout: int):
        """一次性 exec, 返回 Result。上传/清理逐条调用, 便于拿到各自的退出码。"""
        exec_request = ExtendExecCommand(command=exec_command, timeout=timeout)
        return await self.execution_client.extend(args=exec_request.to_dict())

    async def _upload_one(
        self, src: str, dst: str, sandbox_type: str, config_dir: str
    ) -> str:
        """上传单个源目录, 返回 'ok' | 'missing' | 'fail:<rc>'。

        首次使用增量上传；若 obsutil 返回 rc=8（批量任务部分成功），从输出
        提取 Task id，后续通过 ``cp -recover=<TaskId>`` 只重传失败对象，不再
        重新扫描和上传整个目录。Windows / Linux 使用同一套恢复语义。
        """
        s3 = self.client_config.s3
        exe = s3.s3_download_script or "obsutil"
        remote = f"{s3.bucket_name}/{dst}"
        upload_retries = 3
        attempts = upload_retries + 1
        recover_task_id: Optional[str] = None
        result = None
        stdout = ""
        stderr = ""
        effective_rc = None

        for attempt in range(1, attempts + 1):
            if attempt > 1:
                delay = random.uniform(0, 60)
                self.logger.warning(
                    f"[upload_traj] retry {attempt - 1}/{upload_retries} | "
                    f"wait={delay:.1f}s | task_id={recover_task_id or '-'} | src={src}"
                )
                await asyncio.sleep(delay)

            if sandbox_type == "windows":
                if recover_task_id:
                    script = (
                        f"& '{exe}' cp '-recover={recover_task_id}' "
                        "-f -u -j=2 -p=2; "
                        "Write-Output ('HIVE_RC=' + $LASTEXITCODE)"
                    )
                else:
                    # 显式区分「源不存在」与「上传失败」。
                    script = (
                        f"if (Test-Path '{src}') {{ "
                        f"& '{exe}' cp '{src}' '{remote}' -r -f -u -j=2 -p=2; "
                        "Write-Output ('HIVE_RC=' + $LASTEXITCODE) "
                        "} else { Write-Output 'HIVE_MISSING' }"
                    )
                exec_command = ps_command(script, config_dir)
            else:
                if recover_task_id:
                    script = (
                        f"{exe} cp -recover={recover_task_id} "
                        "-f -u -j=2 -p=2; echo HIVE_RC=$?"
                    )
                else:
                    script = (
                        f"if [ -e '{src}' ]; then "
                        f"{exe} cp '{src}' '{remote}' -r -f -u -j=2 -p=2; "
                        "echo HIVE_RC=$?; else echo HIVE_MISSING; fi"
                    )
                exec_command = ["/bin/bash", "-c", script]

            exec_error = None
            try:
                result = await self._exec_sandbox(
                    exec_command, self.config.obs_config.upload_timeout
                )
            except Exception as exc:
                # 执行通道直接抛异常（连接中断/超时）同样属于可重试的传输层故障。
                exec_error = exc
                result = None

            result_data = (result.data if result is not None else {}) or {}
            stdout = result_data.get("stdout", "") or ""
            stderr = result_data.get("stderr", "") or ""
            if result is not None and "HIVE_MISSING" in stdout:
                return "missing"

            rc_match = re.search(r"HIVE_RC=(-?\d+)", stdout)
            rc = int(rc_match.group(1)) if rc_match else None
            effective_rc = rc if rc is not None else result_data.get("exit_code")
            if (result is not None and rc == 0
                    and result.code == ErrorCode.SUCCESS[0]):
                noise = _meaningful_stderr(stderr)
                if noise:
                    self.logger.warning(
                        f"[upload_traj] obsutil stderr {src} -> {remote}:\n{noise}"
                    )
                if attempt > 1:
                    self.logger.info(
                        f"[upload_traj] recover OK | "
                        f"attempt={attempt}/{attempts} | src={src}"
                    )
                return "ok"

            # 传输层失败（沙箱内执行通道断开/重启）与 obsutil 自查的退出码无关:
            # 抛异常、拿不到 HIVE_RC、sdk_code 非成功，或 stderr 出现连接类错误。
            # 这类抖动必须重试——否则一次通道抖动就让整批轨迹上传失败。
            transport_error = exec_error is not None or (
                result.code != ErrorCode.SUCCESS[0]
                or rc is None
                or any(marker in stderr for marker in (
                    "<urlopen error", "Connection refused",
                    "Remote end closed", "Connection reset",
                ))
            )
            if transport_error:
                if attempt < attempts:
                    detail = (f"{type(exec_error).__name__}: {exec_error}"
                              if exec_error is not None else
                              f"rc={effective_rc} sdk_code={result.code} "
                              f"stderr={stderr[:200]!r}")
                    self.logger.warning(
                        f"[upload_traj] transport error attempt={attempt}/{attempts} | "
                        f"retry | src={src} | {detail}"
                    )
                    # 通道失败不会产出 Task id, 下一轮重新整目录上传。
                    recover_task_id = None
                    continue
                if exec_error is not None:
                    raise exec_error
                break

            # 部分失败时 obsutil 会生成失败任务清单。recover 本身也可能生成
            # 新 Task id，所以下一轮始终使用本轮输出里的最后一个 id。
            task_ids = re.findall(
                r"Task id:\s*([0-9A-Za-z-]+)",
                f"{stdout}\n{stderr}",
                re.IGNORECASE,
            )
            if rc != 8 or not task_ids or attempt == attempts:
                break
            recover_task_id = task_ids[-1]

        # 普通日志只保留一行摘要；完整 stdout/stderr 使用项目统一的边框样式，
        # 且带 sandbox_detail 标记，不会刷进 nohup.log。
        result_data = result.data or {}
        self.logger.error(
            f"[upload_traj] upload FAILED | attempts={attempt}/{attempts} | "
            f"rc={effective_rc} | sdk_code={result.code} | "
            f"exit_code={result_data.get('exit_code')} | src={src} | dst={remote}"
        )
        # obsutil 在大量小文件场景可能输出很长的进度信息，只展示末尾 2000 字符，
        # 其中通常包含失败统计、Task id 和具体错误。
        detail_result = SimpleNamespace(
            code=result.code,
            msg=getattr(result, "msg", ""),
            data={
                **result_data,
                "stdout": stdout[-2000:],
                "stderr": stderr[-2000:],
            },
        )
        _log_sandbox_detail(
            self.logger,
            f"OBS upload failed — rc={effective_rc} — {src} -> {remote}",
            detail_result,
            level=logging.ERROR,
        )
        return f"fail:{effective_rc}"

    async def _upload_traj_to_obs(self, config_file: str) -> bool:
        """Upload execution traj (logs) to OBS.
        兜底调用: 无论 pipeline 走到哪一步, 只要 execution_client 存活就应该被调用一次。
        """
        if self.execution_client is None:
            self.logger.warning("[upload_traj] execution_client is None, skip")
            return False

        sandbox_type = self.config.sandbox_config.sandbox_type
        sandbox_cfg = self.config.sandbox_config
        # 沙箱路径一律用 Pure*Path 拼: hive 跑在 Linux 主机上,
        PathCls = PureWindowsPath if sandbox_type == "windows" else PurePosixPath
        bucket_path = os.path.join(
            self.config.obs_config.traj_save_path, Path(config_file).stem,
        )
        code_stem = Path(self.config.main_code_tar).stem
        task_logs = str(PathCls(sandbox_cfg.workspace, code_stem, "logs"))
        per_agent_workspaces = self._derive_per_agent_workspaces(config_file)
        # 按 _FRAMEWORK_LAYOUTS 中定义的 skill_subdir 清理旧 skills（各 harness 的 skills 目录不同）。
        # 必须在上传前整个删掉：skill 目录里常带 node_modules（image-search 就有 415 个文件），
        # 这部分是确定性的依赖副本，传上去只会拖慢上传、撑大 OBS，且 obsutil 对它
        # 恒返回 rc=8（实测每个任务都是 Failed count=415，导致整批 S009 失败）。
        # 每个 agent workspace 的 skill_subdir 都要清，不只是 main。
        skill_subdir = _FW.get("skill_subdir", "skills")
        # 清理目标 (每条单独执行, 失败只告警 —— 清理不成功不该让整个 traj 上传失败)
        if sandbox_type == "windows":
            purge_targets = [
                str(PathCls(ws, d))
                for ws in per_agent_workspaces
                for d in ([skill_subdir, ".opencode"] if self.config.sandbox_config.harness_type == "opencode" else [skill_subdir])
            ]
        else:
            purge_targets = [
                str(PurePosixPath(ws, d))
                for ws in per_agent_workspaces
                for d in ([skill_subdir, ".opencode"] if self.config.sandbox_config.harness_type == "opencode" else [skill_subdir])
            ]
        if self.config.sandbox_config.harness_type == "codex":
            # Codex 会话下载的 skills 也先删除，再上传 OBS。
            for ws in per_agent_workspaces:
                purge_targets.append(str(PathCls(ws, ".sessions", "*", ".agents", "skills")))
        if self.config.sandbox_config.harness_type == "taichu":
            # taichu 上传整个 user/agent_instances，其中每个 persona 的 meta_data/skills
            # 也会被带上（image-search 等常带 node_modules），上传前按 persona 清掉。
            home = sandbox_cfg.home
            purge_targets = [
                str(PathCls(taichu_agent_root(n, home, PathCls), "meta_data", "skills"))
                for n in self._derive_agent_names(config_file)
            ]

        # 固定路径直接落到 bucket_path 下（workdir / logs / per-agent workspace）。
        uploads = [
            (sandbox_cfg.result_workdir, bucket_path),
            (task_logs, bucket_path),
        ]
        if self._proxy_active():
            # 用量统计: 时机/路径/尽力而为语义见 _gen_proxy_summary 注释
            await self._gen_proxy_summary(
                sandbox_type, str(PathCls(sandbox_cfg.workspace, code_stem))
            )
            proxy_logs = str(PathCls(sandbox_cfg.workspace, code_stem, "logs_proxy"))
            uploads.append((proxy_logs, bucket_path))
        elif self.config.pipeline_steps and self.config.pipeline_steps[0].is_restore:
            # restore 不启动网关，但 logs_proxy 是从源轨迹下载回来的，原样带到新目录。
            uploads.append((str(PathCls(sandbox_cfg.workspace, code_stem, "logs_proxy")), bucket_path))
        if self.config.pipeline_steps:
            # 流水线各步的 input.json / result.json / step.log → {config_stem}/_steps/
            uploads.append((str(PathCls(sandbox_cfg.workspace, STEPS_DIR_NAME)), bucket_path))
        uploads += [(ws, bucket_path) for ws in per_agent_workspaces]

        if self.config.sandbox_config.harness_type == "hermes":
            # hermes 每个 profile(<agent-name>) 下都有同名 sessions/logs/workspace，保留 profiles/<name>/ 层
            for pattern in _FW["upload_paths"]:
                for n in self._derive_agent_names(config_file):
                    src = pattern.replace("*", n)
                    dst = os.path.join(bucket_path, "profiles", n)
                    uploads.append((src, dst))
        else:
            uploads += [(p, bucket_path) for p in _FW["upload_paths"]]

        config_dir = str(PureWindowsPath(
            sandbox_cfg.harness_sandbox_config_file).parent).replace("\\", "/")

        # ---- 清理旧 skills: 逐条执行, 失败只告警 ----
        # 注意: _exec_sandbox 只在「命令没发出去」时抛异常, 命令本身跑失败(退出码非 0)
        # 不会抛。原先只 try/except 而不看返回码, 清理失败是完全静默的
        for target in purge_targets:
            if sandbox_type == "windows":
                # rmdir 在文件被占用时可能输出错误却仍返回 0，不能只信退出码。
                # 最多尝试 3 次，每次都用 Test-Path 验证目录是否真的消失。
                ps_target = target.replace("'", "''")
                path_option = "-Path" if "*" in target else "-LiteralPath"
                purge_cmd = (
                    f"$target='{ps_target}'; $purged=$false; "
                    "for($attempt=1; $attempt -le 3; $attempt++) { "
                    f"if(!(Test-Path {path_option} $target)) {{ "
                    "$purged=$true; Write-Output ('HIVE_PURGE_OK attempt='+$attempt); break }; "
                    f"Remove-Item {path_option} $target -Recurse -Force "
                    "-ErrorAction SilentlyContinue; "
                    f"if(!(Test-Path {path_option} $target)) {{ "
                    "$purged=$true; Write-Output ('HIVE_PURGE_OK attempt='+$attempt); break }; "
                    "if($attempt -lt 3) { Start-Sleep -Seconds 2 } }; "
                    "if(!$purged) { Write-Output 'HIVE_PURGE_FAILED attempts=3'; exit 1 }"
                )
                exec_command = ps_command(purge_cmd, config_dir)
                purge_timeout = max(self.config.simple_bash_timeout, 120)
            else:
                if "*" in target:
                    purge_cmd = f"rm -rf {target}"
                else:
                    purge_cmd = f"rm -rf '{target}'"
                exec_command = ["/bin/bash", "-c", purge_cmd]
                purge_timeout = self.config.simple_bash_timeout
            try:
                purge_result = await self._exec_sandbox(
                    exec_command, purge_timeout
                )
                purge_data = purge_result.data or {}
                purge_code = purge_data.get("exit_code")
                purge_stdout = purge_data.get("stdout", "") or ""
                if purge_result.code != ErrorCode.SUCCESS[0] or purge_code != 0:
                    purge_err = purge_data.get("stderr", "") or ""
                    self.logger.warning(
                        f"[upload_traj] purge non-zero {target}: "
                        f"code={purge_result.code} exit={purge_code} "
                        f"stdout={purge_stdout[:200]!r} stderr={purge_err[:200]!r}; "
                        "continue uploading this workspace"
                    )
                elif sandbox_type == "windows":
                    self.logger.info(
                        f"[upload_traj] purge verified {target}: "
                        f"{purge_stdout.strip()}"
                    )
            except Exception as e:
                self.logger.warning(
                    f"[upload_traj] purge failed {target}: {e}; "
                    "continue uploading this workspace"
                )

        # ---- 上传: 每个源单独 exec, 各自判定 ok / missing / fail ----
        # rc=8 的重试由 _upload_one 使用 obsutil -recover 完成，只重传失败对象。
        uploaded_srcs: list[str] = []
        missing_srcs: list[str] = []
        failures: list[str] = []
        for src, dst in uploads:
            try:
                outcome = await self._upload_one(src, dst, sandbox_type, config_dir)
            except Exception as e:
                failures.append(f"{src} -> {dst} ({type(e).__name__}: {e})")
                self.logger.error(
                    f"[upload_traj] FAILED {src} -> {dst} {type(e).__name__}: {e}"
                )
                continue
            if outcome == "ok":
                uploaded_srcs.append(src)
            elif outcome == "missing":
                # 显式记录缺失, 不再让 if exist 把「没有」伪装成「成功」
                missing_srcs.append(src)
                self.logger.warning(f"[upload_traj] skip (src missing): {src}")
            else:
                failures.append(f"{src} -> {dst} ({outcome})")

        self.logger.info(
            f"[upload_traj] bucket={self.client_config.s3.bucket_name}/{bucket_path} "
            f"uploaded={len(uploaded_srcs)} "
            f"missing={len(missing_srcs)} failed={len(failures)}"
        )
        if not uploaded_srcs:
            # 一个源都没传上去。区分「沙箱里确实没有源目录」与「全部上传失败」,
            # 两者排查方向完全不同, 不能统一报 no source existed。
            if failures:
                reason = "all sources failed to upload"
            elif missing_srcs:
                reason = "all sources missing in sandbox"
            else:
                reason = "no source configured"
            self.logger.error(
                f"[upload_traj] FAILED bucket={bucket_path} reason={reason} "
                f"(uploaded=0 missing={len(missing_srcs)} failed={len(failures)})"
            )
            raise HiveError("S009", detail=f"bucket={bucket_path} " + "; ".join(failures))
        if failures:
            # 部分源上传失败: 轨迹已基本落盘, 不再让整个任务失败。
            # 否则任务进 failed.jsonl, 下一级重跑会把 agent 从头再跑一遍
            self.logger.error(
                f"[upload_traj] partial failure bucket={bucket_path}: "
                f"uploaded={len(uploaded_srcs)} failed={len(failures)}, 视为成功; "
                f"明细: " + "; ".join(failures)
            )
        return True


    async def _execute_task(self, config_file: str, task_idx: int) -> None:
        """Execute the full task pipeline.

        各模式主要差异:
          openclaw: 通过 _start_openclaw_gateway 启动 node gateway 进程
                    (内部会先 _copy_agent_config 把 openclaw.json 上传)
          openclaw-tui: 只上传 openclaw.json，由 openclaw-task 在进程内通过
                        ``agent --local --json`` 启动每轮 CLI，不启动 Gateway
          hermes:   只 _copy_agent_config 把 ~/.hermes/config.yaml 上传
                    (没有 gateway 进程, AIAgent 进程内调用)
        其他步骤变量复用, 路径靠 config.yaml 覆写。
        """
        sandbox_type = self.config.sandbox_config.sandbox_type
        if sandbox_type == "windows":
            await self._setup_windows_obsutil()
            await self._patch_taichu_image_reading()
        elif sandbox_type == "harmony_pc_x86":
            await self._setup_harmony_obsutil()
        else:
            await self._setup_linux_obsutil()   # 临时补丁: 仅对登记的 Linux 镜像生效
        await self._upload_and_extract_code(sandbox_type)
        await self._download_s3_skills(config_file, sandbox_type)
        await self._download_s3_user_profile(config_file, sandbox_type)
        await self._upload_harness_md(config_file, sandbox_type)
        await self._download_s3_agents(sandbox_type)
        await self._upload_data_config(config_file)
        if self._step_imports:
            await self._import_upstream(config_file)
        # 单一插件阶段：生成任务独立配置副本并替换 URL、生成/上传映射、启动代理。
        # proxy_enable=false 时整段直接跳过；后续 gateway 按相同规则重建独立副本。
        await self._setup_llm_proxy(config_file, sandbox_type)
        harness_type = self.config.sandbox_config.harness_type.strip().lower()
        stop_jiuwenswarm = harness_type in _JIUWENSWARM_TYPES
        try:
            if harness_type == "openclaw":
                if sandbox_type == "windows":
                    await self._start_openclaw_gateway_windows(config_file)
                else:
                    await self._start_openclaw_gateway(config_file)
            elif stop_jiuwenswarm:
                # 先启动 jiuwenswarm 网关, 再跑主程序 (内部会先上传 jw_config.yaml)
                if sandbox_type == "windows":
                    await self._start_jiuwenswarm_gateway_windows(config_file)
                else:
                    await self._start_jiuwenswarm_gateway(config_file)
            else:
                # 就地改写 → 上传 agent config + user_proxy_model → 还原
                await self._copy_agent_config(config_file)
            if sandbox_type == "windows":
                await self._run_main_script_windows(config_file, task_idx)
            else:
                await self._run_main_script(config_file, task_idx)
        finally:
            if stop_jiuwenswarm:
                try:
                    if sandbox_type == "windows":
                        await self._stop_jiuwenswarm_gateway_windows()
                    else:
                        await self._stop_jiuwenswarm_gateway()
                except Exception as e:
                    # 停止失败不覆盖主任务的原始异常；OBS 上传仍会执行并记录结果。
                    self.logger.error(
                        f"Failed to stop JiuwenSwarm gateway before OBS upload: "
                        f"{type(e).__name__}: {e}\n{traceback.format_exc()}"
                    )

    # ------------------------------------------------------------------
    # 多步骤流水线（run_config.pipeline）
    # ------------------------------------------------------------------
    # 第一期：所有步骤共用第一步建的沙箱（reuse）。第一步 = 原有 _execute_task 全流程，
    # 后续步骤只在同一沙箱里解压自己的代码（或沿用前一步代码目录）并跑入口脚本。
    # 交接文件放在 {workspace}/_steps/{step}/attempt-001/，随轨迹上传到
    # traj_save_path/{config_stem}/_steps/。

    async def _sandbox_bash(self, script: str, timeout: int, what: str):
        """跑一段 bash，返回 (exit_code, stdout)。沙箱调用本身失败时返回 (-1, "")。"""
        result = await self._exec_sandbox(["/bin/bash", "-c", script], timeout)
        data = (result.data or {}) if result else {}
        if result is None or result.code != ErrorCode.SUCCESS[0]:
            _log_sandbox_detail(self.logger, f"{what} failed", result, level=logging.ERROR)
            return -1, ""
        return int(data.get("exit_code") if data.get("exit_code") is not None else -1), data.get("stdout") or ""

    async def _write_sandbox_json(self, remote_path: str, payload: dict, what: str) -> None:
        """把小 JSON 写进沙箱。"""
        await self._write_sandbox_text(
            remote_path, json.dumps(payload, ensure_ascii=False, indent=2), what)

    async def _write_sandbox_text(self, remote_path: str, text: str, what: str) -> None:
        """把小文本文件写进沙箱：base64 走 argv，避免引号/换行转义问题。"""
        import base64
        blob = base64.b64encode(text.encode("utf-8")).decode("ascii")
        parent = str(PurePosixPath(remote_path).parent)
        rc, _ = await self._sandbox_bash(
            f"mkdir -p {shlex.quote(parent)} && printf %s {blob} | base64 -d > {shlex.quote(remote_path)}",
            self.config.simple_bash_timeout, what,
        )
        if rc != 0:
            raise HiveError("C002", detail=f"{what}: {remote_path}")

    async def _read_step_result(self, result_path: str) -> Optional[str]:
        marker = "__HIVE_NO_STEP_RESULT__"
        rc, out = await self._sandbox_bash(
            f"if [ -f {shlex.quote(result_path)} ]; then cat {shlex.quote(result_path)}; else echo {marker}; fi",
            self.config.simple_bash_timeout, "read step result",
        )
        if rc != 0 or out.strip() == marker:
            return None
        return out

    async def _write_extra_config(self, step: StepConfig, sdir: str) -> None:
        """把该步的 input.yaml 版本写成 {sdir}/extra_config.yaml（随 _steps/ 上传 OBS 留档）。"""
        if (step.extra_config or "").strip():
            await self._write_sandbox_text(
                f"{sdir}/{EXTRA_CONFIG_FILE}", step.extra_config, "write extra config")

    def _step_env_exports(self, step: StepConfig, input_path: str, result_path: str, sdir: str) -> str:
        # HIVE_EXTRA_CONFIG 只在该步选了 input.yaml 版本时才有（指向 {sdir}/extra_config.yaml）
        env = {"HIVE_STEP_INPUT": input_path, "HIVE_STEP_OUTPUT": result_path,
               "HIVE_STEP_ID": step.id, **extra_config_env(step, sdir),
               **import_env(step, self.config.sandbox_config.workspace), **step.step_env}
        return "".join(f"export {k}={shlex.quote(str(v))} && " for k, v in env.items())

    async def _append_step_record(self, record: dict) -> None:
        path = os.path.join(self.config.task_output_path, self.config.task_steps_record)
        async with _file_lock:
            async with aiofiles.open(path, "a", encoding="utf-8") as f:
                await f.write(json.dumps(record, ensure_ascii=False) + "\n")

    async def _stop_llm_proxy_for_handoff(self) -> None:
        """rollout 结束后停掉本地网关，确保 logs_proxy/traj/data 写完再交给 reformat。

        llm_proxy_lite 每条记录在请求结束时追加写入；SIGTERM 让 uvicorn 优雅退出、
        等在途请求落盘。先生成用量统计（与 _upload_traj_to_obs 里的调用相同，重复执行无副作用）。
        """
        if not self._proxy_active():
            return
        workspace = self.config.sandbox_config.workspace
        code_stem = Path(self.config.main_code_tar).stem
        await self._gen_proxy_summary("linux", str(PurePosixPath(workspace, code_stem)))
        # 首字母加方括号：正则仍匹配网关进程，但不匹配执行这段命令的 shell 自己的命令行，
        # 否则 pkill -f 会连同所在 shell 一起杀掉（rc=143），后面的等待循环不会执行。
        pattern = shlex.quote(f"[{PROXY_DIR_NAME[0]}]{PROXY_DIR_NAME[1:]}/app.py")
        rc, _ = await self._sandbox_bash(
            f"pkill -TERM -f {pattern}; for i in $(seq 1 20); do "
            f"pgrep -f {pattern} >/dev/null || exit 0; sleep 0.5; done; pkill -KILL -f {pattern}; exit 0",
            max(self.config.simple_bash_timeout, 30), "stop llm proxy",
        )
        self.logger.info(f"[pipeline] llm proxy stopped before handoff (rc={rc})")

    async def _import_upstream(self, config_file: str) -> None:
        """多节点流水线：把上游阶段该样本的 OBS 目录下载到 {workspace}/_upstream/{name}/。

        平台只把上一阶段通过的样本放进本阶段（include.jsonl），所以目录为空按缺输入（P002）处理。
        """
        s3 = self.client_config.s3
        exe = s3.s3_download_script or "obsutil"
        stem = Path(config_file).stem
        workspace = self.config.sandbox_config.workspace
        for imp in self._step_imports:
            src = f"{imp.obs_root}/{stem}/"
            dst = shlex.quote(upstream_dir(workspace, imp.name))
            started = time.time()
            rc, _ = await self._sandbox_bash(
                f"mkdir -p {dst} && {exe} cp {shlex.quote(src)} {dst} -r -f -flat",
                self.config.obs_config.download_timeout, f"import {imp.name}")
            if rc != 0:
                raise HiveError("P004", detail=f"import {imp.name}: {src} (rc={rc})")
            rc, _ = await self._sandbox_bash(
                f'test -n "$(ls -A {dst} 2>/dev/null)"', self.config.simple_bash_timeout, "check import")
            if rc != 0:
                raise HiveError("P002", detail=f"上游结果为空: {src}")
            self.logger.info(f"[import] {src} -> {upstream_dir(workspace, imp.name)} "
                             f"in {time.time() - started:.1f}s")

    async def _execute_restore(self, config_file: str, step: StepConfig, task_root: str,
                               *, source_root: str = "", clean_paths: Optional[list] = None,
                               check_stats: bool = True) -> None:
        """restore 步骤：解压代码 → 把 {source}/{config_stem}/ 下的轨迹下载回原沙箱路径。

        _upload_traj_to_obs 的逆过程（映射规则见 utils/pipeline.restore_plan）。路径与原沙箱
        一致，traj_stats_result.json 里的会话绝对路径直接可用。obsutil 下载不存在的前缀时
        返回 0 并留下空目录，所以非 0 一律按下载失败（P004）处理，样本缺轨迹靠 stats 判定（P002）。
        """
        await self._setup_linux_obsutil()
        await self._upload_and_extract_code("linux")
        s3 = self.client_config.s3
        if not source_root:
            source_root = restore_source_root(step.params.get("source_traj_path", ""), s3.bucket_name)
        config_stem = Path(config_file).stem
        plan = restore_plan(
            source_root=source_root,
            config_stem=config_stem,
            task_root=task_root,
            upload_paths=list(_FW.get("upload_paths") or []),
            workspaces=self._derive_per_agent_workspaces(config_file),
            agent_names=self._derive_agent_names(config_file),
            harness=self.config.sandbox_config.harness_type,
        )
        exe = s3.s3_download_script or "obsutil"
        timeout = self.config.obs_config.download_timeout
        for item in plan:
            dst = shlex.quote(item.local_path)
            if item.kind == "dir":
                cmd = f"mkdir -p {dst} && {exe} cp {shlex.quote(item.obs_uri)} {dst} -r -f -flat"
            else:
                parent = shlex.quote(str(PurePosixPath(item.local_path).parent))
                # 单个对象不存在时 obsutil 报错，先 stat 一下，缺了就跳过（与目录缺失时留空目录同义）。
                cmd = (f"mkdir -p {parent} && if {exe} stat {shlex.quote(item.obs_uri)} >/dev/null 2>&1; "
                       f"then {exe} cp {shlex.quote(item.obs_uri)} {dst} -f; else echo HIVE_RESTORE_SKIP; fi")
            started = time.time()
            rc, out = await self._sandbox_bash(cmd, timeout, f"restore {item.obs_uri}")
            if rc != 0:
                raise HiveError("P004", detail=f"{item.obs_uri} -> {item.local_path} (rc={rc})")
            note = " (missing, skipped)" if "HIVE_RESTORE_SKIP" in out else ""
            self.logger.info(f"[restore] {item.obs_uri} -> {item.local_path}{note} "
                             f"in {time.time() - started:.1f}s")

        # 源目录里有上次 reformat / 内嵌导出的产物，清掉再交给后续步骤，避免新旧混在一起。
        logs = PurePosixPath(task_root, "logs")
        if clean_paths is None:
            clean_paths = [str(logs / "roller"), str(logs / "panguml")]
        stats = shlex.quote(str(logs / "traj_stats_result.json"))
        rm = ("rm -rf " + " ".join(shlex.quote(p) for p in clean_paths) + "; ") if clean_paths else ""
        rc, _ = await self._sandbox_bash(
            f"{rm}{'test -f ' + stats if check_stats else 'true'}",
            self.config.simple_bash_timeout, "check restored stats")
        if rc != 0:
            raise HiveError("P002", detail=f"源轨迹缺少 logs/traj_stats_result.json: {source_root}/{config_stem}/")

    async def _execute_pipeline(self, config_file: str, task_idx: int, env_id: str) -> None:
        steps: list[StepConfig] = self.config.pipeline_steps
        by_id = {s.id: s for s in steps}
        workspace = self.config.sandbox_config.workspace
        config_stem = Path(config_file).stem
        obs_prefix = ""
        if self.config.obs_config.traj_save_path:
            obs_prefix = (f"{self.client_config.s3.bucket_name.rstrip('/')}/"
                          f"{self.config.obs_config.traj_save_path.strip('/')}/{config_stem}")
        task_info = {
            "config_name": os.path.basename(config_file),
            "task_idx": task_idx,
            "harness": self.config.sandbox_config.harness_type,
            "data_config": str(PurePosixPath(self.config.sandbox_config.data_config_path,
                                             os.path.basename(config_file))),
            "traj_obs_root": (obs_prefix + "/") if obs_prefix else "",
        }
        resolved_outputs: dict[str, dict] = {}
        results: dict[str, dict] = {}
        attempt = 1
        start_idx = 0
        task_root = code_root_of(steps[0], by_id, workspace, top_dir_of=_tar_top_dir)
        resume = (self.config.pipeline_resume.get(task_info["config_name"])
                  if self.config.pipeline_resume_steps else None)
        if resume is not None and obs_prefix:
            # 步骤级续跑：前面的步骤上次已通过并上传。新沙箱里从本实例自己的轨迹目录还原，
            # 清掉要重跑的步骤的旧产物，再从起点继续；被跳过的步骤不再写 steps.jsonl。
            start_idx, attempt = resume.start, resume.attempt
            self.logger.info(f"[pipeline] resume from step={steps[start_idx].id} "
                             f"({start_idx + 1}/{len(steps)}) attempt={attempt}")
            clean = [resolve_output(spec, task_root, "")["local_path"]
                     for s in steps[start_idx:] for spec in s.outputs.values()
                     if spec.path not in ("", ".")]
            await self._execute_restore(config_file, steps[0], task_root,
                                        source_root=obs_prefix.rsplit("/", 1)[0],
                                        clean_paths=clean, check_stats=False)
            for s in steps[:start_idx]:
                resolved_outputs[s.id] = {name: resolve_output(spec, task_root, obs_prefix)
                                          for name, spec in s.outputs.items()}
                results[s.id] = {"decision": "pass", "params": {}, "resumed": True}

        async def record(step: StepConfig, decision: str, error_code: str = "",
                         error: str = "", started: float = 0.0) -> None:
            try:
                await self._append_step_record({
                    "config_name": task_info["config_name"], "task_idx": task_idx,
                    "step_id": step.id, "step_type": step.type, "attempt": attempt,
                    "decision": decision, "error_code": error_code, "error": (error or "")[:500],
                    "env_id": env_id,
                    "elapsed": round(time.perf_counter() - started, 1) if started else 0.0,
                    "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                })
            except Exception as e:
                self.logger.error(f"[pipeline] write steps record failed: {e}")

        for idx, step in enumerate(steps):
            if idx < start_idx:
                continue
            started = time.perf_counter()
            sdir = step_dir(workspace, step.id, attempt)
            input_path = f"{sdir}/input.json"
            result_path = f"{sdir}/result.json"
            code_root = code_root_of(step, by_id, workspace, top_dir_of=_tar_top_dir)
            step_input = build_step_input(step=step, attempt=attempt, task=task_info,
                                          resolved_outputs=resolved_outputs,
                                          upstream_results=results)
            if idx == 0 and step.imports:
                step_input["inputs"].update(import_inputs(step, workspace, config_stem))
            self.logger.info(f"[pipeline] step={step.id} ({idx + 1}/{len(steps)}) BEGIN code_root={code_root}")
            sem = self.config.step_semaphores.get(step.id)
            exit_code = 0
            try:
                async with (sem if sem is not None else nullcontext()):
                    if idx == 0 and step.is_restore:
                        # 第一步是 restore：不跑 harness，把源轨迹下载回原路径。
                        await self._execute_restore(config_file, step, task_root)
                        await self._write_sandbox_json(input_path, step_input, "write step input")
                    elif idx == 0:
                        # 第一步：原有完整流程（建环境、解压代码、harness、主脚本）。
                        # input.json 要在主脚本之前写好，_execute_task 内部不认识流水线。
                        await self._write_sandbox_json(input_path, step_input, "write step input")
                        await self._write_extra_config(step, sdir)
                        self._step_env_prefix = self._step_env_exports(step, input_path, result_path, sdir)
                        self._step_imports = list(step.imports)
                        self._main_script_timeout = step.timeout
                        await self._execute_task(config_file, task_idx)
                    else:
                        if idx == 1 and start_idx == 0:
                            await self._stop_llm_proxy_for_handoff()
                        if step.code_tar:
                            await self._upload_and_extract_code(
                                "linux", step.code_tar, code_extract_dir(step, workspace, is_first=False))
                        missing = []
                        for name, spec in step_input["inputs"].items():
                            flag = "-d" if spec["kind"] == "dir" else "-f"
                            rc, _ = await self._sandbox_bash(
                                f"test {flag} {shlex.quote(spec['local_path'])}",
                                self.config.simple_bash_timeout, "check step input")
                            if rc != 0:
                                missing.append(f"{name}={spec['local_path']}")
                        if missing:
                            raise HiveError("P002", detail=f"step {step.id}: " + ", ".join(missing))
                        await self._write_sandbox_json(input_path, step_input, "write step input")
                        await self._write_extra_config(step, sdir)
                        # 沙箱 exec 实际由 /bin/sh（dash）执行，不能用 pipefail 等 bash 语法。
                        # 先把输出写进 step.log 再 cat，退出码取 python 本身的，而不是 tee 的。
                        step_log = shlex.quote(sdir + "/step.log")
                        script = (
                            f"{self._step_env_exports(step, input_path, result_path, sdir)}"
                            f"cd {shlex.quote(code_root)} && "
                            f"{{ python {shlex.quote(step.main_python_file)} "
                            f"> {step_log} 2>&1; rc=$?; "
                            f"cat {step_log}; exit $rc; }}"
                        )
                        exec_result = await self._exec_sandbox(
                            ["/bin/bash", "-c", script], step.timeout or self.config.main_python_timeout)
                        data = (exec_result.data or {}) if exec_result else {}
                        failed_call = exec_result is None or exec_result.code != ErrorCode.SUCCESS[0]
                        raw_rc = data.get("exit_code")
                        exit_code = -1 if failed_call or raw_rc is None else int(raw_rc)
                        _log_sandbox_detail(
                            self.logger, f"step {step.id} script {'OK' if exit_code == 0 else 'failed'}",
                            exec_result, level=(logging.INFO if exit_code == 0 else logging.ERROR))

                raw = await self._read_step_result(result_path)
                result, problem = normalize_result(raw, step=step, attempt=attempt, exit_code=exit_code)
                if problem:
                    raise HiveError("P001", detail=f"step {step.id}: {problem}")
            except Exception as e:
                code = e.code if isinstance(e, HiveError) else "X999"
                await record(step, "error", code, f"{type(e).__name__}: {e}", started)
                for rest in steps[idx + 1:]:
                    await record(rest, "skipped", "", f"上游步骤 {step.id} 失败")
                raise

            # 把本步产物解析成绝对路径 + OBS 地址，供下游 input.json 使用并存档到 result.json。
            # 相对路径一律以第一步的任务根目录为基准：产物写在那里（logs/ 随轨迹上传），
            # 本步即使用了自己的代码包（解压在 _code/<step_id>/），输出也不在自己的代码目录下。
            outs = {}
            for name, spec in result["outputs"].items():
                declared = step.outputs.get(name)
                port = PortSpec(kind=spec.get("kind") or (declared.kind if declared else "dir"),
                                path=spec["path"], format=declared.format if declared else "")
                outs[name] = resolve_output(port, task_root, obs_prefix)
            resolved_outputs[step.id] = outs
            results[step.id] = result
            archived = dict(result, outputs=outs)
            try:
                await self._write_sandbox_json(result_path, archived, "archive step result")
            except HiveError as e:
                self.logger.warning(f"[pipeline] archive result.json failed (ignored): {e}")

            decision = result["decision"]
            self.logger.info(
                f"[pipeline] step={step.id} END decision={decision} "
                f"synthesized={result.get('synthesized')} elapsed={time.perf_counter() - started:.1f}s")
            if decision == "pass" or (decision == "reject" and step.on_reject == "continue"):
                await record(step, decision, "", result.get("error") or "", started)
                continue
            code = "P003" if decision == "reject" else "S008"
            detail = f"step {step.id}: {result.get('error') or decision}"
            await record(step, decision, code, detail, started)
            for rest in steps[idx + 1:]:
                await record(rest, "skipped", "", f"上游步骤 {step.id} 结论为 {decision}")
            raise HiveError(code, detail=detail)

    async def run(self, config_file: str, task_idx: int = 0) -> TaskOutcome:
        """Run a single distillation task.

        Returns a TaskOutcome for the orchestrator and ThrottleController.
        """
        await asyncio.sleep(random.uniform(1, 10))
        start_time = time.perf_counter()
        # 三态: 任务成功 / 任务失败 (跑完了但 upload 失败) / 任务异常
        status: str = "任务失败"     # 默认最悲观
        error_msg: str = ""
        error_code: str = ""        # 具体错误码 (C001 / S001 / T001 / X999)
        env_ready: bool = False
        self.logger.info(
            f"===== BEGIN config={os.path.basename(config_file)} "
            f"framework={self.config.sandbox_config.harness_type} ====="
        )

        try:
            init_logger(self.global_config["global"]["logger"])
            request = EnvMakeRequest(**OmegaConf.to_container(self.client_config.env_make, resolve=True))
            result = await make(
                request, config=self.client_config
            )
            if isinstance(result, Result):
                self.logger.error(f"[C003] environment creation failed: {getattr(result, 'msg', '')}")
                _log_sandbox_detail(self.logger, "environment creation failed",
                                    result, level=logging.ERROR)
                raise HiveError("C003",
                                detail=getattr(result, "msg", "") or "",
                                sandbox_result=result)
            self.execution_client = result
            if self.config.sandbox_config.sandbox_type == "harmony_pc_x86":
                guest = HarmonyPcX86ExecutionClient(
                    result, guest_env=collect_guest_env(self._active_sandbox_env())
                )
                try:
                    await guest.wait_ready(self.client_config.env_make.wait_timeout)
                except BaseException:
                    # Do not leak an emulator when readiness validation fails.
                    await guest.close()
                    self.execution_client = None
                    raise
                self.execution_client = guest
            env_ready = True
            self.logger.info(
                f">>>>>> Task {task_idx}: env_id={self.execution_client.get_env_id()} "
                f"elapsed={time.perf_counter() - start_time:.1f}s <<<<<<"
            )
            if self.config.pipeline_steps:
                await self._execute_pipeline(
                    config_file, task_idx, str(self.execution_client.get_env_id()))
            else:
                await self._execute_task(config_file, task_idx)
            status = "任务成功"

        except HiveError as e:
            # 已分类的 pipeline 异常 (C/S/T)
            status = "任务异常"
            error_code = e.code
            error_msg = e.short + (f": {e.detail}" if e.detail else "")
            self.logger.error(
                f"[{e.code}] Task {task_idx} failed: {e}\n{traceback.format_exc()}"
            )

        except Exception as e:
            # 未分类的意外异常
            status = "任务异常"
            error_code = "X999"
            error_msg = f"{type(e).__name__}: {e}"
            self.logger.error(f"[X999] Task {task_idx} failed: {traceback.format_exc()}")
        finally:
            # ---- 兜底: 无论前面走到哪一步, 只要 env 起来了, 一律尝试 upload_traj ----
            uploaded: bool = False
            if env_ready:
                try:
                    self.logger.info("finalize=BEGIN name=upload_traj_to_obs")
                    uploaded = await self._upload_traj_to_obs(config_file)
                    self.logger.info(
                        f"finalize=END   name=upload_traj_to_obs "
                        f"result={'ok' if uploaded else 'FAIL'}"
                    )
                    if uploaded and self.config.pipeline_resume_steps:
                        # 步骤级续跑的依据：这之前通过的步骤，产物已在 OBS 上，可以还原
                        await self._append_step_record({
                            "config_name": os.path.basename(config_file), "task_idx": task_idx,
                            "step_id": UPLOAD_MARK_STEP, "decision": "pass",
                            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        })
                except Exception as e:
                    self.logger.error(
                        f"upload_traj_to_obs raised despite internal try: "
                        f"{e}\n{traceback.format_exc()}"
                    )
                    uploaded = False
            else:
                self.logger.warning("env never became ready, skip upload_traj_to_obs")

            # 轨迹上传失败只单独标记 upload 状态, 不把任务执行结论改成失败:
            # 产物已在沙箱落盘, 平台可据 complete 记录单独重传轨迹; 若判成
            # failed, 下一级重跑会让 agent 从头再跑一遍, 成本极高(单个任务
            # 常跑数分钟到数十分钟)。
            upload_error_code = ""
            if status == "任务成功" and not uploaded:
                upload_error_code = "S009"
                self.logger.error(
                    "finalize: trajectory upload failed but task output is "
                    f"complete; keep status={status} (error_code={upload_error_code}, "
                    "trajectory can be re-uploaded without re-running the agent)"
                )

            # ---- 记录 complete/failed ----
            try:
                if status == "任务成功":
                    await self._save_record(self.complete_record_file, config_file)
                else:
                    await self._save_record(self.failed_record_file, config_file)
            except Exception as e:
                self.logger.error(f"save_record failed: {e}\n{traceback.format_exc()}")

            # ---- 关闭 execution_client ----
            if self.execution_client is not None and isinstance(self.execution_client, ExecutionClient):
                if isinstance(self.execution_client, HarmonyPcX86ExecutionClient):
                    # Distinguish this wrapper from a conventional Linux client.
                    self.logger.info("Closing Harmony PC execution client")
                try:
                    await self.execution_client.close()
                except Exception as e:
                    self.logger.error(
                        f"execution_client.close() failed: {e}\n{traceback.format_exc()}"
                    )

            # ---- task-<idx>.log 结尾: 打印任务执行状态 ----
            elapsed = time.perf_counter() - start_time
            self.logger.info(
                f"===== 任务执行状态={status} "
                f"error_code={error_code or '-'} "
                f"upload_traj={'ok' if uploaded else 'FAIL'} "
                f"upload_error_code={upload_error_code or '-'} "
                f"env_ready={env_ready} "
                f"elapsed={elapsed:.1f}s "
                f"config={os.path.basename(config_file)}"
                + (f' error="{error_msg}"' if error_msg else "")
                + " ====="
            )

        return TaskOutcome(
            status=status,
            error_code=error_code,
            # 复用 error_msg: 它是 detail 的超集(HiveError 分支多一个 short 前缀),
            # 唯一消费方 throttle.record→classify_c003 只做子串匹配, 前缀不影响判定。
            detail=error_msg,
        )


# ============================================================================
# Task Orchestration
# ============================================================================

async def _rewrite_failed_record(config: TaskConfig) -> None:
    """把 failed.jsonl 合并重写为「累计失败 ∪ 本轮失败 − 本轮成功」。

    failed.jsonl 的语义是**累计失败清单**，不是本轮失败清单。曾经每次启动都
    os.remove 掉它，导致「停止后再启动」时历史失败数凭空归零、成功率虚高。
    现在改为：启动时读入 run_previous_failed，结束时合并重写。

    两条约束：

    1. **必须原地 truncate 写，不能用「临时文件 + os.replace」。**
       实例的 outputs 目录在 /mnt/sfs_turbo（NFSv3），不支持 rename，
       os.replace 会抛 Operation not permitted。见 sfs_turbo 迁移记录。

    2. 重写窗口内平台可能读到半截文件。文件只有文件名列表（几百 KB 级），
       写入是毫秒级；平台侧 _status_cache 有 5s TTL、后台 8s 一轮刷新，
       读到瞬时中间态的概率极低且下一轮自愈。不要为这点去引入锁文件。
    """
    failed_file = os.path.join(config.task_output_path, config.task_failed_record)
    final = (config.run_previous_failed | config.run_round_failed) - config.run_round_success

    # 本轮成功但历史上失败过的，从失败清单里剔除；本轮没跑到的历史失败保留。
    try:
        async with _file_lock:
            with open(failed_file, "w", encoding="utf-8") as f:
                if final:
                    f.write("\n".join(sorted(final)) + "\n")
    except OSError as e:
        logger.error(f"[rewrite_failed] {failed_file} 重写失败: {e}")
        return

    logger.info(
        f"[rewrite_failed] {failed_file}: 历史 {len(config.run_previous_failed)} "
        f"+ 本轮失败 {len(config.run_round_failed)} "
        f"- 本轮成功 {len(config.run_round_success)} = {len(final)}"
    )


async def _upload_records_to_obs(config: TaskConfig) -> None:
    """把本次运行的 complete.jsonl / failed.jsonl 上传到 OBS traj_save_path 下。"""
    traj_path = config.obs_config.traj_save_path
    obsutil_bin = config.obs_config.s3_download_script or "obsutil"
    dest = check_bucket_path(f"{config.obs_config.traj_save_bucket}/{traj_path}")

    for record_name in (config.task_complete_record, config.task_failed_record):
        local_path = os.path.join(config.task_output_path, record_name)
        if not os.path.exists(local_path):
            logger.info(f"[upload_records] {local_path} not found, skip")
            continue
        cmd = [obsutil_bin, "cp", local_path, dest, "-f"]
        try:
            rc = await asyncio.to_thread(
                run_cmd_stream, cmd, timeout=config.obs_config.upload_timeout
            )
            if rc == 0:
                logger.info(f"[upload_records] uploaded {local_path} -> {dest}")
            else:
                logger.error(f"[upload_records] upload failed rc={rc}: {local_path}")
        except Exception as e:
            logger.error(
                f"[upload_records] exception uploading {local_path}: "
                f"{e}\n{traceback.format_exc()}"
            )


async def _worker(
    worker_id: int,
    task_queue: asyncio.Queue,
    config: TaskConfig,
    throttle: Optional[ThrottleController] = None,
) -> None:
    """Worker coroutine that processes tasks from the queue."""
    while True:
        try:
            task_idx, config_name = task_queue.get_nowait()
        except asyncio.QueueEmpty:
            logger.info(f"Worker {worker_id}: queue empty, exiting")
            break

        try:
            if config_name in config.run_output_complete_record:
                logger.warning(f"Task {config_name} already completed, skipping")
                continue

            logger.info(f"===== Worker {worker_id} starting task {task_idx}: {config_name} =====")
            token = _current_task_idx.set(task_idx)
            try:
                async def execute_one() -> TaskOutcome:
                    # 放在闸门内创建，使每次真正放行时重读 YAML；由此可同步用户
                    # 调整后的 concurrent_num，同时不会提前创建沙箱。
                    task = OpenClawDistillationTask(config)
                    if throttle is not None:
                        try:
                            latest_ceiling = int(
                                task.global_config.run_config.concurrent_num
                            )
                            throttle.set_ceiling(latest_ceiling)
                        except (AttributeError, TypeError, ValueError):
                            pass
                    return await task.run(
                        os.path.join(config.task_input_path, config_name), task_idx
                    )

                if throttle is None:
                    await execute_one()
                else:
                    async with throttle.slot():
                        outcome = await execute_one()
                        # 在 release 唤醒等待 worker 之前先调整 limit。
                        throttle.record(
                            outcome.status,
                            outcome.error_code,
                            outcome.detail,
                        )
            finally:
                _current_task_idx.reset(token)
            logger.info(f"!!!!! Worker {worker_id} finished task {task_idx}: {config_name} !!!!!")
        except Exception as e:
            logger.error(f"Worker {worker_id} error on task {config_name}: {e}")
        finally:
            task_queue.task_done()


def _apply_include_list(config: TaskConfig) -> Optional[int]:
    """多节点流水线的下一阶段：include.jsonl 存在时只跑名单里的 config。返回名单长度（无名单为 None）。"""
    include_file = os.path.join(config.task_output_path, config.task_include_record)
    if not os.path.exists(include_file):
        return None
    with open(include_file, "r", encoding="utf-8") as f:
        include = {line.strip() for line in f if line.strip()}
    config.run_input_config_files &= include
    logger.info(f"Include list: {len(include)} configs, {len(config.run_input_config_files)} present")
    return len(include)


async def run_tasks(
    task_config: TaskConfig,
    task_start: int = 0,
    task_num: int = 10,
    concurrent_num: int = 10,
    run_failed: bool = False,
) -> None:
    """
    Run distillation tasks with specified concurrency.

    Args:
        task_config: Task configuration object.
        task_start: Starting index of tasks to run.
        task_num: Total number of tasks to run.
        concurrent_num: Number of concurrent workers.
        run_failed: If True, only run previously failed tasks.
    """
    config = task_config

    # Load completed records
    #
    # 两份文件都要读：complete.jsonl 是本实例自己跑出来的，complete.inherited.jsonl
    # 是「重跑失败」从源实例继承来的（平台建实例时写入，见 instances.py）。
    # 后者不进 complete.jsonl 是因为平台按 complete.jsonl 的**行数**算 completed_tasks，
    # 混在一起会让新实例一开始就顶着源实例的成功数（进度 212% 那种）。
    # 这里只是跳过名单，两份来源等价。
    complete_file = os.path.join(config.task_output_path, config.task_complete_record)
    inherited_file = os.path.join(
        config.task_output_path, config.task_inherited_record
    )
    for record_file in (complete_file, inherited_file):
        if not os.path.exists(record_file):
            continue
        try:
            with open(record_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        config.run_output_complete_record.add(line)
        except OSError as e:
            logger.warning(f"read {record_file} failed: {e}")
    logger.info(f"Completed records: {config.run_output_complete_record}")

    # Load or discover task files
    #
    # failed.jsonl 是「累计失败清单」，不是「本次失败清单」：每次运行开始读旧内容，
    # 运行结束再合并重写（见 _rewrite_failed_record）。曾经在这里直接 os.remove，
    # 结果停止后再启动时历史失败数凭空归零、成功率虚高。
    failed_file = os.path.join(config.task_output_path, config.task_failed_record)
    if os.path.exists(failed_file):
        try:
            with open(failed_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        config.run_previous_failed.add(line)
        except OSError as e:
            logger.warning(f"read {failed_file} failed: {e}")

    if run_failed:
        if not config.run_previous_failed:
            logger.info(f"No failed record file found ({failed_file}), exiting")
            return
        config.run_input_config_files.update(config.run_previous_failed)
        logger.info(f"Loaded {len(config.run_input_config_files)} failed tasks")
    else:
        # Download config from OBS if needed
        if config.obs_config.user_config_download_path:
            download_path = os.path.join(
                config.task_download_path,
                os.path.basename(config.obs_config.user_config_download_path),
            )
            if not os.path.exists(download_path):
                obs_src = f"{config.obs_config.traj_save_bucket}/{config.obs_config.user_config_download_path}"
                obsutil_bin = config.obs_config.s3_download_script or "obsutil"
                cmd = [obsutil_bin, "cp", obs_src, config.task_download_path, "-r", "-f"]
                await asyncio.to_thread(run_cmd_stream, cmd, timeout=config.obs_config.download_timeout)
                if os.path.exists(config.task_input_path):
                    await asyncio.to_thread(shutil.rmtree, config.task_input_path)

                logger.info(f"copy user config: {config.task_input_path}")
                await asyncio.to_thread(
                    lambda: shutil.copytree(download_path, config.task_input_path, dirs_exist_ok=True)
                )

        # Scan input directory for config files
        with os.scandir(config.task_input_path) as entries:
            for entry in entries:
                if entry.is_file():
                    config.run_input_config_files.add(entry.name)

        if os.path.exists(failed_file):
            os.remove(failed_file)

    _apply_include_list(config)

    if config.pipeline_steps and config.pipeline_resume_steps:
        steps_file = os.path.join(config.task_output_path, config.task_steps_record)
        if os.path.exists(steps_file):
            with open(steps_file, "r", encoding="utf-8") as f:
                config.pipeline_resume = compute_resume_points(f, config.pipeline_steps)
            config.pipeline_resume = {k: v for k, v in config.pipeline_resume.items()
                                      if k not in config.run_output_complete_record}
            logger.info(f"Step resume points: " + ", ".join(
                f"{k}->{config.pipeline_steps[v.start].id}" for k, v in sorted(config.pipeline_resume.items()))
                if config.pipeline_resume else "Step resume points: none")

    logger.info(
        f"Starting {task_num} tasks (offset={task_start}) with {concurrent_num} workers, "
        f"total available: {len(config.run_input_config_files)}"
    )

    # --- Per-task log splitting ---
    logs_dir = os.path.join(config.task_output_path, "logs")
    os.makedirs(logs_dir, exist_ok=True)

    fmt = logger.handlers[0].formatter if logger.handlers else None

    # main.log 只保留启动前门禁的内容：门禁由 prestart_gate.py 在 hive 拉起前
    # 直接写 main.log，hive 不再往里写主流程日志——控制台 StreamHandler 已把
    # 主流程完整落到实例 nohup.log（平台拉起时 stdout/stderr 重定向，见
    # instances.py 的 nohup.log），任务粒度内容另有 task-<idx>.log；此前
    # 三处写两份纯属重复，且大实例（4000+ 任务）的 main.log 体积可观。
    task_handler = TaskFileHandler(logs_dir)
    task_handler.setFormatter(fmt)
    logger.addHandler(task_handler)

    # 控制台 handler (StreamHandler) 也过滤掉沙箱详情, 避免 stderr 刷屏
    for h in logger.handlers:
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
            h.addFilter(DropSandboxDetailFilter())

    # Trigger ManageLogger init FIRST so it configures level/stderr/filter,
    # then append our task_handler on top. If we getLogger() before ManageLogger
    # runs, it sees existing handlers and skips all configuration.
    ec_logger = get_logger()
    ec_logger.addHandler(task_handler)
    make_logger = get_logger()
    make_logger.addHandler(task_handler)

    # Auto-pack source directory if main_code_dir is set
    if config.main_code_dir and os.path.isdir(config.main_code_dir):
        dir_basename = os.path.basename(config.main_code_dir.rstrip(os.sep))
        tar_path = os.path.join("uploads", f"{dir_basename}.tar")
        logger.info(f"Auto-packing source dir: {config.main_code_dir} -> {tar_path}")
        parent_dir = os.path.dirname(os.path.abspath(config.main_code_dir))
        await asyncio.to_thread(
            run_cmd_stream,
            ["tar", "-cf", tar_path, "-C", parent_dir, dir_basename],
            timeout=120,
        )
        if config.pipeline_steps:
            config.pipeline_steps[0].code_tar = tar_path
        config.main_code_tar = tar_path
        logger.info(f"Auto-pack complete: {tar_path}")

    # Build task queue
    task_queue = asyncio.Queue()
    sorted_configs = sorted(config.run_input_config_files)
    if task_num is None or task_num == 0:
        task_num = len(sorted_configs)
    for idx, name in enumerate(sorted_configs[task_start:task_start + task_num]):
        await task_queue.put((idx, name))

    # Run workers
    throttle: Optional[ThrottleController] = None
    run_cfg = load_yaml_config(config.run_config_file).run_config
    if _throttle_enabled(run_cfg):
        # 熔断参数由 Hive 接入层统一约束；utils/throttle.py 保持原始实现。
        # 控制器内部仍会执行 min(floor, concurrent_num)，避免小并发被反向抬高。
        throttle_run_cfg = copy.deepcopy(run_cfg)
        throttle_run_cfg.throttle["floor"] = THROTTLE_FLOOR
        throttle = build_from_config(
            concurrent_num,
            throttle_run_cfg,
            logger=logger,
            state_file=os.path.join(config.task_output_path, "_throttle.json"),
        )
        logger.warning(
            f"[throttle] enabled ceiling={concurrent_num} "
            f"floor={min(THROTTLE_FLOOR, concurrent_num)} limit={throttle.limit}"
        )
    else:
        logger.info("[throttle] disabled; using fixed concurrency")

    # 按步限流：只给配置了 max_concurrency 的步骤建信号量。全部在 hive 进程内计数，
    # 一个实例只有一个 hive 进程，不存在多进程重复计数。
    config.step_semaphores = {
        s.id: asyncio.Semaphore(s.max_concurrency)
        for s in config.pipeline_steps if s.max_concurrency
    }

    workers = [
        _worker(i, task_queue, config, throttle) for i in range(concurrent_num)
    ]
    if workers:
        await asyncio.gather(*workers)

    # 合并重写 failed.jsonl（累计语义），必须在上传前完成，否则传上去的还是旧内容
    await _rewrite_failed_record(config)

    # Upload this run's complete/failed records to OBS
    await _upload_records_to_obs(config)

    # Cleanup per-task handlers
    logger.removeHandler(task_handler)
    ec_logger.removeHandler(task_handler)
    make_logger.removeHandler(task_handler)
    task_handler.close()

    logger.info("所有任务执行完毕！")


# ============================================================================
# Compatibility
# ============================================================================

_SANDBOX_RENAMES = {
    "openclaw_local_config_file": "harness_local_config_file",
    "agent_local_config_file": "harness_local_config_file",
    "agent_remote_config_file": "harness_sandbox_config_file",
    "ai_agent_dir": "harness_dir",
}

def _compat_sandbox(cfg) -> dict:
    """Map legacy sandbox field names to current names."""
    d = dict(cfg) if not isinstance(cfg, dict) else cfg.copy()
    for old, new in _SANDBOX_RENAMES.items():
        if old in d:
            d.setdefault(new, d.pop(old))
    return d


# ============================================================================
# Main Entry Point
# ============================================================================

def main() -> None:
    """Main entry point for the distillation script."""
    parser = argparse.ArgumentParser(description="OpenClaw Distillation Task Runner")
    parser.add_argument("--config", required=True, help="Configuration file path (YAML)")
    parser.add_argument("--failed", action="store_true", help="Run only previously failed tasks")
    parser.add_argument("--model-api-key", default="", help="Model API key passed from the platform")
    args = parser.parse_args()

    config_obj = load_yaml_config(args.config)
    run_cfg = config_obj.run_config
    sandbox_keys = list(config_obj.sandbox.keys())
    sandbox_type = sandbox_keys[0] if sandbox_keys else "x86_cpu"
    sandbox_home = run_cfg.sandbox.get("home") or _sandbox_home(sandbox_type)
    harness_type = set_agent_framework(run_cfg.harness_type, sandbox_type, sandbox_home)
    print(f"  Framework: {harness_type}")

    # Isolate output/download paths by config name to avoid cross-contamination
    config_basename = Path(args.config).stem
    task_dict = OmegaConf.to_container(run_cfg.task, resolve=True)
    task_dict["task_output_path"] = os.path.join(task_dict.get("task_output_path", "outputs"), config_basename)
    task_dict["task_download_path"] = os.path.join(task_dict.get("task_download_path", "downloads"), config_basename)

    start_index = run_cfg.start_index
    total_num = run_cfg.total_num
    concurrent_num = run_cfg.concurrent_num

    print("=" * 60)
    print(f"  Config: {args.config}")
    print(f"  Failed only: {args.failed}")
    print(f"  Start index: {start_index}, Total: {total_num}, Concurrent: {concurrent_num}")
    print(f"  OBS user_config: {run_cfg.obs.user_config_download_path}")
    print(f"  OBS user_profile: {run_cfg.obs.user_profile_download_path}")
    _proxy_on = bool(run_cfg.get("proxy_enable", False))
    _proxy_supported = _code_tar_has_llm_proxy(str(task_dict.get("main_code_tar") or ""))
    if _proxy_on and not _proxy_supported:
        _proxy_desc = "requested but skipped (main_code_tar 不含 llm_proxy_lite)"
    else:
        _proxy_desc = "enabled" if _proxy_on else "disabled"
    print(f"  LLM proxy: {_proxy_desc}")
    print(f"  Output dir: {task_dict['task_output_path']}")
    print("=" * 60)

    sandbox_dict = _compat_sandbox(run_cfg.sandbox)
    sandbox_dict["home"] = sandbox_home

    task_config = TaskConfig(
        run_config_file=args.config,
        **task_dict,
        obs_config=ObsBucketConfig(**run_cfg.obs),
        sandbox_config=SandboxConfig(
            **sandbox_dict,
            sandbox_type=sandbox_type,
            harness_type=harness_type,
            image=str(config_obj.sandbox[sandbox_type].get("sandbox", {}).get("image") or ""),
        ),
        model_api_key=args.model_api_key,
        harness_md=list(run_cfg.get("harness_md") or []),
        proxy_enable=bool(run_cfg.get("proxy_enable", False)),
    )

    raw_pipeline = run_cfg.get("pipeline")
    if raw_pipeline is not None and not isinstance(raw_pipeline, (dict, list)):
        raw_pipeline = OmegaConf.to_container(raw_pipeline, resolve=True)
    try:
        task_config.pipeline_steps = parse_pipeline(
            raw_pipeline,
            default_tar=task_config.main_code_tar,
            default_python_file=task_config.main_python_file,
            sandbox_type=sandbox_type,
        )
    except PipelineConfigError as e:
        print(f"  Pipeline config invalid: {e}")
        raise SystemExit(2)
    if task_config.pipeline_steps:
        task_config.pipeline_resume_steps = bool(
            isinstance(raw_pipeline, dict) and raw_pipeline.get("resume_steps"))
        # 第一步走原有 _execute_task，它只认 main_code_tar；两者以流水线配置为准对齐。
        first = task_config.pipeline_steps[0]
        task_config.main_code_tar = first.code_tar
        task_config.main_python_file = first.main_python_file
        if first.is_restore:
            # restore 不跑 harness，也就没有模型流量；关掉网关，交接前的停网关也随之跳过。
            task_config.proxy_enable = False
            print(f"  Restore from: {first.params.get('source_traj_path')} (LLM proxy forced off)")
        print("  Pipeline: " + " -> ".join(
            f"{s.id}({s.sandbox}{', max=' + str(s.max_concurrency) if s.max_concurrency else ''}"
            f"{', input v' + str(s.extra_config_version) if s.extra_config else ''}"
            f"{', import ' + ','.join(i.name for i in s.imports) if s.imports else ''})"
            for s in task_config.pipeline_steps)
            + ("  [step resume on]" if task_config.pipeline_resume_steps else ""))

    asyncio.run(run_tasks(
        task_config=task_config,
        task_start=start_index,
        task_num=total_num,
        concurrent_num=concurrent_num,
        run_failed=args.failed,
    ))


if __name__ == "__main__":
    main()
