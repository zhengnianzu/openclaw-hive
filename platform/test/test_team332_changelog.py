# -*- coding: utf-8 -*-
"""HIVE 版本号系统与「版本更新日志」页面后端测试（unittest，无 pytest 依赖）。

覆盖：
  - registry 不变量（SemVer / 倒序 / 分类合法 / 最新版本等于 CURRENT_APP_VERSION）
  - format_version_tag / compare_semver 与 Team Hub 同语义
  - GET /api/changelog / GET /api/changelog/version 鉴权（未登录 401）、响应结构与
    `app_version` 注入 `/api/health`

运行：cd platform && python -m unittest test.test_team332_changelog -v
"""
import os
import sys
import unittest

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from api.core.security import get_current_user  # noqa: E402
from api.routers import changelog  # noqa: E402
from api.services import changelog as changelog_service  # noqa: E402

_USER = {"id": 1, "username": "alice", "role": "operator", "is_active": 1}


def _build_client(authenticated: bool):
    app = FastAPI()
    app.include_router(changelog.router)
    if authenticated:
        app.dependency_overrides[get_current_user] = lambda: _USER
    return TestClient(app)


class ChangelogRegistryTest(unittest.TestCase):
    def test_registry_invariants_pass(self):
        self.assertEqual(changelog_service.validate_registry(), [])

    def test_current_version_is_semver_and_matches_first_release(self):
        self.assertTrue(
            changelog_service.SEMVER_PATTERN.match(changelog_service.CURRENT_APP_VERSION)
        )
        first = changelog_service.APP_RELEASES[0]
        self.assertEqual(first["version"], changelog_service.CURRENT_APP_VERSION)
        self.assertEqual(first["date"], changelog_service.CURRENT_RELEASE_DATE)

    def test_releases_are_reverse_chronological(self):
        versions = [r["version"] for r in changelog_service.APP_RELEASES]
        parsed = [changelog_service._parse_semver(v) for v in versions]
        self.assertTrue(all(p is not None for p in parsed))
        for newer, older in zip(parsed, parsed[1:]):
            self.assertGreaterEqual(newer, older)

    def test_every_entry_has_valid_category(self):
        for release in changelog_service.APP_RELEASES:
            self.assertTrue(release["entries"])
            for entry in release["entries"]:
                self.assertIn(entry["category"], changelog_service.CHANGELOG_CATEGORIES)
                self.assertTrue(entry["title"].strip())

    def test_validate_registry_detects_broken_snapshot(self):
        import copy

        broken = copy.deepcopy(changelog_service.APP_RELEASES)
        broken[0]["version"] = "not-a-semver"
        broken[0]["entries"] = [dict(broken[0]["entries"][0], category="unknown")]
        orig = changelog_service.APP_RELEASES
        try:
            changelog_service.APP_RELEASES = broken
            errors = changelog_service.validate_registry()
            self.assertTrue(any("SemVer" in e for e in errors))
            self.assertTrue(any("category 非法" in e for e in errors))
            self.assertTrue(any("CURRENT_APP_VERSION" in e for e in errors))
        finally:
            changelog_service.APP_RELEASES = orig

    def test_validate_registry_detects_out_of_order(self):
        import copy

        broken = copy.deepcopy(changelog_service.APP_RELEASES)
        broken.reverse()
        orig = changelog_service.APP_RELEASES
        try:
            changelog_service.APP_RELEASES = broken
            errors = changelog_service.validate_registry()
            self.assertTrue(any("倒序" in e for e in errors))
        finally:
            changelog_service.APP_RELEASES = orig


class SemverHelpersTest(unittest.TestCase):
    def test_format_version_tag(self):
        self.assertEqual(changelog_service.format_version_tag("1.2.3"), "v1.2.3")
        self.assertEqual(changelog_service.format_version_tag("v1.2.3"), "v1.2.3")
        self.assertEqual(changelog_service.format_version_tag("V1.2.3"), "v1.2.3")
        self.assertEqual(changelog_service.format_version_tag("  "), "v0.0.0")

    def test_compare_semver(self):
        c = changelog_service.compare_semver
        self.assertEqual(c("1.0.0", "1.0.0"), 0)
        self.assertEqual(c("1.0.0", "1.0.1"), -1)
        self.assertEqual(c("2.0.0", "1.9.9"), 1)
        self.assertEqual(c("v0.9.0", "0.10.0"), -1)
        self.assertEqual(c("1.0.0-rc1", "1.0.0"), 0)
        self.assertIsNone(c("bad", "1.0.0"))
        self.assertIsNone(c("1.0.0", "1.0"))


class ChangelogApiTest(unittest.TestCase):
    def test_changelog_requires_auth(self):
        client = _build_client(authenticated=False)
        # 无 Authorization 头 / Cookie，get_current_user 真实实现应抛 401
        resp = client.get("/api/changelog")
        self.assertEqual(resp.status_code, 401)
        resp = client.get("/api/changelog/version")
        self.assertEqual(resp.status_code, 401)

    def test_changelog_returns_current_and_releases(self):
        client = _build_client(authenticated=True)
        resp = client.get("/api/changelog")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["version"], changelog_service.CURRENT_APP_VERSION)
        self.assertEqual(data["version_tag"], f"v{changelog_service.CURRENT_APP_VERSION}")
        self.assertEqual(data["released_at"], changelog_service.CURRENT_RELEASE_DATE)
        self.assertEqual(data["categories"], list(changelog_service.CHANGELOG_CATEGORIES))
        self.assertEqual(len(data["releases"]), len(changelog_service.APP_RELEASES))
        self.assertEqual(data["releases"][0]["version"], data["version"])

    def test_changelog_version_lightweight_payload(self):
        client = _build_client(authenticated=True)
        resp = client.get("/api/changelog/version")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(set(data), {"version", "version_tag", "released_at"})
        self.assertEqual(data["version"], changelog_service.CURRENT_APP_VERSION)

    def test_get_version_info_returns_copies(self):
        info = changelog_service.get_version_info()
        info["releases"][0]["version"] = "9.9.9"
        self.assertEqual(
            changelog_service.APP_RELEASES[0]["version"],
            changelog_service.CURRENT_APP_VERSION,
        )


class HealthVersionTest(unittest.TestCase):
    def test_health_includes_app_version(self):
        # 仅取健康函数本身（main.py 顶层会初始化数据库，不能在单测里整模块 import）
        route_source = os.path.join(PLATFORM_DIR, "main.py")
        with open(route_source, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn('"app_version": CURRENT_APP_VERSION', source)
        self.assertIn("from api.routers import changelog", source)
        self.assertIn("app.include_router(changelog.router)", source)


if __name__ == "__main__":
    unittest.main()
