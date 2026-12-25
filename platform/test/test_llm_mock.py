# -*- coding: utf-8 -*-
"""沙箱内 LLM mock 回归测试（DTS #226 · 从 local 构建回合的 mock_llm 能力）。

覆盖：
  1. 未配置 mock_llm_dir → _download_s3_mock / _start_llm_mock 都是空操作，
     pipeline 不多走两步（命令串与改造前一致）。
  2. 配置后下载命令逐字断言：obsutil 源 = <bucket>/mock_llm_dir，落点提升掉
     obsutil 追加的源目录名，末尾 ls 入口文件兜底。
  3. 启动命令断言：node 全路径、mock 监听 127.0.0.1:<port>、--script-dir 默认
     <root>/scripts、就绪轮询、未就绪抛 S011。
  4. 时序：_download_s3_mock 在 _download_s3_agents 之后、续跑/主脚本之前；
     _start_llm_mock 在 _upload_data_config 之后、gateway/主脚本之前。

隔离性同 test_resume_restore.py：sys.modules 桩 SDK 包，落盘走 tempfile。

运行：
  cd openclaw-hive/platform && python3 -m unittest discover -s test -p 'test_llm_mock.py' -v
"""
import asyncio
import importlib.util
import json
import logging
import os
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace

# ---------------------------------------------------------------------------
# sys.modules 桩（必须在 import hive.py 之前）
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


_stub_module("execution_client")
_stub_module("execution_client.client", __path__=[])
_stub_module("execution_client.client.client",
             ExecutionClient=type("ExecutionClient", (), {}),
             make=lambda *a, **k: None)
_stub_module("execution_client.core", __path__=[])
_stub_module("execution_client.core.error_code", ErrorCode=_StubErrorCode)
_stub_module("execution_client.core.logger",
             init_logger=lambda *a, **k: None,
             get_logger=lambda: logging.getLogger("hive_mock_test"))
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
sys.modules["hive"] = hive
_spec.loader.exec_module(hive)

_TMP = tempfile.mkdtemp(prefix="llm_mock_test_")
_CODE_STEM = "openclaw-task"


def _write_yaml_s3(path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(
            "s3:\n"
            "  bucket_name: obs://fake-bucket\n"
            "  endpoint: ''\n"
            "  s3_download_script: obsutil\n"
            "sandbox_id_prefix: mck\n"
        )


def _write_task_config(path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "system": {},
            "agents": [{"name": "main"}],
            "queries": [{"agent_name": "main", "text": "q"}],
        }, f, ensure_ascii=False)


def _make_task(**obs_kwargs) -> object:
    yaml_path = os.path.join(_TMP, "config.yaml")
    _write_yaml_s3(yaml_path)
    hive.set_agent_framework("openclaw")
    obs = hive.ObsBucketConfig(traj_save_path="trajs/jobx", **obs_kwargs)
    cfg = hive.TaskConfig(
        run_config_file=yaml_path,
        task_input_path=_TMP,
        task_output_path=os.path.join(_TMP, "outputs"),
        main_code_tar=f"uploads/{_CODE_STEM}.tar",
        obs_config=obs,
    )
    return hive.OpenClawDistillationTask(cfg)


class _CaptureClient:
    """假执行器：记录 extend 调用；可注入 stdout 以驱动就绪判定。"""

    def __init__(self, stdout: str = '{"type":"ready"}'):
        self.calls: list = []
        self.stdout = stdout

    async def extend(self, args):
        self.calls.append(args)
        return SimpleNamespace(
            code=_StubErrorCode.SUCCESS[0],
            data={"exit_code": 0, "stdout": self.stdout, "stderr": ""},
        )

    def bash_scripts(self) -> list:
        out = []
        for c in self.calls:
            cmd = c.get("command") or []
            if len(cmd) > 2:
                out.append(cmd[2])
        return out


class DisabledTests(unittest.TestCase):
    """未配置 mock_llm_dir → 完全空操作。"""

    def test_no_mock_dir_skips_both_steps(self):
        task = _make_task()
        client = _CaptureClient()
        task.execution_client = client
        asyncio.run(task._download_s3_mock())
        asyncio.run(task._start_llm_mock())
        self.assertEqual(client.calls, [])


