# -*- coding: utf-8 -*-
"""TEAM-245：HIVE 专项软隔离队列 CRUD、配额调度与历史库平滑升级单测。

全部使用隔离临时 SQLite DB，不碰生产 platform.db。
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
import threading
import types
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLATFORM_DIR = Path(__file__).resolve().parents[1]
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

from api.core import config as config_mod  # noqa: E402
from api.core import database as db  # noqa: E402
from api.core import security  # noqa: E402
from api.routers import queues as queues_router  # noqa: E402
from api.services import queue_scheduler as qs  # noqa: E402


def _ensure_omegaconf_stub():
    """仅在测试环境缺少 omegaconf 时提供轻量桩，便于测试 schedule_queue 调用链。"""
    if "omegaconf" not in sys.modules:
        mod = types.ModuleType("omegaconf")

        class _DummyOmegaConf:
            @staticmethod
            def load(*args, **kwargs):
                return {}

            @staticmethod
            def select(*args, **kwargs):
                return None

            @staticmethod
            def to_yaml(*args, **kwargs):
                return ""

        mod.OmegaConf = _DummyOmegaConf
        sys.modules["omegaconf"] = mod


@pytest.fixture()
def queue_env(tmp_path, monkeypatch):
    db_path = tmp_path / "platform.db"
    monkeypatch.setattr(config_mod.settings, "DB_PATH", str(db_path))
    monkeypatch.setattr(config_mod.settings, "QUEUE_MAX_CONCURRENT", 10)
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-245-test-secret-key-0123456789")
    security.invalidate_user_cache()
    db.init_db()

    app = FastAPI()
    app.include_router(queues_router.router)
    app.dependency_overrides[security.get_current_user] = lambda: {
        "username": "operator1",
        "role": "operator",
    }
    app.dependency_overrides[security.require_operator] = lambda: {
        "username": "operator1",
        "role": "operator",
    }
    client = TestClient(app)

    def add_task(task_id: str, *, queue_id: str, status: str = "queued",
                 pos: int = 1, concurrent_num: int = 50, priority: int = 0):
        with db.get_connection() as conn:
            conn.execute(
                """INSERT INTO task_instances
                   (id, name, config_path, status, total_tasks, completed_tasks, failed_tasks,
                    concurrent_num, created_at, queue_id, queue_position, queue_priority)
                   VALUES (?, ?, '/tmp/none.yaml', ?, 100, 0, 0, ?, ?, ?, ?, ?)""",
                (task_id, task_id, status, concurrent_num, datetime.now().isoformat(),
                 queue_id, pos, priority),
            )

    def task_status(task_id: str) -> str:
        with db.get_connection() as conn:
            row = conn.execute(
                "SELECT status FROM task_instances WHERE id = ?", (task_id,)
            ).fetchone()
        return row["status"]

    return {
        "db_path": db_path,
        "client": client,
        "add_task": add_task,
        "task_status": task_status,
    }


class TestLegacyMigration:
    """历史数据库平滑幂等升级测试。"""

    def test_legacy_task_queues_table_migrates_idempotently(self, tmp_path, monkeypatch):
        db_path = tmp_path / "legacy.db"
        monkeypatch.setattr(config_mod.settings, "DB_PATH", str(db_path))

        # 构造早期旧结构（无 specialty / specialties_json / max_concurrency / enabled / priority / is_default_for_specialty）
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE task_queues (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                max_concurrent INTEGER NOT NULL DEFAULT 1,
                description TEXT DEFAULT '',
                created_by TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO task_queues (id, name, max_concurrent, description, created_by)
            VALUES ('legacy-q', '老队列', 2, '历史队列', 'alice');
        """)
        conn.commit()
        conn.close()

        # 连续两次 init_db 均应幂等成功且保留历史记录
        db.init_db()
        db.init_db()

        with db.get_connection() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(task_queues)").fetchall()}
            for expected in (
                "specialty",
                "specialties_json",
                "max_concurrency",
                "enabled",
                "priority",
                "is_default_for_specialty",
                "paused",
                "tail_skip_enabled",
                "tail_skip_percent",
            ):
                assert expected in cols, f"缺少迁移列: {expected}"

            row = dict(c.execute("SELECT * FROM task_queues WHERE id = 'legacy-q'").fetchone())
            assert row["name"] == "老队列"
            assert row["max_concurrent"] == 2
            assert row["specialty"] == ""
            assert row["specialties_json"] == "[]"
            assert row["max_concurrency"] is None
            assert row["enabled"] == 1
            assert row["priority"] == 0
            assert row["is_default_for_specialty"] == 0

            # 老队列在无 max_concurrency 时仍保持原有槽位调度行为
            c.execute(
                """INSERT INTO task_instances
                   (id, name, config_path, status, concurrent_num, queue_id, queue_position)
                   VALUES ('t1', 't1', '/tmp/a.yaml', 'queued', 100, 'legacy-q', 1),
                          ('t2', 't2', '/tmp/a.yaml', 'queued', 100, 'legacy-q', 2),
                          ('t3', 't3', '/tmp/a.yaml', 'queued', 100, 'legacy-q', 3)"""
            )

        assert qs._try_claim_next("legacy-q")["id"] == "t1"
        assert qs._try_claim_next("legacy-q")["id"] == "t2"
        assert qs._try_claim_next("legacy-q") is None


