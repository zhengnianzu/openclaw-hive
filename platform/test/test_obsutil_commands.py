# -*- coding: utf-8 -*-
"""obsutil 命令构造回归测试（DTS #226 升级引入的重复定义回归，unittest）。

缺陷：升级 znz/main 时把上游 `get_obsutil_downloader_command(... *, incremental, jobs)`
与本仓带 `-e` endpoint 的同名实现各留了一份；后一份覆盖前一份，技能下载调用
`incremental=True` 直接抛 TypeError，OBS 技能一律拉不下来（S005）。

覆盖：
  1. 模块级只有唯一定义（防止再次出现同名覆盖）
  2. incremental / jobs 参数生效（-u、-j=N）
  3. 不传新参数时命令与升级前一致（-r -f，无 -u/-j）
  4. endpoint 非空才拼 -e（沙箱内 obsutil 需要显式 region）

运行：
  cd openclaw-hive/platform && python3 -m unittest discover -s test -p 'test_obsutil_commands.py' -v
"""
import ast
import importlib.util
import logging
import os
import sys
import types
import unittest
from types import SimpleNamespace

# execution_client.* / env_sdk 桩（与 test_resume_restore / test_hive_resume 同一套）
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


_stub_module("execution_client", __path__=[])
_stub_module("execution_client.client", __path__=[])
_stub_module("execution_client.client.client",
             ExecutionClient=type("ExecutionClient", (), {}),
             make=lambda *a, **k: None)
_stub_module("execution_client.core", __path__=[])
_stub_module("execution_client.core.error_code", ErrorCode=_StubErrorCode)
_stub_module("execution_client.core.logger",
             init_logger=lambda *a, **k: None,
             get_logger=lambda: logging.getLogger("hive_obsutil_test"))
_stub_module("execution_client.core.utils", generate_random_port=lambda: 30000)
_stub_module("execution_client.models", __path__=[])
_stub_module("execution_client.models.request",
             EnvMakeRequest=_StubRequest,
             ExtendExecCommand=_StubRequest,
             ExtendUploadFile=_StubRequest)
_stub_module("execution_client.models.response", Result=type("Result", (), {}))
_stub_module("env_sdk", __path__=[])
_stub_module("env_sdk.compat", __path__=[])
_stub_module("env_sdk.compat.legacy_adapter",
             build_make_config=lambda *_a, **_k: SimpleNamespace(env_make=SimpleNamespace()))

if _HIVE_ROOT not in sys.path:
    sys.path.insert(0, _HIVE_ROOT)

_spec = importlib.util.spec_from_file_location("hive", os.path.join(_HIVE_ROOT, "hive.py"))
hive = importlib.util.module_from_spec(_spec)
sys.modules["hive"] = hive
_spec.loader.exec_module(hive)


def _s3(endpoint: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        s3_download_script="/home/ma-user/obsutil/obsutil",
        bucket_name="obs://bucket",
        endpoint=endpoint,
        get=lambda k, d=None: getattr(SimpleNamespace(endpoint=endpoint), k, d),
    )


class UniqueDefinitionTests(unittest.TestCase):
    def test_downloader_defined_once(self):
        """同名函数只能有一处定义（后定义会静默覆盖前定义）。"""
        with open(os.path.join(_HIVE_ROOT, "hive.py"), encoding="utf-8") as f:
            src = f.read()
        names = [n.name for n in ast.parse(src).body if isinstance(n, ast.FunctionDef)]
        for fn in ("get_obsutil_downloader_command", "get_obsutil_uploader_command"):
            self.assertEqual(names.count(fn), 1, f"{fn} 定义了 {names.count(fn)} 次")


class CommandArgsTests(unittest.TestCase):
    BASE = ("/home/ma-user/obsutil/obsutil cp obs://bucket/prefix dest "
            "-r -f")

    def test_incremental_and_jobs(self):
        cmd = hive.get_obsutil_downloader_command(
            _s3(), "dest", "prefix", incremental=True, jobs=2)
        self.assertEqual(cmd, self.BASE + " -u -j=2")

    def test_no_extra_flags_unchanged(self):
        cmd = hive.get_obsutil_downloader_command(_s3(), "dest", "prefix")
        self.assertEqual(cmd, self.BASE)

    def test_only_incremental(self):
        cmd = hive.get_obsutil_downloader_command(_s3(), "dest", "prefix", incremental=True)
        self.assertEqual(cmd, self.BASE + " -u")

    def test_only_jobs(self):
        cmd = hive.get_obsutil_downloader_command(_s3(), "dest", "prefix", jobs=4)
        self.assertEqual(cmd, self.BASE + " -j=4")


class EndpointTests(unittest.TestCase):
    def test_endpoint_appended_when_set(self):
        cmd = hive.get_obsutil_downloader_command(
            _s3(endpoint="https://obs.example"), "dest", "prefix")
        self.assertIn("-e=https://obs.example", cmd)

    def test_endpoint_omitted_when_empty(self):
        self.assertNotIn("-e=", hive.get_obsutil_downloader_command(_s3(), "dest", "prefix"))

    def test_uploader_honours_script_and_bucket(self):
        cmd = hive.get_obsutil_uploader_command(_s3(), "/tmp/x", "prefix")
        self.assertTrue(cmd.startswith(
            "/home/ma-user/obsutil/obsutil cp /tmp/x obs://bucket/prefix -r -f"))


if __name__ == "__main__":
    unittest.main()