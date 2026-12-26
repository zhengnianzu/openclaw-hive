"""流水线任务（多节点流水线）：阶段解析、推进、续跑、脱敏。

实例的启动 / 停止换成桩（不起 hive），建实例走真实的 create_instance_impl；
阶段实例的结束用直接改库 + 写 complete.jsonl 模拟。

运行：cd platform && /root/.venv/bin/python test/test_pipeline_runs.py
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from omegaconf import OmegaConf  # noqa: E402

from api.core import database as db  # noqa: E402
from api.core.config import settings  # noqa: E402
from api.core.security import create_access_token  # noqa: E402
from api.services import pipeline_runs as pr  # noqa: E402
from api.services import pipeline_templates as pt  # noqa: E402
from api.services.secrets import mask_create_params  # noqa: E402

ROLLOUT = {"id": "node1", "type": "rollout"}
REFORMAT = {"id": "reformat", "type": "reformat"}
NODE2 = {"id": "node2", "type": "rollout"}
REFORMAT2 = {"id": "reformat2", "type": "reformat"}
STEPS = [ROLLOUT, REFORMAT, NODE2, REFORMAT2]


def _read(path):
    with open(path) as f:
        return f.read()


class PlanStagesTest(unittest.TestCase):
    def _plan(self, steps, base=None, nodes=None, cts=None):
        # 模拟 resolve_step_templates：智能体节点的模板请求字段挂在 template_request 上
        cts = cts or {}
        steps = pt.validate_steps(steps)
        for s in steps:
            tid = (s.get("overrides") or {}).get("config_template_id")
            if tid and s["type"] == "rollout":
                s[pt.TEMPLATE_REQUEST] = dict(cts.get(tid) or {})
        return pr.plan_stages(
            steps,
            base or {"name": "run", "task_name": "t1", "harness_type": "openclaw",
                     "model_id": "form", "start_index": 5, "total_num": 3},
            nodes or {},
            traj_prefix_of=lambda h: f"{h}_trajs")

    def test_merge_priority_and_defaults(self):
        steps = [dict(ROLLOUT, overrides={"config_template_id": 1}), REFORMAT,
                 dict(NODE2, overrides={"config_template_id": 2, "model_id": "node-field"}), REFORMAT2]
        cts = {1: {"harness_type": "claude-code", "model_id": "ct1"},
               2: {"harness_type": "codex", "model_id": "ct2", "image_name": "img2"}}
        stages = self._plan(steps, cts=cts, nodes={"node2": {"model_api_key": "sk-2", "image_name": "img-launch"}})
        r1, r2 = stages[0]["request"], stages[1]["request"]
        self.assertEqual((r1["harness_type"], r1["model_id"]), ("claude-code", "ct1"))   # 配置模板 > 启动页
        self.assertEqual(r2["model_id"], "node-field")                                   # 节点字段 > 配置模板
        self.assertEqual(r2["image_name"], "img-launch")                                 # 启动页按节点填的最优先
        self.assertEqual(r2["model_api_key"], "sk-2")
        self.assertEqual((r1["start_index"], r1["total_num"]), (5, 3))
        self.assertEqual((r2["start_index"], r2["total_num"]), (0, 0))                   # 下游按 include
        self.assertEqual(r1["traj_save_path"], "claude-code_trajs/traj_t1_node1")
        self.assertEqual(r2["traj_save_path"], "codex_trajs/traj_t1_node2")
        self.assertEqual(r2["name"], "run-2-node2")
        self.assertIsNone(r2["pipeline_template_id"])
        self.assertEqual(stages[1]["imports"], ["node1"])
        self.assertEqual(stages[1]["step_ids"], ["node2", "reformat2"])

    def test_step_nodes_and_dataset(self):
        steps = [dict(ROLLOUT, overrides={"config_template_id": 1}), REFORMAT,
                 dict(NODE2, overrides={"config_template_id": 2}), REFORMAT2]
        cts = {1: {"user_config_dir": "ds/first", "skill_dir": "s1"},
               2: {"user_config_dir": "ds/other", "skill_dir": "s2"}}
        base = {"name": "run", "task_name": "t1", "harness_type": "openclaw"}
        stages = self._plan(steps, base=base, cts=cts, nodes={
            "reformat2": {"timeout": 60, "rules": {"formats": ["roller"]}, "on_reject": "continue"},
            "node2": {"input_version": 4}})
        # 数据集是任务级的：取第一个节点模板，第二阶段模板里的忽略；其它 OBS 目录按节点
        self.assertEqual([s["request"]["user_config_dir"] for s in stages], ["ds/first", "ds/first"])
        self.assertEqual([s["request"]["skill_dir"] for s in stages], ["s1", "s2"])
        r2 = stages[1]["steps"][1]
        self.assertEqual(r2["overrides"]["timeout"], 60)
        self.assertEqual(r2["overrides"]["rules"], {"formats": ["roller"]})
        self.assertEqual(r2["on_reject"], "continue")
        self.assertEqual(stages[1]["steps"][0]["overrides"]["input_version"], 4)
        self.assertNotIn("input_version", stages[1]["request"])
        self.assertNotIn(pt.TEMPLATE_REQUEST, stages[1]["steps"][0])
        # 启动页填了数据集就用启动页的
        stages = self._plan(steps, base=dict(base, user_config_dir="ds/launch"), cts=cts)
        self.assertEqual(stages[1]["request"]["user_config_dir"], "ds/launch")
        with self.assertRaises(pr.PipelineRunError):
            self._plan(steps, base=base, cts=cts, nodes={"reformat": {"rules": {"formats": ["xml"]}}})

    def test_single_stage_keeps_name(self):
        stages = self._plan([ROLLOUT, REFORMAT])
        self.assertEqual(len(stages), 1)
        self.assertEqual(stages[0]["request"]["name"], "run")

    def test_rejections(self):
        with self.assertRaises(pr.PipelineRunError):
            self._plan(STEPS, nodes={"reformat": {"model_id": "x"}})         # 不是智能体节点
        with self.assertRaises(pr.PipelineRunError):
            self._plan(STEPS, nodes={"node1": {"task_name": "x"}})            # T 组不能按节点填
        with self.assertRaises(pr.PipelineRunError):
            self._plan(STEPS, nodes={"node1": {"traj_save_path": "same/p"},
                                     "node2": {"traj_save_path": "obs://bucket/same/p"}})

    def test_masked(self):
        params = {"base": {"model_api_key": "sk-abcdefgh12345678"},
                  "nodes": {"node2": {"model_api_key": "sk-abcdefgh12345678"}},
                  "stages": [{"head": "node1", "request": {"model_api_key": "sk-abcdefgh12345678"}}]}
        text = json.dumps(pr.masked_params(params))
        self.assertNotIn("sk-abcdefgh12345678", text)

    def test_invite_code_masked_round_trip(self):
        # 启动页拿到的模板值里 invite_code 是打码的；节点弹窗改了 agents 后整组提交回来，要换回原文
        steps = [dict(ROLLOUT, overrides={"config_template_id": 1}), REFORMAT]
        code, agent_code = "invite-top-123456", "invite-agent-abcdef"
        cts = {1: {"invite_code": code,
                   "agents": [{"name": "user_simulator", "model": "m", "invite_code": agent_code}]}}
        masked = mask_create_params(cts[1])
        self.assertNotIn(agent_code, json.dumps(masked))
        nodes = {"node1": {"agents": [dict(masked["agents"][0], api_key="sk-agent-key")],
                           "model_api_key": "sk-1"}}
        req = self._plan(steps, cts=cts, nodes=nodes)[0]["request"]
        self.assertEqual(req["invite_code"], code)
        self.assertEqual(req["agents"][0]["invite_code"], agent_code)
        self.assertEqual(req["agents"][0]["api_key"], "sk-agent-key")
        # 对不上原值的掩码拒绝，免得把 ****  当 invite code 去申请 key
        with self.assertRaises(pr.PipelineRunError):
            self._plan(steps, cts=cts, nodes={"node1": {"invite_code": "abcd***wxyz"}})
        # 读接口打码
        text = json.dumps(pr.masked_params({"stages": [{"head": "node1", "request": req}]}))
        self.assertNotIn(code, text)
        self.assertNotIn(agent_code, text)

    def test_first_unfinished_stage(self):
        done = {"instance_id": "a", "status": "completed", "passed": 2, "total": 2}
        self.assertIsNone(pr.first_unfinished_stage([done, done]))
        self.assertEqual(pr.first_unfinished_stage([done, {"instance_id": None}]), 1)
        self.assertEqual(pr.first_unfinished_stage([dict(done, status="finished", passed=1), done]), 0)
        self.assertEqual(pr.run_summary_status([done, dict(done, passed=1)]), "finished")


class OrchestratorTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = (settings.DB_PATH, settings.INSTANCE_DIR)
        settings.DB_PATH = os.path.join(self._tmp.name, "test.db")
        settings.INSTANCE_DIR = os.path.join(self._tmp.name, "instances")
        os.makedirs(settings.INSTANCE_DIR)
        db.init_db()
        with db.get_connection() as conn:
            conn.execute("INSERT INTO users (username, hashed_password, role) VALUES ('op1','x','operator')")
            conn.execute("INSERT INTO pipeline_templates (name, steps_json) VALUES (?, ?)",
                         ("two-stage", json.dumps(pt.validate_steps(STEPS))))
            self.tpl_id = conn.execute("SELECT id FROM pipeline_templates").fetchone()[0]

        from api.routers import instances as inst_mod
        from api.routers import pipeline_runs as runs_mod
        self.inst_mod, self.runs = inst_mod, runs_mod
        self.started, self.stopped = [], []

        async def fake_start(instance_id, user=None):
            self.started.append(instance_id)
            with db.get_connection() as conn:
                conn.execute("UPDATE task_instances SET status='running', pid=NULL WHERE id=?", (instance_id,))
            return {"status": "running"}

        async def fake_stop(instance_id, user=None):
            self.stopped.append(instance_id)
            with db.get_connection() as conn:
                conn.execute("UPDATE task_instances SET status='stopped' WHERE id=?", (instance_id,))
            return {}
        self._orig = (inst_mod.start_instance, inst_mod.stop_instance)
        inst_mod.start_instance, inst_mod.stop_instance = fake_start, fake_stop

        app = FastAPI()
        app.include_router(runs_mod.router)
        self.client = TestClient(app)
        self.headers = {"Authorization": f"Bearer {create_access_token({'sub': 'op1'})}"}

    def tearDown(self):
        self.inst_mod.start_instance, self.inst_mod.stop_instance = self._orig
        settings.DB_PATH, settings.INSTANCE_DIR = self._old
        self._tmp.cleanup()

    # -- helpers --
    def _create(self):
        r = self.client.post("/api/pipeline-runs", headers=self.headers, json={
            "template_id": self.tpl_id,
            "base": {"name": "run", "task_name": "pr1", "harness_type": "openclaw",
                     "model_base_url": "http://127.0.0.1:9/v1", "model_api_key": "sk-base-abcdefgh1234"},
            "nodes": {"node1": {"traj_save_path": "cc_trajs/test1"},
                      "node2": {"traj_save_path": "codex_trajs/test2",
                                "model_api_key": "sk-node2-abcdefgh1234"}},
        })
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _finish(self, instance_id, passed, failed=(), status=None):
        with db.get_connection() as conn:
            row = conn.execute("SELECT config_path FROM task_instances WHERE id=?", (instance_id,)).fetchone()
            out = self.inst_mod._get_output_dir(row["config_path"])
            os.makedirs(out, exist_ok=True)
            with open(os.path.join(out, "complete.jsonl"), "a") as f:
                f.write("".join(f"{n}\n" for n in passed))
            with open(os.path.join(out, "failed.jsonl"), "w") as f:
                f.write("".join(f"{n}\n" for n in failed))
            conn.execute("UPDATE task_instances SET status=?, total_tasks=?, pid=NULL WHERE id=?",
                         (status or ("finished" if failed else "completed"),
                          len(passed) + len(failed), instance_id))
        return out

    def _run(self, run_id):
        with db.get_connection() as conn:
            return dict(conn.execute("SELECT * FROM pipeline_runs WHERE id=?", (run_id,)).fetchone())

    def _tick(self):
        asyncio.run(self.runs.tick())

    def test_advance_and_finish(self):
        run = self._create()
        self.assertEqual(run["status"], "running")
        s0 = run["stages"][0]["instance_id"]
        self.assertEqual(self.started, [s0])
        self.assertIsNone(run["stages"][1]["instance_id"])

        self._tick()                                   # 阶段 1 还在跑：不推进
        self.assertEqual(self._run(run["id"])["current_stage"], 0)

        self._finish(s0, ["a.json", "c.json"], failed=["b.json"])
        # 两个调用方同时拿着旧快照推进：只建一个阶段 2 实例
        stale = self._run(run["id"])
        asyncio.run(self.runs.advance_run(dict(stale)))
        asyncio.run(self.runs.advance_run(dict(stale)))
        with db.get_connection() as conn:
            rows = conn.execute("SELECT id, config_path, create_params FROM task_instances "
                                "WHERE pipeline_run_id=? AND pipeline_stage=1", (run["id"],)).fetchall()
        self.assertEqual(len(rows), 1)
        s1, cfg_path = rows[0]["id"], rows[0]["config_path"]
        out1 = self.inst_mod._get_output_dir(cfg_path)
        self.assertEqual(_read(os.path.join(out1, "include.jsonl")).split(), ["a.json", "c.json"])
        cfg = OmegaConf.to_container(OmegaConf.load(cfg_path), resolve=True)
        pipe = cfg["run_config"]["pipeline"]
        self.assertTrue(pipe["resume_steps"])
        self.assertEqual([s["id"] for s in pipe["steps"]], ["node2", "reformat2"])
        bucket = str(cfg["s3"]["bucket_name"]).rstrip("/")
        self.assertEqual(pipe["steps"][0]["imports"], [{"name": "node1", "obs_root": f"{bucket}/cc_trajs/test1"}])
        self.assertEqual(cfg["run_config"]["obs"]["traj_save_path"], "codex_trajs/test2")
        cp = json.loads(rows[0]["create_params"])
        self.assertEqual((cp["pipeline_run_id"], cp["pipeline_stage"]), (run["id"], 1))
        self.assertEqual(cp["model_api_key"], "sk-node2-abcdefgh1234")
        self.assertEqual(self.started, [s0, s1])

        self._finish(s1, ["a.json", "c.json"])
        self._tick()
        # 阶段 1 有失败样本 → finished（可续跑）
        self.assertEqual(self._run(run["id"])["status"], "finished")

        # 详情接口：脱敏 + 漏斗
        r = self.client.get(f"/api/pipeline-runs/{run['id']}", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertNotIn("sk-node2-abcdefgh1234", json.dumps(body))
        self.assertNotIn("sk-base-abcdefgh1234", json.dumps(body))
        self.assertEqual([(s["total"], s["passed"]) for s in body["stages"]], [(3, 2), (2, 2)])

        # 续跑：从阶段 1 开始（阶段 2 已全部通过但上游还有失败样本）
        r = self.client.post(f"/api/pipeline-runs/{run['id']}/resume", headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.started[-1], s0)
        self.assertEqual(self._run(run["id"])["current_stage"], 0)
        # 阶段 1 补跑通过 b → 阶段 2 重新生成名单并重启同一个实例
        self._finish(s0, ["b.json"])
        self._tick()
        self.assertEqual(self.started[-1], s1)
        self.assertEqual(sorted(_read(os.path.join(out1, "include.jsonl")).split()),
                         ["a.json", "b.json", "c.json"])
        self.assertEqual(_read(os.path.join(out1, "failed.jsonl")), "")
        self._finish(s1, ["b.json"])
        self._tick()
        self.assertEqual(self._run(run["id"])["status"], "completed")
        r = self.client.post(f"/api/pipeline-runs/{run['id']}/resume", headers=self.headers)
        self.assertEqual(r.status_code, 400)

    def test_stage_failed_then_resume_skips_done_stage(self):
        run = self._create()
        s0 = run["stages"][0]["instance_id"]
        self._finish(s0, ["a.json"])
        self._tick()
        s1 = self.client.get(f"/api/pipeline-runs/{run['id']}", headers=self.headers).json()["stages"][1]["instance_id"]
        with db.get_connection() as conn:
            conn.execute("UPDATE task_instances SET status='failed', error_summary='boom' WHERE id=?", (s1,))
        self._tick()
        r = self._run(run["id"])
        self.assertEqual(r["status"], "failed")
        self.assertIn("boom", r["error"])

        n = len(self.started)
        res = self.client.post(f"/api/pipeline-runs/{run['id']}/resume", headers=self.headers)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.started[n:], [s1])        # 阶段 1 已全部通过，不重跑
        self.assertEqual(self._run(run["id"])["current_stage"], 1)

    def test_no_pass_fails_run(self):
        run = self._create()
        s0 = run["stages"][0]["instance_id"]
        self._finish(s0, [], failed=["a.json"])
        self._tick()
        r = self._run(run["id"])
        self.assertEqual(r["status"], "failed")
        self.assertIn("没有通过的样本", r["error"])

    def test_stop(self):
        run = self._create()
        s0 = run["stages"][0]["instance_id"]
        r = self.client.post(f"/api/pipeline-runs/{run['id']}/stop", headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.stopped, [s0])
        self.assertEqual(self._run(run["id"])["status"], "stopped")
        self._tick()
        self.assertEqual(self._run(run["id"])["status"], "stopped")

    def test_single_instance_path_rejects_multi_stage(self):
        from fastapi import HTTPException
        from api.models.instance import InstanceCreate
        req = InstanceCreate(name="t", task_name="pipe", pipeline_template_id=self.tpl_id)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.inst_mod.create_instance_impl(req, created_by="op1"))
        self.assertIn("流水线任务", ctx.exception.detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
