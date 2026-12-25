# -*- coding: utf-8 -*-
"""hive.py OBS 状态回灌回归测试（TKT-0227 · AC3，unittest，无 pytest 依赖）。

覆盖 build_restore_commands / _restore_state_from_obs / _upload_resume_snapshot：
  1. openclaw 布局回灌命令逐字断言：OBS 源 → 沙箱目标映射（agents → ~/.openclaw、
     workspace-<n> → workspace_base 父目录），含 Singleton 三件套 exclude
  2. hermes 布局：upload_paths 含 * → 一条 profiles 命令恢复全部 agent
  3. 回灌时序：_restore_state_from_obs / _upload_resume_snapshot 发生在 gateway 启动
     与 _run_main_script 之前（mock 步序记录）；非续跑任务不多走这两步（AC7）
  4. 回灌目标集 ∩ 下载/配置步产物集 = ∅（无覆盖式解压顺序错误）
  5. 回灌 best-effort：单条 cp 失败 warning 继续，不中止任务
  6. 快照上传：session_name 取自快照 JSON（缺省 main），目标 = harness 逐轮覆盖写的
     同一路径，上传成功后 resume_traj 切换为沙箱内绝对路径

隔离性（设计 §六-测试风格 / test_env_variant §2.6 先例）：本机缺 execution_client /
env_sdk，import hive.py 前以 sys.modules 桩两个 SDK 包；全部落盘走 tempfile。

运行：
  cd openclaw-hive/platform && python3 -m unittest discover -s test -p 'test_resume_restore.py' -v
"""
import asyncio
import importlib.util
import json
import logging
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

# ---------------------------------------------------------------------------
# sys.modules 桩：execution_client.* / env_sdk.compat.legacy_adapter（必须在
# import hive.py 之前装好；platform venv 有 aiofiles/omegaconf 即可）
# ---------------------------------------------------------------------------

_HIVE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class _StubRequest:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def to_dict(self):
        return dict(self.__dict__)


class _StubErrorCode:
    SUCCESS = (0,)


def _stub_module(name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


# 每一级都注册，避免 from a.b.c import d 触发真实包查找
_pkg = _stub_module("execution_client")
_pkg = _stub_module("execution_client.client", __path__=[])
_stub_module("execution_client.client.client",
             ExecutionClient=type("ExecutionClient", (), {}),
             make=lambda *a, **k: None)
_stub_module("execution_client.core", __path__=[])
_stub_module("execution_client.core.error_code", ErrorCode=_StubErrorCode)
_stub_module("execution_client.core.logger",
             init_logger=lambda *a, **k: None,
             get_logger=lambda: logging.getLogger("hive_resume_test"))
_stub_module("execution_client.core.utils", generate_random_port=lambda: 30000)
_stub_module("execution_client.models", __path__=[])
_stub_module("execution_client.models.request",
             EnvMakeRequest=_StubRequest,
             ExtendExecCommand=_StubRequest,
             ExtendUploadFile=_StubRequest)
_stub_module("execution_client.models.response", Result=type("Result", (), {}))


def _fake_build_make_config(_flavor, config=None):
    return SimpleNamespace(env_make=SimpleNamespace())


_stub_module("env_sdk", __path__=[])
_stub_module("env_sdk.compat", __path__=[])
_stub_module("env_sdk.compat.legacy_adapter", build_make_config=_fake_build_make_config)

if _HIVE_ROOT not in sys.path:
    sys.path.insert(0, _HIVE_ROOT)

_spec = importlib.util.spec_from_file_location("hive", os.path.join(_HIVE_ROOT, "hive.py"))
hive = importlib.util.module_from_spec(_spec)
sys.modules["hive"] = hive   # dataclass 解析 string 注解时按 __module__ 回查 sys.modules
_spec.loader.exec_module(hive)

_TMP = tempfile.mkdtemp(prefix="resume_restore_test_")

# 既有产物集（下载/配置步，设计 §5.3 覆盖顺序安全证明的右侧集合）
_CODE_STEM = "openclaw-task"
_DOWNLOAD_PRODUCTS = [
    "/home/ma-user/workspace/" + _CODE_STEM,
    "/home/ma-user/.openclaw/openclaw.json",          # harness_sandbox_config_file
    "/home/ma-user/workspace/config",                 # data_config_path
    "/home/ma-user/workspace/llm-mock-server",
]


def _write_yaml_s3(path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(
            "s3:\n"
            "  bucket_name: obs://fake-bucket\n"
            "  endpoint: ''\n"
            "  s3_download_script: obsutil\n"
            "sandbox_id_prefix: rst\n"
        )


def _write_task_config(path: str, agent_names=("assistant1",)) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "system": {},
            "agents": [{"name": n} for n in agent_names],
            "queries": [{"agent_name": agent_names[0], "text": "q"}],
        }, f, ensure_ascii=False)


