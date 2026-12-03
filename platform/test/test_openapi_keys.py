# -*- coding: utf-8 -*-
"""对外 API Key（openapi_keys 表）鉴权测试（unittest，无 pytest 依赖）。

写法照搬 test/test_public_api.py：临时库 + TestClient，不碰真实 platform.db。

覆盖 require_scope 的全部拒绝路径与放行路径：
  缺头 401 / 错 key 401 / 已吊销 401 / 已过期 401 / scope 不足 403 / 正常 200

运行：cd platform && python -m unittest discover -s test -p 'test_openapi_keys.py' -v
"""
import os
import sys
import tempfile
import unittest

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from fastapi import Depends, FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from api.core.config import settings  # noqa: E402
from api.core.database import get_connection  # noqa: E402
from api.services import openapi_key_auth  # noqa: E402

DDL = """
CREATE TABLE IF NOT EXISTS openapi_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    key_prefix TEXT NOT NULL,
    owner_username TEXT NOT NULL,
    scopes TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    expires_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    created_by TEXT NOT NULL,
    last_used_at TIMESTAMP
);
"""


class ApiKeyAuthTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_db = settings.DB_PATH
        settings.DB_PATH = os.path.join(self._tmp.name, "test.db")
        with get_connection() as conn:
            conn.executescript(DDL)

        app = FastAPI()

        @app.get("/need-create")
        def need_create(
            key=Depends(openapi_key_auth.require_scope(openapi_key_auth.SCOPE_TASK_CREATE)),
        ):
            return {"owner": key["owner_username"]}

        self.client = TestClient(app)

    def tearDown(self):
        settings.DB_PATH = self._old_db
        self._tmp.cleanup()

    def _issue(self, scopes="task:create,task:read", is_active=1, expires_at=None):
        plain, key_hash, prefix = openapi_key_auth.generate_key()
        with get_connection() as conn:
            conn.execute(
                "INSERT INTO openapi_keys (name, key_hash, key_prefix, owner_username, "
                "scopes, is_active, expires_at, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("ci", key_hash, prefix, "alice", scopes, is_active, expires_at, "admin"),
            )
        return plain

    def _get(self, key=None):
        headers = {"X-API-Key": key} if key else {}
        return self.client.get("/need-create", headers=headers)

    def test_missing_header(self):
        self.assertEqual(self._get().status_code, 401)

    def test_unknown_key(self):
        self._issue()
        self.assertEqual(self._get("hk_not-a-real-key").status_code, 401)

    def test_revoked_key(self):
        self.assertEqual(self._get(self._issue(is_active=0)).status_code, 401)

    def test_expired_key(self):
        key = self._issue(expires_at="2000-01-01 00:00:00")
        self.assertEqual(self._get(key).status_code, 401)

    def test_unparseable_expiry_is_treated_as_expired(self):
        # 读不懂的过期时间当作已过期：当作有效更危险
        key = self._issue(expires_at="not-a-date")
        self.assertEqual(self._get(key).status_code, 401)

    def test_scope_insufficient(self):
        key = self._issue(scopes="task:read")
        r = self._get(key)
        self.assertEqual(r.status_code, 403)

    def test_valid_key(self):
        r = self._get(self._issue())
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["owner"], "alice")

    def test_last_used_at_updated(self):
        key = self._issue()
        self._get(key)
        with get_connection() as conn:
            row = conn.execute("SELECT last_used_at FROM openapi_keys").fetchone()
        self.assertIsNotNone(row["last_used_at"])

    def test_normalize_scopes_rejects_unknown(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):
            openapi_key_auth.normalize_scopes(["task:creat"])
        with self.assertRaises(HTTPException):
            openapi_key_auth.normalize_scopes([])
        self.assertEqual(
            openapi_key_auth.normalize_scopes(["task:read", "task:create", "task:read"]),
            "task:create,task:read",
        )


if __name__ == "__main__":
    unittest.main()
