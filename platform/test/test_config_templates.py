"""配置模板：共享可见、只有创建者 / 管理员能改、不存 Key、算子模板校验、旧表迁移。

运行：cd platform && /root/.venv/bin/python test/test_config_templates.py
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from api.core import database as db  # noqa: E402
from api.core.config import settings  # noqa: E402
from api.core.security import create_access_token  # noqa: E402

KEY = "sk-secret-abcdefgh12345678"


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = settings.DB_PATH
        settings.DB_PATH = os.path.join(self._tmp.name, "test.db")

    def tearDown(self):
        settings.DB_PATH = self._old
        self._tmp.cleanup()

    def _client(self):
        with db.get_connection() as conn:
            for name, role in (("alice", "operator"), ("bob", "operator"), ("root", "admin")):
                conn.execute("INSERT OR IGNORE INTO users (username, hashed_password, role) VALUES (?, 'x', ?)",
                             (name, role))
        from api.routers import config_templates
        app = FastAPI()
        app.include_router(config_templates.router)
        return TestClient(app)

    @staticmethod
    def h(user):
        return {"Authorization": f"Bearer {create_access_token({'sub': user})}"}


class ConfigTemplateApiTest(_Base):
    def setUp(self):
        super().setUp()
        db.init_db()
        self.c = self._client()

    def test_shared_and_permissions(self):
        r = self.c.post("/api/config-templates", headers=self.h("alice"), json={
            "name": "cc-glm", "kind": "agent",
            "params": {"harness_type": "claude-code", "model_id": "glm-5", "skill_dir": "skills/x",
                       "model_api_key": KEY, "vl_api_key": KEY,
                       "agents": [{"name": "user_simulator", "model": "m", "api_key": KEY}],
                       "extra_envs": [{"name": "MY_TOKEN", "value": KEY}, {"name": "LANG", "value": "zh"}],
                       "input_version": 2}})
        self.assertEqual(r.status_code, 200, r.text)
        tid = r.json()["id"]
        self.assertTrue(r.json()["can_edit"])
        self.assertEqual(r.json()["harness_type"], "claude-code")      # 旧列同步

        # 库里没有 Key
        with db.get_connection() as conn:
            row = dict(conn.execute("SELECT * FROM config_templates WHERE id=?", (tid,)).fetchone())
        self.assertNotIn(KEY, json.dumps(row))
        params = json.loads(row["params_json"])
        self.assertEqual(params["extra_envs"], [{"name": "MY_TOKEN", "value": ""}, {"name": "LANG", "value": "zh"}])
        self.assertEqual(params["input_version"], 2)

        # bob 看得到、能选，不能改不能删；管理员能改
        lst = self.c.get("/api/config-templates", headers=self.h("bob")).json()
        mine = [t for t in lst if t["id"] == tid][0]
        self.assertFalse(mine["can_edit"])
        self.assertEqual(mine["owner"], "alice")
        self.assertEqual(self.c.put(f"/api/config-templates/{tid}", headers=self.h("bob"),
                                    json={"name": "x"}).status_code, 403)
        self.assertEqual(self.c.delete(f"/api/config-templates/{tid}", headers=self.h("bob")).status_code, 403)
        r = self.c.put(f"/api/config-templates/{tid}", headers=self.h("root"),
                       json={"params": {**params, "model_id": "glm-6"}})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["params"]["model_id"], "glm-6")
        # 只列自己的；默认模板按人算
        self.assertEqual(self.c.get("/api/config-templates?mine=true", headers=self.h("bob")).json(), [])
        self.assertEqual(self.c.get("/api/config-templates?default=true", headers=self.h("bob")).json(), [])
        self.assertEqual(len(self.c.get("/api/config-templates?default=true", headers=self.h("alice")).json()), 1)

    def test_agent_template_rejects_task_fields(self):
        r = self.c.post("/api/config-templates", headers=self.h("alice"), json={
            "name": "bad", "kind": "agent", "params": {"traj_save_path": "a/b"}})
        self.assertEqual(r.status_code, 400)
        self.assertIn("traj_save_path", r.json()["detail"])

    def test_operator_template(self):
        r = self.c.post("/api/config-templates", headers=self.h("alice"), json={
            "name": "reformat-roller", "kind": "operator",
            "params": {"code_repo_id": 324, "timeout": 600, "rules": {"formats": ["roller"]},
                       "on_reject": "continue", "step_env": {"A": 1}}})
        self.assertEqual(r.status_code, 200, r.text)
        p, op_id = r.json()["params"], r.json()["id"]
        self.assertEqual(p["step_type"], "reformat")
        self.assertEqual(p["rules"], {"formats": ["roller"]})
        self.assertEqual(p["step_env"], {"A": "1"})
        self.assertEqual(r.json()["is_default"], 0)
        for bad in ({"rules": {"formats": ["xml"]}}, {"step_type": "rollout"}, {"model_id": "m"},
                    {"on_reject": "maybe"}):
            r = self.c.post("/api/config-templates", headers=self.h("alice"),
                            json={"name": "bad", "kind": "operator", "params": bad})
            self.assertEqual(r.status_code, 400, bad)
        r = self.c.put(f"/api/config-templates/{op_id}/set-default", headers=self.h("alice"))
        self.assertEqual(r.status_code, 400)

    def test_legacy_client(self):
        # 老版本页面只传旧字段（含 agent key）：按智能体模板保存，key 剥掉
        r = self.c.post("/api/config-templates", headers=self.h("alice"), json={
            "name": "old", "harness_type": "openclaw", "model_id": "m1",
            "agents_json": json.dumps([{"name": "user_simulator", "api_key": KEY}])})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["kind"], "agent")
        self.assertEqual(r.json()["params"]["model_id"], "m1")
        self.assertNotIn(KEY, r.text)
        r = self.c.put(f"/api/config-templates/{r.json()['id']}", headers=self.h("alice"), json={"model_id": "m2"})
        self.assertEqual(r.json()["params"]["model_id"], "m2")


class InviteCodeMaskTest(_Base):
    def setUp(self):
        super().setUp()
        db.init_db()
        self.c = self._client()

    def test_masked_on_read_kept_on_save_and_copy(self):
        code, agent_code = "sk-invite-ABCDEFGH1234", "agent-invite-XYZ98765"
        r = self.c.post("/api/config-templates", headers=self.h("alice"), json={
            "name": "t", "kind": "agent",
            "params": {"invite_code": code, "model_id": "m1",
                       "agents": [{"name": "user_simulator", "model": "m", "invite_code": agent_code}]}})
        self.assertEqual(r.status_code, 200, r.text)
        tid = r.json()["id"]
        # 列表 / 详情都打码，旧列也打码
        for t in (r.json(), self.c.get(f"/api/config-templates/{tid}", headers=self.h("bob")).json(),
                  self.c.get("/api/config-templates", headers=self.h("bob")).json()[0]):
            text = json.dumps(t)
            self.assertNotIn(code, text)
            self.assertNotIn(agent_code, text)
        shown = r.json()["params"]
        self.assertEqual(shown["invite_code"], "sk-i***1234")

        # 原样提交回来（只改了模型）：库里仍是原文
        r = self.c.put(f"/api/config-templates/{tid}", headers=self.h("alice"),
                       json={"params": dict(shown, model_id="m2")})
        self.assertEqual(r.status_code, 200, r.text)
        with db.get_connection() as conn:
            stored = json.loads(conn.execute("SELECT params_json FROM config_templates WHERE id=?", (tid,)).fetchone()[0])
            legacy = conn.execute("SELECT invite_code FROM config_templates WHERE id=?", (tid,)).fetchone()[0]
        self.assertEqual((stored["invite_code"], stored["agents"][0]["invite_code"], stored["model_id"]),
                         (code, agent_code, "m2"))
        self.assertEqual(legacy, code)

        # bob 复制：带 copy_from 时换回原文；不带就是一个对不上的掩码，拒绝
        r = self.c.post("/api/config-templates", headers=self.h("bob"),
                        json={"name": "t-副本", "kind": "agent", "params": shown, "copy_from": tid})
        self.assertEqual(r.status_code, 200, r.text)
        with db.get_connection() as conn:
            copied = json.loads(conn.execute("SELECT params_json FROM config_templates WHERE id=?",
                                             (r.json()["id"],)).fetchone()[0])
        self.assertEqual(copied["invite_code"], code)
        r = self.c.post("/api/config-templates", headers=self.h("bob"),
                        json={"name": "x", "kind": "agent", "params": shown})
        self.assertEqual(r.status_code, 400)

        # 建实例时按 id 读原文
        from api.services import config_template_params as ctp
        with db.get_connection() as conn:
            req, _ = ctp.resolve(conn, tid, expect="agent")
        self.assertEqual(req["invite_code"], code)


class MigrationTest(_Base):
    def test_legacy_table_migrated_with_backup(self):
        # 造一张迁移前的表（没有 kind / params_json），agent 里存着 key
        conn = sqlite3.connect(settings.DB_PATH)
        conn.execute("""CREATE TABLE config_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL DEFAULT '默认配置', owner TEXT NOT NULL,
            is_default INTEGER DEFAULT 0, harness_type TEXT DEFAULT 'openclaw', model_base_url TEXT DEFAULT '',
            invite_code TEXT DEFAULT 'pangu', model_api_type TEXT DEFAULT '', model_id TEXT DEFAULT '',
            agents_json TEXT DEFAULT '[]', image_name TEXT DEFAULT '', code_repo_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("INSERT INTO config_templates (name, owner, harness_type, model_id, agents_json, image_name) "
                     "VALUES ('old', 'alice', 'codex', 'glm-5.3', ?, 'img:1')",
                     (json.dumps([{"name": "evaluator", "model": "glm", "api_key": KEY}]),))
        conn.commit()
        conn.close()

        db.init_db()
        db.init_db()        # 幂等
        with db.get_connection() as conn:
            row = dict(conn.execute("SELECT * FROM config_templates").fetchone())
            bak = [dict(r) for r in conn.execute("SELECT * FROM config_templates_bak_20261226").fetchall()]
        self.assertEqual(row["kind"], "agent")
        params = json.loads(row["params_json"])
        self.assertEqual((params["harness_type"], params["model_id"], params["image_name"]),
                         ("codex", "glm-5.3", "img:1"))
        self.assertEqual(params["agents"], [{"name": "evaluator", "model": "glm"}])
        self.assertNotIn(KEY, row["agents_json"])
        self.assertEqual(len(bak), 1)
        self.assertIn(KEY, bak[0]["agents_json"])          # 原样备份，可回滚


if __name__ == "__main__":
    unittest.main(verbosity=2)
