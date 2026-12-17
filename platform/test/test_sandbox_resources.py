# -*- coding: utf-8 -*-
"""沙箱资源解析与资源池归属测试（unittest，无 pytest 依赖）。

覆盖首页看板「当前资源使用情况」依赖的两条逻辑：
- _parse_resources() 对三种 config 形态的解析
- resource_pools.default_namespace() 的降级顺序
以及沙箱配置的 sandbox_namespace 校验（必须已在 resource_pools.yaml 登记）。

运行：cd platform && python -m unittest test.test_sandbox_resources -v
"""
import os
import sys
import tempfile
import unittest

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from api.routers import instances, resource_pools, sandbox_configs  # noqa: E402


class ParseResourcesTest(unittest.TestCase):
    """单沙箱资源解析：三种历史形态 + 兜底。"""

    def test_linux_flat(self):
        cfg = {
            "sandbox_active_key": "x86_cpu",
            "sandbox": {"x86_cpu": {"sandbox": {"resources": {
                "cpu_request": "2", "cpu_limit": "3",
                "memory_request": "6Gi", "memory_limit": "8Gi",
            }}}},
            "sandbox_namespace": "ns-linux",
        }
        self.assertEqual(instances._parse_resources(cfg), {
            "cpu_request": 2.0, "cpu_limit": 3.0,
            "memory_request": 6.0, "memory_limit": 8.0,
        })

    def test_windows_nested(self):
        cfg = {
            "sandbox_active_key": "windows",
            "sandbox": {"windows": {"sandbox": {"resources": {
                "requests": {"cpu": "16", "memory": "32Gi"},
                "limits": {"cpu": "16", "memory": "32Gi"},
            }}}},
        }
        self.assertEqual(instances._parse_resources(cfg), {
            "cpu_request": 16.0, "cpu_limit": 16.0,
            "memory_request": 32.0, "memory_limit": 32.0,
        })

    def test_legacy_env_make(self):
        cfg = {"env_make": {"args": {"resources": {
            "cpu_request": "1", "cpu_limit": "2",
            "memory_request": "5Gi", "memory_limit": "8Gi",
        }}}}
        self.assertEqual(instances._parse_resources(cfg), {
            "cpu_request": 1.0, "cpu_limit": 2.0,
            "memory_request": 5.0, "memory_limit": 8.0,
        })

    def test_empty_falls_back(self):
        self.assertEqual(instances._parse_resources({}), instances._RES_FALLBACK)

    def test_memory_units(self):
        # Gi=1024Mi、G=1000M，统一归一成 GiB
        self.assertEqual(instances._gib("1536Mi"), 1.5)
        self.assertEqual(instances._gib("1Gi"), 1.0)
        self.assertAlmostEqual(instances._gib("2G"), 1.9531, places=4)

    def test_cpu_millicores(self):
        # 后缀 m 是毫核：500m = 0.5 核。曾经 float("500m") 抛错后静默兜底成 2 核，
        # 把 0.5 核的实例按 4 倍算进看板「已用 CPU」。
        self.assertEqual(sandbox_configs.to_cores("500m"), 0.5)
        self.assertEqual(sandbox_configs.to_cores("1500m"), 1.5)
        self.assertEqual(sandbox_configs.to_cores("2"), 2.0)
        self.assertEqual(sandbox_configs.to_cores("0.5"), 0.5)
        # 解析不出来才用 default，不要和合法的 0 混淆
        self.assertEqual(sandbox_configs.to_cores("abc", 2), 2)
        self.assertEqual(sandbox_configs.to_cores(None, 2), 2)
        self.assertEqual(sandbox_configs.to_cores("0"), 0.0)

    def test_millicore_cpu_parsed_in_both_config_shapes(self):
        flat = {
            "sandbox_active_key": "x86_cpu",
            "sandbox": {"x86_cpu": {"sandbox": {"resources": {
                "cpu_request": "500m", "cpu_limit": "3",
                "memory_request": "2Gi", "memory_limit": "6Gi",
            }}}},
        }
        self.assertEqual(instances._parse_resources(flat), {
            "cpu_request": 0.5, "cpu_limit": 3.0,
            "memory_request": 2.0, "memory_limit": 6.0,
        })
        nested = {
            "sandbox_active_key": "windows",
            "sandbox": {"windows": {"sandbox": {"resources": {
                "requests": {"cpu": "500m", "memory": "2Gi"},
                "limits": {"cpu": "2", "memory": "4Gi"},
            }}}},
        }
        self.assertEqual(instances._parse_resources(nested)["cpu_request"], 0.5)

    def test_millicore_request_not_over_limit(self):
        # CPU 要按核比：按内存那套换算（m→1）会把 500m 读成 500，误判「请求 > 限制」
        self.assertLess(sandbox_configs.to_cores("500m"), sandbox_configs.to_cores("3"))