def _make_task(framework: str = "openclaw", **task_kwargs) -> object:
    yaml_path = os.path.join(_TMP, "config.yaml")
    _write_yaml_s3(yaml_path)
    hive.set_agent_framework(framework)
    obs = hive.ObsBucketConfig(traj_save_path="trajs/jobx")
    cfg = hive.TaskConfig(
        run_config_file=yaml_path,
        task_input_path=_TMP,
        task_output_path=os.path.join(_TMP, "outputs"),
        main_code_tar=f"uploads/{_CODE_STEM}.tar",
        obs_config=obs,
        **task_kwargs,
    )
    return hive.OpenClawDistillationTask(cfg)


class _CaptureClient:
    """假执行器：记录全部 extend 调用并返回成功。"""

    def __init__(self, fail_cmds: set | None = None):
        self.calls: list = []
        self.fail_cmds = fail_cmds or set()

    async def extend(self, args):
        self.calls.append(args)
        req = _StubRequest(**args)
        cmd = getattr(req, "command", [])
        # ["-c", bash] 形如 ["/bin/bash", "-c", <script>] → 脚本在下标 2
        bash = cmd[2] if len(cmd) > 2 else ""
        failed = any(marker in bash for marker in self.fail_cmds)
        return SimpleNamespace(
            code=1 if failed else _StubErrorCode.SUCCESS[0],
            data={"exit_code": 1 if failed else 0, "stdout": "", "stderr": "boom"},
        )


_SINGLETON = " -exclude=SingletonCookie -exclude=SingletonLock -exclude=SingletonSocket"