class TestSpecialtyQueueCRUDAndRecommend:
    """专项队列 CRUD、筛选、推荐与实时配额统计测试。"""

    def test_create_filter_update_and_realtime_quota(self, queue_env):
        client = queue_env["client"]
        add_task = queue_env["add_task"]

        # 1. 创建金融专项软隔离队列（中文别名自动归一化为 finance）
        resp = client.post("/api/queues", json={
            "id": "q-fin-primary",
            "name": "金融主队列",
            "specialty": "金融",
            "specialties": ["金融", "通用"],
            "max_concurrency": 200,
            "priority": 10,
            "is_default_for_specialty": True,
            "description": "金融专项软隔离队列",
        })
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["id"] == "q-fin-primary"
        assert body["specialty"] == "finance"
        assert body["specialties"] == ["finance", "general"]
        assert body["max_concurrency"] == 200
        assert body["active_concurrency"] == 0
        assert body["available_concurrency"] == 200
        assert body["enabled"] is True
        assert body["priority"] == 10
        assert body["is_default_for_specialty"] is True

        # 2. 创建同专项另一队列并设为默认，原队列默认标记应被自动清除
        resp2 = client.post("/api/queues", json={
            "id": "q-fin-backup",
            "name": "金融新默认",
            "domain": "finance",
            "max_concurrency": 120,
            "priority": 5,
            "is_default_for_specialty": True,
        })
        assert resp2.status_code == 200, resp2.text
        assert resp2.json()["is_default_for_specialty"] is True
        old_fin = client.get("/api/queues/q-fin-primary").json()
        assert old_fin["is_default_for_specialty"] is False

        # 3. 创建前端专项队列（停用）和通用队列
        assert client.post("/api/queues", json={
            "id": "q-fe-disabled",
            "specialty": "前端",
            "max_concurrency": 100,
            "enabled": False,
        }).status_code == 200
        assert client.post("/api/queues", json={
            "id": "q-general-default",
            "specialty": "通用",
            "max_concurrency": 300,
            "priority": 2,
            "is_default_for_specialty": True,
        }).status_code == 200

        # 负配额应返回 400
        bad = client.post("/api/queues", json={"id": "q-bad", "max_concurrency": -5})
        assert bad.status_code == 400

        # 4. 注入运行中、准备中与排队中的任务，验证实时已占/剩余配额
        add_task("fin-run-1", queue_id="q-fin-primary", status="running", pos=1, concurrent_num=70)
        add_task("fin-prep-2", queue_id="q-fin-primary", status="preparing", pos=2, concurrent_num=50)
        add_task("fin-wait-3", queue_id="q-fin-primary", status="queued", pos=3, concurrent_num=60)

        # 按中/英文专项筛选
        fin_list = client.get("/api/queues", params={"specialty": "金融"}).json()
        fin_ids = [q["id"] for q in fin_list]
        assert set(fin_ids) == {"q-fin-primary", "q-fin-backup"}
        assert fin_ids[0] == "q-fin-backup"  # 默认队列排在前面

        fin_primary = next(q for q in fin_list if q["id"] == "q-fin-primary")
        assert fin_primary["active_tasks"] == 2
        assert fin_primary["queued_tasks"] == 1
        assert fin_primary["active_concurrency"] == 120
        assert fin_primary["queued_concurrency"] == 60
        assert fin_primary["available_concurrency"] == 80

        # enabled_only 过滤掉停用队列，停用队列可用配额为 0
        fe_all = client.get("/api/queues", params={"specialty": "frontend"}).json()
        assert len(fe_all) == 1 and fe_all[0]["available_concurrency"] == 0
        fe_enabled = client.get("/api/queues", params={"specialty": "frontend", "enabled_only": True}).json()
        assert fe_enabled == []

        # 5. 专项推荐接口：
        # 5a. 前端无启用专属队列 -> 回退通用队列
        rec_fe = client.get("/api/queues/recommend", params={"specialty": "前端", "required_concurrency": 50}).json()
        assert rec_fe["specialty"] == "frontend"
        assert rec_fe["fallback_used"] is True
        assert rec_fe["recommended"]["id"] == "q-general-default"

        # 5b. 金融需 100 并发：q-fin-primary 只剩 80，q-fin-backup 剩 120 且是默认 -> 推荐 q-fin-backup
        rec_fin = client.get("/api/queues/recommend", params={"specialty": "finance", "required_concurrency": 100}).json()
        assert rec_fin["fallback_used"] is False
        assert rec_fin["recommended"]["id"] == "q-fin-backup"

        # 6. PATCH 更新配额与启停状态 + 停用队列禁止 start-all
        patched = client.patch("/api/queues/q-fin-primary", json={
            "max_concurrency": 260,
            "is_default_for_specialty": True,
        })
        assert patched.status_code == 200
        assert patched.json()["max_concurrency"] == 260
        assert patched.json()["available_concurrency"] == 140
        assert patched.json()["is_default_for_specialty"] is True
        assert client.get("/api/queues/q-fin-backup").json()["is_default_for_specialty"] is False

        # 停用队列执行 start-all 被拒
        start_disabled = client.post("/api/queues/q-fe-disabled/start-all")
        assert start_disabled.status_code == 400

        # 清除 max_concurrency（传 0 -> None）
        cleared = client.patch("/api/queues/q-fin-backup", json={"max_concurrency": 0})
        assert cleared.status_code == 200
        assert cleared.json()["max_concurrency"] is None
        assert cleared.json()["available_concurrency"] is None

    def test_large_max_concurrency_and_zero_reset_end_to_end(self, queue_env):
        """TEAM-331: 支持 6000+ 大并发配额创建/热更新、0 清除软隔离上限并触发链式调度唤醒。"""
        client = queue_env["client"]

        # 1. 创建队列携带 max_concurrency=6000 与传统槽位 max_concurrent=10
        created = client.post("/api/queues", json={
            "id": "q-high-6k",
            "name": "q-high-6k",
            "max_concurrency": 6000,
            "max_concurrent": 10,
            "description": "高并发软隔离测试队列",
        })
        assert created.status_code == 200, created.text
        c_body = created.json()
        assert c_body["max_concurrency"] == 6000
        assert c_body["available_concurrency"] == 6000
        assert c_body["max_concurrent"] == 10

        # 2. 创建队列携带 max_concurrency=0 -> 存储为不限 (None)
        unlim = client.post("/api/queues", json={
            "id": "q-unlim-zero",
            "name": "q-unlim-zero",
            "max_concurrency": 0,
            "max_concurrent": 1,
        })
        assert unlim.status_code == 200, unlim.text
        assert unlim.json()["max_concurrency"] is None
        assert unlim.json()["available_concurrency"] is None

        # 3. PATCH 256 -> 6000 -> 20000 -> 0，验证无低上限截断且扩容/清零均唤醒原生链调度器
        woken = []
        import api.services.chain_scheduler as cs_mod

        with patch.object(cs_mod, "wake_batches_for_queue", side_effect=lambda qid: woken.append(qid)):
            p1 = client.patch("/api/queues/q-high-6k", json={"max_concurrency": 256})
            assert p1.status_code == 200
            assert p1.json()["max_concurrency"] == 256

            p2 = client.patch("/api/queues/q-high-6k", json={"max_concurrency": 6000})
            assert p2.status_code == 200
            assert p2.json()["max_concurrency"] == 6000
            assert p2.json()["max_concurrent"] == 10  # 传统槽位保持不变

            p3 = client.patch("/api/queues/q-high-6k", json={"max_concurrency": 20000})
            assert p3.status_code == 200
            assert p3.json()["max_concurrency"] == 20000

            p4 = client.patch("/api/queues/q-high-6k", json={"max_concurrency": 0})
            assert p4.status_code == 200
            assert p4.json()["max_concurrency"] is None
            assert p4.json()["available_concurrency"] is None

        # 256->6000, 6000->20000, 20000->0 三次放宽配额均应触发 wake_batches_for_queue
        assert woken.count("q-high-6k") >= 3

        # 4. PATCH 负数返回 400
        neg = client.patch("/api/queues/q-high-6k", json={"max_concurrency": -1})
        assert neg.status_code == 400