class MockDownloadTests(unittest.TestCase):
    """下载命令逐字断言。"""

    def setUp(self):
        hive.set_agent_framework("openclaw")

    def test_download_command_verbatim(self):
        task = _make_task(mock_llm_dir="task_data/mock/0916",
                          mock_llm_script_dir="", mock_llm_port=18555)
        client = _CaptureClient()
        task.execution_client = client
        asyncio.run(task._download_s3_mock())
        self.assertEqual(len(client.calls), 1)
        bash = client.bash_scripts()[0]
        root = "/home/ma-user/workspace/llm-mock-server"
        self.assertIn("mkdir -p " + root, bash)
        self.assertIn("obsutil cp obs://fake-bucket/task_data/mock/0916/ " + root, bash)
        # 提升掉 obsutil 追加的源目录名，并 ls 入口文件
        self.assertIn("cp -a " + root + "/0916/. " + root + "/", bash)
        self.assertIn("rm -rf " + root + "/0916", bash)
        self.assertIn("ls -l " + root + "/mock_llm_server.mjs", bash)


class MockStartTests(unittest.TestCase):
    """启动命令与就绪判定。"""

    def setUp(self):
        hive.set_agent_framework("openclaw")

    def test_start_command_verbatim(self):
        task = _make_task(mock_llm_dir="task_data/mock/0916")
        client = _CaptureClient(stdout='{"type":"ready","baseURL":"x"}')
        task.execution_client = client
        asyncio.run(task._start_llm_mock())
        bash = client.bash_scripts()[0]
        root = "/home/ma-user/workspace/llm-mock-server"
        self.assertIn("/usr/local/node24/bin/node " + root + "/mock_llm_server.mjs", bash)
        self.assertIn("--host 127.0.0.1 --port 18555", bash)
        self.assertIn("--script-dir " + root + "/scripts", bash)
        self.assertIn('grep -q \'"type":"ready"\'', bash)

    def test_custom_script_dir_and_port(self):
        task = _make_task(mock_llm_dir="task_data/mock/0916",
                          mock_llm_script_dir="/home/ma-user/scripts", mock_llm_port=18600)
        client = _CaptureClient()
        task.execution_client = client
        asyncio.run(task._start_llm_mock())
        bash = client.bash_scripts()[0]
        self.assertIn("--script-dir /home/ma-user/scripts", bash)
        self.assertIn("--port 18600", bash)

    def test_not_ready_raises_s011(self):
        task = _make_task(mock_llm_dir="task_data/mock/0916")
        client = _CaptureClient(stdout="not ready yet")
        task.execution_client = client
        with self.assertRaises(hive.HiveError) as ctx:
            asyncio.run(task._start_llm_mock())
        self.assertEqual(ctx.exception.code, "S011")


class PipelineOrderTests(unittest.TestCase):
    """时序：下载在 agents 之后；启动在 upload_data_config 之后。"""

    def _record_order(self, with_mock: bool) -> list:
        task = _make_task(mock_llm_dir="task_data/mock/0916" if with_mock else "")
        _write_task_config(os.path.join(_TMP, "t1.json"))
        order: list = []

        def _rec(name):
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
        task._start_llm_mock = _rec("llm_mock")
        task._setup_llm_proxy = _rec("proxy")
        task._start_openclaw_gateway = _rec("gateway")
        task._run_main_script = _rec("main")
        asyncio.run(task._execute_task(os.path.join(_TMP, "t1.json"), 0))
        return order

    def test_mock_steps_at_expected_points(self):
        order = self._record_order(with_mock=True)
        self.assertIn("mock_dl", order)
        self.assertIn("llm_mock", order)
        self.assertGreater(order.index("mock_dl"), order.index("agents_dl"))
        self.assertLess(order.index("mock_dl"), order.index("data_cfg"))
        self.assertGreater(order.index("llm_mock"), order.index("data_cfg"))
        self.assertLess(order.index("llm_mock"), order.index("gateway"))
        self.assertLess(order.index("llm_mock"), order.index("main"))

    def test_steps_skipped_without_mock(self):
        # 未配置时方法本身早返回，但 pipeline 仍会调用；验证调用存在但不产生命令由
        # DisabledTests 覆盖。这里只保证顺序表与配置 mock 时差异在 mock 步。
        order = self._record_order(with_mock=False)
        self.assertIn("mock_dl", order)   # pipeline 仍调用（方法内部早返回）


if __name__ == "__main__":
    unittest.main()