class RestoreCommandTests(unittest.TestCase):
    """回灌命令逐字断言（OBS 源 → 沙箱目标映射，AC3）。"""

    def setUp(self):
        self.task = _make_task("openclaw")
        hive.set_agent_framework("openclaw")

    def test_openclaw_layout_verbatim(self):
        cmds = hive.build_restore_commands(
            self.task.client_config.s3,
            traj_save_path="trajs/jobx",
            config_stem="00001_taskq1",
            framework="openclaw",
            upload_paths=["/home/ma-user/.openclaw/agents"],
            per_agent_workspaces=["/home/ma-user/.openclaw/workspace-assistant1"],
        )
        self.assertEqual(cmds, [
            "obsutil cp obs://fake-bucket/trajs/jobx/00001_taskq1/agents "
            "/home/ma-user/.openclaw -r -f" + _SINGLETON,
            "obsutil cp obs://fake-bucket/trajs/jobx/00001_taskq1/workspace-assistant1 "
            "/home/ma-user/.openclaw -r -f" + _SINGLETON,
        ])

    def test_hermes_layout_single_profiles_command(self):
        cmds = hive.build_restore_commands(
            self.task.client_config.s3,
            traj_save_path="trajs/jobx",
            config_stem="00001_taskq1",
            framework="hermes",
            upload_paths=["/home/ma-user/.hermes/profiles/*/sessions",
                          "/home/ma-user/.hermes/profiles/*/logs",
                          "/home/ma-user/.hermes/profiles/*/workspace"],
            per_agent_workspaces=[],
        )
        # 一条命令恢复全部 agent 的 sessions/logs/workspace（落地 .hermes/profiles/<n>/…）
        self.assertEqual(cmds, [
            "obsutil cp obs://fake-bucket/trajs/jobx/00001_taskq1/profiles "
            "/home/ma-user/.hermes -r -f" + _SINGLETON,
        ])

    def test_dsh_layout_restores_logs_tree(self):
        """DSH：logs 整棵回灌到 <workspace>/<code_stem>，session JSONL 才能续上（2026-11-27）。"""
        cmds = hive.build_restore_commands(
            self.task.client_config.s3,
            traj_save_path="trajs/jobx",
            config_stem="00001_taskq1",
            framework="dsh",
            upload_paths=[],
            per_agent_workspaces=["/home/ma-user/.dsh/workspace-assistant1"],
            code_stem="openclaw-task",
            sandbox_workspace="/home/ma-user/workspace",
        )
        self.assertEqual(cmds, [
            "obsutil cp obs://fake-bucket/trajs/jobx/00001_taskq1/logs "
            "/home/ma-user/workspace/openclaw-task -r -f" + _SINGLETON,
            "obsutil cp obs://fake-bucket/trajs/jobx/00001_taskq1/workspace-assistant1 "
            "/home/ma-user/.dsh -r -f" + _SINGLETON,
        ])

    def test_restore_targets_disjoint_from_download_products(self):
        """回灌目标集 ∩ 下载/配置步产物集 = ∅（AC3 覆盖顺序安全证明）。

        对比粒度 = 回灌落地子树（cp dest 追加 obs key basename 后的实际落点），
        而非 cp dest 父目录本身（harness_dir 下还并存 harness 配置文件等产物）。
        """
        cmds = hive.build_restore_commands(
            self.task.client_config.s3,
            traj_save_path="trajs/jobx",
            config_stem="t1",
            framework="openclaw",
            upload_paths=["/home/ma-user/.openclaw/agents"],
            per_agent_workspaces=["/home/ma-user/.openclaw/workspace-assistant1"],
        )
        # 每条命令的落地子树: {dest}/{源 basename}
        landing = []
        for c in cmds:
            head = c.split(" -r -f")[0].split()
            src_basename = head[2].rstrip("/").split("/")[-1]
            landing.append(f"{head[3]}/{src_basename}")
        for target in landing:
            for product in _DOWNLOAD_PRODUCTS:
                self.assertFalse(
                    target.startswith(product + "/") or product.startswith(target + "/")
                    or target == product,
                    f"回灌落地子树 {target} 与下载步产物 {product} 路径相交",
                )

    def test_sandbox_restore_issues_expected_commands(self):
        """_restore_state_from_obs 在沙箱内逐条执行 build_restore_commands 产物。"""
        config_file = os.path.join(_TMP, "t1.json")
        _write_task_config(config_file)
        client = _CaptureClient()
        task = _make_task("openclaw")
        task.execution_client = client
        task.resume_traj = os.path.join(_TMP, "snap.json")
        asyncio.run(task._restore_state_from_obs(config_file))
        bash_cmds = [c["command"][2] for c in client.calls if c.get("command")]
        self.assertTrue(any("/agents /home/ma-user/.openclaw -r -f" in c for c in bash_cmds))
        self.assertTrue(all(_SINGLETON in c for c in bash_cmds))

    def test_restore_best_effort_continues_on_failure(self):
        """单条 cp 失败 → warning 继续，全部路径尝试完，不抛异常（AC3 best-effort）。"""
        config_file = os.path.join(_TMP, "t1.json")
        _write_task_config(config_file)
        client = _CaptureClient(fail_cmds={"/agents"})   # 第一条（agents）失败
        task = _make_task("openclaw")
        task.execution_client = client
        task.resume_traj = os.path.join(_TMP, "snap.json")
        asyncio.run(task._restore_state_from_obs(config_file))   # 不应 raise
        bash_cmds = [c["command"][2] for c in client.calls if c.get("command")]
        self.assertEqual(len(bash_cmds), 2)   # 失败后仍尝试 workspace 路径