class TestSoftIsolationScheduler:
    """调度层软隔离并发配额拦截、多微批共享、有序排队与释放续跑测试。"""

    def _create_soft_queue(self, qid: str, max_concurrency: int, *, enabled: int = 1):
        with db.get_connection() as conn:
            conn.execute(
                """INSERT INTO task_queues
                   (id, name, max_concurrent, specialty, specialties_json, max_concurrency, enabled, paused)
                   VALUES (?, ?, 1, 'finance', '["finance"]', ?, ?, 0)""",
                (qid, qid, max_concurrency, enabled),
            )

    def test_multi_microbatch_quota_cap_and_release(self, queue_env):
        """同一管线多微批共享队列：不超发，释放后自动放行下一个。"""
        _ensure_omegaconf_stub()
        add_task = queue_env["add_task"]
        task_status = queue_env["task_status"]
        self._create_soft_queue("q-soft-200", 200)

        # 三个微批各需 80 并发：前 2 个合计 160 <= 200 应同时放行，第 3 个 240 > 200 拦截排队
        add_task("mb1", queue_id="q-soft-200", pos=1, concurrent_num=80)
        add_task("mb2", queue_id="q-soft-200", pos=2, concurrent_num=80)
        add_task("mb3", queue_id="q-soft-200", pos=3, concurrent_num=80)

        import api.routers.instances as inst_mod

        async def _stub_launch(instance_id, inst):
            return None

        with patch.object(inst_mod, "_prepare_and_launch", _stub_launch):
            asyncio.run(qs.schedule_queue("q-soft-200"))

        assert task_status("mb1") == "preparing"
        assert task_status("mb2") == "preparing"
        assert task_status("mb3") == "queued"

        # 配额已占 160，队首需 80 放不下，find_schedulable_queues 不应返回它
        assert "q-soft-200" not in qs.find_schedulable_queues()

        # mb1 结束释放 80 配额（剩余已占 80），find_schedulable_queues 应发现并由 schedule_queue 放行 mb3
        with db.get_connection() as conn:
            conn.execute("UPDATE task_instances SET status = 'completed' WHERE id = 'mb1'")
        assert "q-soft-200" in qs.find_schedulable_queues()

        with patch.object(inst_mod, "_prepare_and_launch", _stub_launch):
            asyncio.run(qs.schedule_queue("q-soft-200"))
        assert task_status("mb3") == "preparing"

    def test_fifo_ordering_no_starvation_and_jump_respects_quota(self, queue_env):
        """有序排队防饿死：小任务不得跳过队首大任务；插队优先但仍受配额上限约束。"""
        add_task = queue_env["add_task"]
        self._create_soft_queue("q-fifo", 100)

        add_task("run60", queue_id="q-fifo", status="running", pos=1, concurrent_num=60)
        add_task("big60", queue_id="q-fifo", status="queued", pos=2, concurrent_num=60)
        add_task("small30", queue_id="q-fifo", status="queued", pos=3, concurrent_num=30)

        # 队首 big60(60) 放不下（60+60>100），small30(30) 不能跳过它直接抢占
        assert qs._try_claim_next("q-fifo") is None

        # 即便直接针对 small30 模拟 start_instance 的 slot_condition_sql 抢占，也会被 no_earlier_queued 挡住
        occ = ",".join("?" * len(qs.OCCUPYING_STATUSES))
        with db.get_connection() as conn:
            direct_claim = conn.execute(
                f"UPDATE task_instances SET status='preparing' "
                f"WHERE id='small30' AND {qs.slot_condition_sql(occ)} RETURNING id",
                tuple(qs.slot_condition_params()),
            ).fetchone()
        assert direct_claim is None

        # 显式插队 small30 后，它成为队首且 60+30<=100 -> 放行；big60 仍因 90+60>100 等待
        assert qs.jump_task("small30") is not None
        assert qs._try_claim_next("q-fifo")["id"] == "small30"
        assert qs._try_claim_next("q-fifo") is None

    def test_disabled_queue_blocks_dispatch_until_reenabled(self, queue_env):
        """停用队列禁止放行新任务，重新启用后立即恢复可调度。"""
        add_task = queue_env["add_task"]
        self._create_soft_queue("q-toggle", 100, enabled=0)
        add_task("t1", queue_id="q-toggle", status="queued", pos=1, concurrent_num=40)

        assert qs._try_claim_next("q-toggle") is None
        assert "q-toggle" not in qs.find_schedulable_queues()

        with db.get_connection() as conn:
            conn.execute("UPDATE task_queues SET enabled = 1 WHERE id = 'q-toggle'")

        assert "q-toggle" in qs.find_schedulable_queues()
        assert qs._try_claim_next("q-toggle")["id"] == "t1"

    def test_oversized_single_task_waits_until_quota_raised(self, queue_env):
        """单任务并发超队列配额时不超发；调大配额后可立即放行。"""
        add_task = queue_env["add_task"]
        self._create_soft_queue("q-cap", 50)
        add_task("huge", queue_id="q-cap", status="queued", pos=1, concurrent_num=80)

        assert qs._try_claim_next("q-cap") is None
        with db.get_connection() as conn:
            conn.execute("UPDATE task_queues SET max_concurrency = 100 WHERE id = 'q-cap'")
        assert qs._try_claim_next("q-cap")["id"] == "huge"

    def test_concurrent_claimers_never_exceed_soft_quota(self, queue_env):
        """多线程并发抢占软隔离队列，累计活跃并发绝不超过 max_concurrency。"""
        add_task = queue_env["add_task"]
        self._create_soft_queue("q-race", 100)
        for i in range(1, 7):
            add_task(f"b{i}", queue_id="q-race", pos=i, concurrent_num=40)

        claimed_ids = []
        lock = threading.Lock()

        def worker():
            row = qs._try_claim_next("q-race")
            if row:
                with lock:
                    claimed_ids.append(row["id"])

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # 每个 40 并发、上限 100 -> 最多只能放行 2 个（80 <= 100，第 3 个 120 > 100）
        assert len(claimed_ids) == 2
        with db.get_connection() as conn:
            used = conn.execute(
                "SELECT SUM(concurrent_num) AS s FROM task_instances "
                "WHERE queue_id = 'q-race' AND status IN ('preparing', 'running')"
            ).fetchone()["s"]
        assert used == 80
