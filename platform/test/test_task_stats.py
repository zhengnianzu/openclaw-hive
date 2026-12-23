# -*- coding: utf-8 -*-
"""任务统计看板端点（GET /api/stats/tasks）的单元测试。

覆盖：
  - 按天聚合口径：成功 / 执行前失败 / 零工具调用失败 / 有效口径成功率 / L2+L3 / L3
  - 排除任务数 < 10 的调试实例
  - 日期范围校验（start>end、格式错、跨度超限）
  - 无数据的天补 0（ok_rate / eff_rate 为 None，不是 0%）

运行：cd platform && python -m unittest test.test_task_stats -v
"""
import os
import sys
import tempfile
import unittest

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from api.core import database as db  # noqa: E402


class TaskStatsTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._old_db = db.settings.DB_PATH
        db.settings.DB_PATH = os.path.join(self._tmpdir.name, "test.db")
        db.init_db()
        # 清空模块级缓存，避免跨测试串数据
        from api.routers import stats as stats_router
        stats_router._small_inst_cache.update(ts=0.0, json=None)
        stats_router._task_stats_cache.clear()
        self._seed()

    def tearDown(self):
        db.settings.DB_PATH = self._old_db
        self._tmpdir.cleanup()

    def _seed(self):
        """造 2 个大实例（≥10 条任务）+ 1 个小实例（<10，应被排除）。"""
        import json
        with db.get_connection() as conn:
            def add_instance(iid, owner, harness="openclaw", model="m1"):
                conn.execute(
                    "INSERT INTO task_instances (id, name, config_path, created_by, create_params) "
                    "VALUES (?,?,?,?,?)",
                    (iid, iid, f"/tmp/{iid}", owner,
                     json.dumps({"harness_type": harness, "model_id": model})))

            def add(inst, rows):
                for i, r in enumerate(rows):
                    conn.execute(
                        "INSERT INTO task_records (instance_id, config_name, status, "
                        "error_code, traj_level, finished_at) VALUES (?,?,?,?,?,?)",
                        (inst, f"c{i}.json", r.get("status"), r.get("error_code"),
                         r.get("level"), r.get("finished")))
                    if r.get("tool_calls") is not None:
                        conn.execute(
                            "INSERT INTO task_traj_records (instance_id, config_name, "
                            "traj_name, tool_calls) VALUES (?,?,?,?)",
                            (inst, f"c{i}.json", "t1", r["tool_calls"]))

            # 大实例 A：2026-12-10 有 10 条（满足 ≥10 门槛）
            big_a = []
            for i in range(4):   # 成功，L3
                big_a.append({"status": "任务成功", "level": "L3",
                              "finished": "2026-12-10 10:00:00", "tool_calls": 5})
            for i in range(3):   # 成功，L2
                big_a.append({"status": "任务成功", "level": "L2",
                              "finished": "2026-12-10 11:00:00", "tool_calls": 5})
            # 执行前失败（C003）→ 计入 env，不计入 zerotool
            big_a.append({"status": "任务异常", "error_code": "C003",
                          "finished": "2026-12-10 12:00:00"})
            # 零工具调用失败（有轨迹行，tool_calls=0）→ 计入 zerotool
            big_a.append({"status": "任务异常", "error_code": "T006",
                          "finished": "2026-12-10 13:00:00", "tool_calls": 0})
            # 普通失败（有工具调用）→ 既不算 env 也不算 zerotool
            big_a.append({"status": "任务异常", "error_code": "T009",
                          "finished": "2026-12-10 14:00:00", "tool_calls": 12})
            add_instance("inst-big-a", "alice")
            add("inst-big-a", big_a)

            # 大实例 B：2026-12-11 有 10 条成功，L3
            big_b = [{"status": "任务成功", "level": "L3",
                      "finished": "2026-12-11 09:00:00", "tool_calls": 3}
                     for _ in range(10)]
            add_instance("inst-big-b", "bob", harness="claude-code")
            add("inst-big-b", big_b)

            # 小实例：5 条（<10）→ 应被过滤，不计入任何一天
            small = [{"status": "任务成功", "level": "L3",
                      "finished": "2026-12-10 08:00:00", "tool_calls": 3}
                     for _ in range(5)]
            add_instance("inst-small", "alice")
            add("inst-small", small)

    def _call(self, **params):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.routers import stats as stats_router
        from api.core.security import require_operator

        app = FastAPI()
        app.include_router(stats_router.router)
        app.dependency_overrides[require_operator] = lambda: {"username": "t", "role": "admin"}
        return TestClient(app).get("/api/stats/tasks", params=params)

    def test_daily_caliber(self):
        r = self._call(start="2026-12-10", end="2026-12-11")
        self.assertEqual(r.status_code, 200)
        d = r.json()["daily"]
        self.assertEqual(len(d), 2)

        day1 = d[0]
        self.assertEqual(day1["date"], "2026-12-10")
        self.assertEqual(day1["tasks"], 10)       # 小实例的 5 条被排除
        self.assertEqual(day1["ok"], 7)
        self.assertEqual(day1["env"], 1)
        self.assertEqual(day1["zerotool"], 1)
        self.assertEqual(day1["fastfail"], 2)
        self.assertEqual(day1["ok_rate"], 70.0)
        # 有效口径 = 7 / (10 - 2) = 87.5
        self.assertEqual(day1["eff_rate"], 87.5)
        self.assertEqual(day1["graded"], 7)       # L2/L3 共 7 条
        self.assertEqual(day1["high"], 7)
        self.assertEqual(day1["l3"], 4)

        day2 = d[1]
        self.assertEqual(day2["tasks"], 10)
        self.assertEqual(day2["ok"], 10)
        self.assertEqual(day2["l3"], 10)
        self.assertEqual(day2["eff_rate"], 100.0)

    def test_summary_is_recomputed_from_totals(self):
        r = self._call(start="2026-12-10", end="2026-12-11")
        s = r.json()["summary"]
        self.assertEqual(s["tasks"], 20)
        self.assertEqual(s["ok"], 17)
        self.assertEqual(s["ok_rate"], 85.0)
        # 17 / (20 - 2) = 94.4
        self.assertEqual(s["eff_rate"], 94.4)
        self.assertEqual(s["fastfail"], 2)

    def test_empty_day_filled_with_zero(self):
        r = self._call(start="2026-12-09", end="2026-12-11")
        d = r.json()["daily"]
        self.assertEqual(len(d), 3)
        self.assertEqual(d[0]["date"], "2026-12-09")
        self.assertEqual(d[0]["tasks"], 0)
        self.assertIsNone(d[0]["ok_rate"])
        self.assertIsNone(d[0]["eff_rate"])

    def test_hourly_when_single_day(self):
        r = self._call(start="2026-12-10", end="2026-12-10")
        d = r.json()
        self.assertEqual(d["granularity"], "hour")
        self.assertEqual(len(d["hourly"]), 24)
        # 10 点有 4 条成功，11 点 3 条，12 点 1 条 C003
        self.assertEqual(d["hourly"][10]["tasks"], 4)
        self.assertEqual(d["hourly"][11]["tasks"], 3)
        self.assertEqual(d["hourly"][12]["tasks"], 1)
        self.assertEqual(d["hourly"][0]["tasks"], 0)
        self.assertIsNone(d["hourly"][0]["ok_rate"])
        # 失败原因分布：C003 1 条、T006 1 条、T009 1 条
        codes = {f["code"]: f["count"] for f in d["failures"]}
        self.assertEqual(codes.get("C003"), 1)
        self.assertEqual(codes.get("T009"), 1)

    def test_owner_filter(self):
        r = self._call(start="2026-12-10", end="2026-12-11", owner="bob")
        d = r.json()
        self.assertEqual(d["summary"]["tasks"], 10)   # 只剩 inst-big-b
        self.assertEqual(len(d["owners"]), 1)
        self.assertEqual(d["owners"][0]["owner"], "bob")

    def test_harness_filter(self):
        r = self._call(start="2026-12-10", end="2026-12-11", harness="claude-code")
        self.assertEqual(r.json()["summary"]["tasks"], 10)

    def test_bad_range_rejected(self):
        self.assertEqual(self._call(start="2026-12-11", end="2026-12-10").status_code, 400)
        self.assertEqual(self._call(start="bad", end="2026-12-10").status_code, 400)
        self.assertEqual(self._call(start="2026-01-01", end="2026-12-10").status_code, 400)


if __name__ == "__main__":
    unittest.main()