class ExecuteOrderTests(unittest.TestCase):
    """回灌/快照步时序：在 gateway 与主脚本之前；非续跑不多走两步（AC3/AC7）。"""

    def _record_order(self, resume: bool) -> list:
        task = _make_task("openclaw")
        if resume:
            task.resume_traj = os.path.join(_TMP, "snap.json")
            task.resume_run_id = "R1"
        config_file = os.path.join(_TMP, "t1.json")
        _write_task_config(config_file)

        order: list = []

        def _rec(name, coro=False):
            async def f(*a, **k):
                order.append(name)
            return f

        task._setup_linux_obsutil = _rec("obsutil")
        task._upload_and_extract_code = _rec("code")
        task._download_s3_skills = _rec("skills")
        task._download_s3_user_profile = _rec("profile")
        task._upload_harness_md = _rec("harness_md")
        task._download_s3_agents = _rec("agents_dl")
        task._download_s3_mock = _rec("mock_dl")
        task._restore_state_from_obs = _rec("restore")
        task._upload_resume_snapshot = _rec("snapshot")
        task._upload_data_config = _rec("data_cfg")
        task._upload_user_proxy_model_config = _rec("proxy_cfg")
        task._start_llm_mock = _rec("llm_mock")
        task._start_openclaw_gateway = _rec("gateway")
        task._run_main_script = _rec("main")
        asyncio.run(task._execute_task(config_file, 0))
        return order

    def test_resume_steps_before_gateway_and_main(self):
        order = self._record_order(resume=True)
        self.assertIn("restore", order)
        self.assertIn("snapshot", order)
        self.assertLess(order.index("restore"), order.index("gateway"))
        self.assertLess(order.index("restore"), order.index("main"))
        self.assertLess(order.index("snapshot"), order.index("gateway"))
        self.assertLess(order.index("snapshot"), order.index("main"))
        # 插入点 = _download_s3_agents 之后（上游新版已无独立 mock_download 步骤）
        self.assertGreater(order.index("restore"), order.index("agents_dl"))

    def test_non_resume_task_skips_restore_steps(self):
        order = self._record_order(resume=False)
        self.assertNotIn("restore", order)
        self.assertNotIn("snapshot", order)


class SnapshotUploadTests(unittest.TestCase):
    """_upload_resume_snapshot：session_name 取自快照 / 目标路径 / resume_traj 切换。"""

    def _run_upload(self, snapshot: dict) -> tuple:
        snap_path = os.path.join(_TMP, "snap_up.json")
        with open(snap_path, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False)
        task = _make_task("openclaw")
        client = _CaptureClient()
        task.execution_client = client
        task.resume_traj = snap_path
        task.resume_run_id = "20261112_103012_ab12cd"
        task.resume_turn = 5
        config_file = os.path.join(_TMP, "t1.json")
        _write_task_config(config_file)
        asyncio.run(task._upload_resume_snapshot(config_file))
        uploads = [c for c in client.calls if "upload_path" in c]
        return task, uploads

    def test_target_path_and_traj_switch(self):
        task, uploads = self._run_upload({"session_name": "sess9", "turns": [{"turn": 1}]})
        self.assertEqual(len(uploads), 1)
        expected_remote = os.path.join(
            "/home/ma-user/workspace", _CODE_STEM,
            "logs", "trajectories", "20261112_103012_ab12cd", "sess9.json",
        )
        self.assertEqual(uploads[0]["remote_path"], expected_remote)
        self.assertEqual(uploads[0]["upload_path"], os.path.join(_TMP, "snap_up.json"))
        # resume_traj 已切换为沙箱内绝对路径（_run_main_script 拼接值）
        self.assertEqual(task.resume_traj, expected_remote)

    def test_session_name_missing_falls_back_main(self):
        task, uploads = self._run_upload({"turns": [{"turn": 1}]})
        self.assertTrue(uploads[0]["remote_path"].endswith("/main.json"))


def setUpModule():
    os.makedirs(_TMP, exist_ok=True)


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