class DefaultNamespaceTest(unittest.TestCase):
    """default_namespace() 的降级顺序：default → 第一个池 → 常量。"""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._old_pools_file = resource_pools.POOLS_FILE
        self._old_default = resource_pools.DEFAULT_NAMESPACE

    def tearDown(self):
        resource_pools.POOLS_FILE = self._old_pools_file
        resource_pools.DEFAULT_NAMESPACE = self._old_default
        self._tmpdir.cleanup()

    def _write(self, content):
        path = os.path.join(self._tmpdir.name, "resource_pools.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        resource_pools.POOLS_FILE = path

    def test_explicit_default(self):
        self._write("default: pool-b\npools:\n  pool-a: {total_cpu: 1}\n  pool-b: {total_cpu: 2}\n")
        self.assertEqual(resource_pools.default_namespace(), "pool-b")

    def test_first_pool_when_default_missing(self):
        self._write("pools:\n  pool-a: {total_cpu: 1}\n  pool-b: {total_cpu: 2}\n")
        self.assertEqual(resource_pools.default_namespace(), "pool-a")

    def test_constant_when_file_missing(self):
        resource_pools.POOLS_FILE = os.path.join(self._tmpdir.name, "nope.yaml")
        self.assertEqual(resource_pools.default_namespace(), resource_pools.DEFAULT_NAMESPACE)


class NamespaceValidationTest(unittest.TestCase):
    """资源池必须已在 resource_pools.yaml 登记。"""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._old_pools_file = resource_pools.POOLS_FILE
        path = os.path.join(self._tmpdir.name, "resource_pools.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write("default: registered-pool\npools:\n  registered-pool: {total_cpu: 8}\n")
        resource_pools.POOLS_FILE = path

    def tearDown(self):
        resource_pools.POOLS_FILE = self._old_pools_file
        self._tmpdir.cleanup()

    def test_registered_passes(self):
        self.assertEqual(sandbox_configs._validate_namespace("registered-pool"), "registered-pool")

    def test_unregistered_rejected(self):
        with self.assertRaises(Exception) as ctx:
            sandbox_configs._validate_namespace("not-registered")
        self.assertIn("未在", str(ctx.exception))

    def test_empty_rejected(self):
        with self.assertRaises(Exception):
            sandbox_configs._validate_namespace("  ")

    def test_bad_syntax_rejected(self):
        for bad in ("UPPER", "-leading", "trailing-", "with space"):
            with self.assertRaises(Exception, msg=bad):
                sandbox_configs._validate_namespace(bad)


class PoolGroupsTest(unittest.TestCase):
    """按机器组派生池容量：总量 = Σ 节点数×单机值，单机沙箱数受核数压制。"""

    # 线上 omni-env-default-worker 的五个机器组
    GROUPS = [
        {"name": "group1", "nodes": 38, "cpu_per_node": 384,
         "memory_gb_per_node": 1536, "max_sandboxes_per_node": 256},
        {"name": "group2", "nodes": 30, "cpu_per_node": 384,
         "memory_gb_per_node": 1536, "max_sandboxes_per_node": 256},
        {"name": "group3", "nodes": 150, "cpu_per_node": 64,
         "memory_gb_per_node": 256, "max_sandboxes_per_node": 256},
        {"name": "group4", "nodes": 300, "cpu_per_node": 32,
         "memory_gb_per_node": 128, "max_sandboxes_per_node": 256},
        {"name": "group5", "nodes": 10, "cpu_per_node": 64,
         "memory_gb_per_node": 256, "max_sandboxes_per_node": 256},
    ]

    def test_totals(self):
        d = resource_pools.derive_groups(self.GROUPS)
        self.assertEqual(d["total_cpu"], 45952)
        self.assertEqual(d["total_memory_gb"], 183808)
        self.assertEqual(d["max_sandboxes"], 37248)
        self.assertEqual(d["frames"], 528)

    def test_single_node_sandboxes_capped_by_cpu(self):
        """声明 256 只是上限：384 核的组能用满 256，64/32 核的组被核数压住。"""
        d = resource_pools.derive_groups(self.GROUPS)
        per_node = {g["name"]: g["usable_sandboxes_per_node"] for g in d["groups"]}
        self.assertEqual(per_node, {
            "group1": 256, "group2": 256,
            "group3": 64, "group4": 32, "group5": 64,
        })

    def test_missing_cap_falls_back_to_cpu(self):
        self.assertEqual(
            resource_pools.usable_sandboxes_per_node(cpu_per_node=64,
                                                     max_sandboxes_per_node=None),
            64)

    def test_group_name_defaulted(self):
        d = resource_pools.derive_groups([{"nodes": 2, "cpu_per_node": 8}])
        self.assertEqual(d["groups"][0]["name"], "group1")

    def test_empty_groups(self):
        d = resource_pools.derive_groups([])
        self.assertEqual((d["total_cpu"], d["total_memory_gb"],
                          d["max_sandboxes"], d["frames"]), (0, 0, 0, 0))

    def test_legacy_scalar_format_still_works(self):
        """老格式没有 groups：总量照读，沙箱并发未知（0），不算「未配置」。"""
        spec = resource_pools._derive_pool({"total_cpu": 256, "total_memory_gb": 1024})
        self.assertEqual(spec["total_cpu"], 256)
        self.assertEqual(spec["total_memory_gb"], 1024)
        self.assertEqual(spec["max_sandboxes"], 0)
        self.assertTrue(spec["configured"])
        self.assertFalse(spec["grouped"])


class PoolUsageTest(unittest.TestCase):
    """pool_usage() 的池内沙箱数与 configured 标记。"""

    def test_pods_counted_per_pool(self):
        from api.services import stats as stats_service
        pools = {
            "pool-a": {"total_cpu": 100, "total_memory_gb": 200, "max_sandboxes": 50},
        }
        rows = [
            # 尾部：并发 8 但要跑完 3 个任务，只剩 1 个沙箱活着
            {"status": "running", "sandbox_namespace": "pool-a", "concurrent_num": 8,
             "cpu_request": 2, "memory_request": 6, "total_tasks": 10,
             "completed_tasks": 9},
            # 排队的不计沙箱
            {"status": "queued", "sandbox_namespace": "pool-a", "concurrent_num": 4,
             "cpu_request": 2, "memory_request": 6},
        ]
        out = {p["namespace"]: p for p in stats_service.pool_usage(rows, pools)}
        self.assertEqual(out["pool-a"]["pods"], 1)
        self.assertEqual(out["pool-a"]["max_sandboxes"], 50)
        self.assertEqual(out["pool-a"]["used_cpu"], 2)


class TestValidateS3Script(unittest.TestCase):
    """s3_uploader_script / s3_download_script 只能是可执行文件路径。

    hive.py 把该值当命令名拼接（f"{s3_download_script} cp ..."），
    写入 shell 脚本内容会在沙箱里执行失败，故保存时就拦住。
    """

    def _ok(self, value):
        self.assertEqual(sandbox_configs._validate_s3_script(value, "f"), value.strip())

    def _rejected(self, value):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as cm:
            sandbox_configs._validate_s3_script(value, "f")
        self.assertEqual(cm.exception.status_code, 400)

    def test_accepts_linux_path(self):
        self._ok("/home/ma-user/obsutil/obsutil")

    def test_accepts_windows_path_with_spaces(self):
        """Windows 路径带反斜杠、冒号、空格，都不该被当成 shell 元字符。"""
        self._ok(r"C:\Program Files\obsutil\obsutil.exe")

    def test_accepts_bare_and_relative(self):
        self._ok("obsutil")
        self._ok("./obsutil")

    def test_accepts_empty(self):
        """download 留空 = 沿用 uploader，见 _apply_summary。"""
        self.assertEqual(sandbox_configs._validate_s3_script("", "f"), "")
        self.assertEqual(sandbox_configs._validate_s3_script(None, "f"), "")

    def test_strips_surrounding_space(self):
        self.assertEqual(
            sandbox_configs._validate_s3_script("  /a/obsutil  ", "f"), "/a/obsutil"
        )

    def test_rejects_shebang(self):
        self._rejected("#!/bin/bash\necho upload")
        self._rejected("#!/bin/sh")

    def test_rejects_shell_metachars(self):
        for v in ("obsutil cp a b && rm -rf /", "echo x | obsutil", "obsutil; ls",
                  "$(whoami)", "`id`", "obsutil > /tmp/x", "a<b", "(x)"):
            with self.subTest(v=v):
                self._rejected(v)

    def test_rejects_newline_and_tab(self):
        self._rejected("line1\nline2")
        self._rejected("line1\r\nline2")
        self._rejected("a\tb")

    def test_existing_configs_still_valid(self):
        """线上既有配置必须全部通过，否则改配置时会突然保存失败。"""
        import glob
        import yaml
        checked = 0
        for path in glob.glob(os.path.join(PLATFORM_DIR, "settings", "sandbox", "*.yaml")):
            with open(path, encoding="utf-8") as fh:
                cfg = yaml.safe_load(fh) or {}
            for key in ("s3_uploader_script", "s3_download_script"):
                val = (cfg.get("s3") or {}).get(key)
                if val is None:
                    continue
                checked += 1
                with self.subTest(file=os.path.basename(path), key=key):
                    self._ok(val)
        self.assertGreater(checked, 0, "没检查到任何现有取值，用例失去意义")


class TestApplySummaryS3Validation(unittest.TestCase):
    """校验挂在 _apply_summary 上，创建与更新两条路径都要覆盖。"""

    def test_uploader_rejected(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            sandbox_configs._apply_summary(
                {}, "x86_cpu", {"s3_uploader_script": "#!/bin/bash\nfoo"}
            )

    def test_download_only_still_validated(self):
        """只填 download 时外层 if 不成立 —— 这条路径曾会绕过校验。"""
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            sandbox_configs._apply_summary(
                {}, "x86_cpu", {"s3_download_script": "#!/bin/sh\nfoo"}
            )

    def test_download_defaults_to_uploader(self):
        cfg = sandbox_configs._apply_summary(
            {}, "x86_cpu", {"s3_uploader_script": "/a/obsutil"}
        )
        self.assertEqual(cfg["s3"]["s3_uploader_script"], "/a/obsutil")
        self.assertEqual(cfg["s3"]["s3_download_script"], "/a/obsutil")

    def test_both_kept_when_given(self):
        cfg = sandbox_configs._apply_summary(
            {}, "x86_cpu",
            {"s3_uploader_script": "/a/up", "s3_download_script": "/a/down"},
        )
        self.assertEqual(cfg["s3"]["s3_download_script"], "/a/down")


class HarmonySandboxConfigTest(unittest.TestCase):
    def test_template_and_plural_ttl(self):
        self.assertEqual(
            sandbox_configs._TEMPLATES["harmony_pc_x86"],
            ("harmony_pc_x86.yaml", "harmony_pc_x86"),
        )
        cfg = {
            "sandbox": {"harmony_pc_x86": {
                "ttl_seconds": 7200, "max_ttl_seconds": 28800,
                "sandbox": {"resources": {
                    "requests": {"cpu": "6", "memory": "10Gi"},
                    "limits": {"cpu": "12", "memory": "14Gi"},
                }},
            }},
        }
        summary = sandbox_configs._extract_summary(cfg, "harmony_pc_x86")
        self.assertEqual(summary["ttl_seconds"], 28800)
        self.assertEqual(summary["cpu_request"], "6")
        sandbox_configs._apply_summary(cfg, "harmony_pc_x86", {"ttl_seconds": 36000})
        self.assertEqual(cfg["sandbox"]["harmony_pc_x86"]["max_ttl_seconds"], 36000)
        self.assertNotIn("max_ttl_second", cfg["sandbox"]["harmony_pc_x86"])


if __name__ == "__main__":
    unittest.main()
