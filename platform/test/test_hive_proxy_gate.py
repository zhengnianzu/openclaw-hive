"""本地网关默认开启后的能力闸门（hive.py）测试。

proxy_enable 已从「默认关闭」改为「默认开启」，但 llm_proxy_lite 只随部分
main_code_tar 分发（历史 openclaw-task 版本、DSH 分支都没有）。若不做闸门，
hive 会把模型 base_url 改写到 127.0.0.1:5001 再启动一个不存在的模块，
每个任务都以 C005 失败。这里锁住两条行为：

  1. _code_tar_has_llm_proxy 能正确识别 tar 里有没有 llm_proxy_lite/app.py
  2. _proxy_active：开关关闭 → False；开关打开但 tar 不支持 → False（且只告警一次）
"""
import io
import os
import sys
import tarfile
import tempfile
import types
import unittest

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HIVE_ROOT = os.path.dirname(PLATFORM_DIR)
for p in (HIVE_ROOT, PLATFORM_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    import hive  # noqa: E402
except Exception as exc:  # pragma: no cover - 依赖缺失时整体跳过
    hive = None
    IMPORT_ERROR = exc
else:
    IMPORT_ERROR = None


def _make_tar(with_proxy: bool) -> str:
    """造一个最小 tar：带/不带 llm_proxy_lite/app.py。"""
    fd, path = tempfile.mkstemp(suffix=".tar")
    os.close(fd)
    with tarfile.open(path, "w") as tf:
        for name in ("openclaw-task/README.md", "openclaw-task/src/entry.py"):
            data = b"x"
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        if with_proxy:
            data = b"print('proxy')\n"
            info = tarfile.TarInfo("openclaw-task/llm_proxy_lite/app.py")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


@unittest.skipIf(hive is None, f"hive 不可导入: {IMPORT_ERROR}")
class CodeTarProxyDetectionTest(unittest.TestCase):
    def setUp(self):
        self.paths = []
        # 清缓存，避免跨用例污染（同一个 tar 路径会被缓存）
        hive._PROXY_TAR_CACHE.clear()

    def tearDown(self):
        for p in self.paths:
            try:
                os.unlink(p)
            except OSError:
                pass
        hive._PROXY_TAR_CACHE.clear()

    def test_detects_module_present(self):
        p = _make_tar(with_proxy=True)
        self.paths.append(p)
        self.assertTrue(hive._code_tar_has_llm_proxy(p))

    def test_detects_module_absent(self):
        p = _make_tar(with_proxy=False)
        self.paths.append(p)
        self.assertFalse(hive._code_tar_has_llm_proxy(p))

    def test_missing_or_broken_tar_is_false(self):
        self.assertFalse(hive._code_tar_has_llm_proxy("/nonexistent.tar"))
        self.assertFalse(hive._code_tar_has_llm_proxy(""))
        fd, path = tempfile.mkstemp(suffix=".tar")
        os.write(fd, b"not a tar")
        os.close(fd)
        self.paths.append(path)
        self.assertFalse(hive._code_tar_has_llm_proxy(path))

    def test_result_is_cached(self):
        p = _make_tar(with_proxy=True)
        self.paths.append(p)
        hive._code_tar_has_llm_proxy(p)
        self.assertIn(p, hive._PROXY_TAR_CACHE)


@unittest.skipIf(hive is None, f"hive 不可导入: {IMPORT_ERROR}")
class ProxyActiveGateTest(unittest.TestCase):
    """_proxy_active 是纯判定，可用假 self 直接调（不跑沙箱）。"""

    def setUp(self):
        hive._PROXY_TAR_CACHE.clear()
        self.tar_with = _make_tar(with_proxy=True)
        self.tar_without = _make_tar(with_proxy=False)

    def tearDown(self):
        for p in (self.tar_with, self.tar_without):
            try:
                os.unlink(p)
            except OSError:
                pass
        hive._PROXY_TAR_CACHE.clear()

    def _fake_self(self, tar_path, enabled=True):
        logs = []

        class _Logger:
            def warning(self, msg):
                logs.append(msg)

        return types.SimpleNamespace(
            config=types.SimpleNamespace(proxy_enable=enabled, main_code_tar=tar_path),
            logger=_Logger(),
            _proxy_warned=False,
        ), logs

    def test_disabled_switch_wins(self):
        fake, logs = self._fake_self(self.tar_with, enabled=False)
        self.assertFalse(hive.OpenClawDistillationTask._proxy_active(fake))
        self.assertEqual(logs, [])

    def test_enabled_and_supported(self):
        fake, logs = self._fake_self(self.tar_with, enabled=True)
        self.assertTrue(hive.OpenClawDistillationTask._proxy_active(fake))
        self.assertEqual(logs, [])

    def test_enabled_but_tar_lacks_module_skips(self):
        fake, logs = self._fake_self(self.tar_without, enabled=True)
        self.assertFalse(hive.OpenClawDistillationTask._proxy_active(fake))
        self.assertEqual(len(logs), 1)
        self.assertIn("llm_proxy_lite", logs[0])

    def test_warning_only_once(self):
        fake, logs = self._fake_self(self.tar_without, enabled=True)
        for _ in range(5):
            self.assertFalse(hive.OpenClawDistillationTask._proxy_active(fake))
        self.assertEqual(len(logs), 1)


if __name__ == "__main__":
    unittest.main()
