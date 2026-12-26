# -*- coding: utf-8 -*-
"""流水线模板：校验、展开、建实例合并覆盖、按步汇总（unittest，无 pytest 依赖）。

覆盖：
  1. validate_steps —— 首步必须 rollout、reuse 步骤不能覆盖沙箱参数、T 组不可覆盖、
     明文 key 拒绝、连线 kind/format 校验；老模板的 params 被丢弃；
  1b. input.yaml 版本 —— 指定 / 默认 / 无版本，same_as 用被复用步骤的代码仓，内容按 schema 校验；
  2. expand_pipeline —— 有 reformat 时 rollout 自动带 HIVE_SKIP_INLINE_EXPORT=1，
     reformat 缺省 same_as rollout；展开结果能被 hive 侧 utils/pipeline.parse_pipeline 解析；
  3. create_instance_impl —— 带模板建实例：config.yaml 里写入 run_config.pipeline，
     rollout 覆盖的 model_id 生效，create_params 快照模板；
  4. summarize_steps_jsonl —— 每样本每步取最后一条。

运行：cd platform && /root/.venv/bin/python test/test_pipeline_templates.py
"""
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLATFORM_DIR not in sys.path:
    sys.path.insert(0, PLATFORM_DIR)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from omegaconf import OmegaConf  # noqa: E402

from api.core import database as db  # noqa: E402
from api.core.config import settings  # noqa: E402
from api.core.security import create_access_token  # noqa: E402
from api.services import pipeline_templates as pt  # noqa: E402

ROLLOUT = {"id": "rollout", "type": "rollout"}
REFORMAT = {"id": "reformat", "type": "reformat", "max_concurrency": 4}
RESTORE = {"id": "restore", "type": "restore"}


def _inputs(versions, defaults=None):
    """input_of 桩：versions = {(repo_id, 版本号): 内容}，defaults = {repo_id: 默认版本号}。"""
    defaults = defaults or {}

    def input_of(repo_id, version):
        if version is None:
            version = defaults.get(repo_id)
            if version is None:
                return None
        content = versions.get((repo_id, version))
        return None if content is None else {"version": version, "content": content}
    return input_of


def _expand(steps, **kw):
    kw.setdefault("main_code_tar", "/a.tar")
    kw.setdefault("main_python_file", "m.py")
    kw.setdefault("repo_of", None)
    kw.setdefault("input_of", lambda rid, ver: None)
    return pt.expand_pipeline(steps, **kw)


def _hive_pipeline():
    path = os.path.join(settings.HIVE_ROOT, "utils", "pipeline.py")
    spec = importlib.util.spec_from_file_location("hive_utils_pipeline_test", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class ValidateStepsTest(unittest.TestCase):
    def assertRejected(self, steps, needle):
        with self.assertRaises(pt.PipelineTemplateError) as ctx:
            pt.validate_steps(steps)
        self.assertIn(needle, str(ctx.exception))

    def test_defaults_filled(self):
        steps = pt.validate_steps([ROLLOUT, {"type": "reformat"}])
        self.assertEqual(steps[0]["sandbox"], "new")
        self.assertEqual(steps[1]["id"], "reformat")
        self.assertEqual(steps[1]["sandbox"], "reuse")
        self.assertEqual(steps[1]["inputs"], {
            "task_root": "rollout.task_root", "stats": "rollout.stats",
            "proxy_logs": "rollout.proxy_logs"})

    def test_rejections(self):
        self.assertRejected([{"type": "reformat"}], "第一步必须是 rollout")
        self.assertRejected([ROLLOUT, dict(RESTORE, id="again")], "只能作为第一步")
        self.assertRejected([ROLLOUT, dict(REFORMAT, sandbox="new")], "sandbox 只能是")
        # reuse 步骤不能改沙箱参数；reformat 不吃 H 组；T 组谁都不能改
        self.assertRejected([ROLLOUT, dict(REFORMAT, overrides={"image_name": "x"})], "不使用参数")
        self.assertRejected([ROLLOUT, dict(REFORMAT, overrides={"model_id": "m"})], "不使用参数")
        self.assertRejected([dict(ROLLOUT, overrides={"task_name": "t"})], "只能在新建任务页填写")
        self.assertRejected([dict(ROLLOUT, overrides={"model_api_key": "sk-x"})], "明文密钥")
        self.assertRejected([dict(ROLLOUT, overrides={"agents": [{"name": "e", "api_key": "k"}]})],
                            "api_key")
        self.assertRejected([ROLLOUT, dict(REFORMAT, inputs={"stats": "rollout.logs"})], "需要 file")
        self.assertRejected([ROLLOUT, dict(REFORMAT, inputs={"stats": "nope.stats"})], "不在它前面")
        self.assertRejected([ROLLOUT, dict(REFORMAT, overrides={"input_version": "v2"})], "正整数")
        self.assertRejected([dict(ROLLOUT, max_concurrency=10)], "concurrent_num")

    def test_rollout_overrides_allowed(self):
        steps = pt.validate_steps([
            dict(ROLLOUT, overrides={"model_id": "glm-5.3", "image_name": "img:1",
                                     "step_env": {"FOO": 1}, "timeout": 600}),
            REFORMAT,
        ])
        self.assertEqual(pt.rollout_request_overrides(steps), {"model_id": "glm-5.3", "image_name": "img:1"})
        self.assertEqual(steps[0]["overrides"]["step_env"], {"FOO": "1"})


NODE2 = {"id": "node2", "type": "rollout"}


class MultiStageTest(unittest.TestCase):
    def assertRejected(self, steps, needle):
        with self.assertRaises(pt.PipelineTemplateError) as ctx:
            pt.validate_steps(steps)
        self.assertIn(needle, str(ctx.exception))

    def test_split_and_defaults_in_stage(self):
        steps = pt.validate_steps([ROLLOUT, REFORMAT, NODE2, {"id": "reformat2", "type": "reformat"}])
        stages = pt.split_stages(steps)
        self.assertEqual([[s["id"] for s in st] for st in stages], [["rollout", "reformat"], ["node2", "reformat2"]])
        # 第二阶段的 reformat 缺省连本阶段的节点，而不是第一步
        self.assertEqual(steps[3]["inputs"]["task_root"], "node2.task_root")
        self.assertEqual(steps[2]["imports"], ["rollout"])          # 缺省导入上一阶段
        self.assertNotIn("imports", steps[0])
        self.assertTrue(pt.is_multi_stage(steps))
        self.assertFalse(pt.is_multi_stage(stages[1]))
        # 每段单独展开：same_as 连本阶段，第一步带 imports 与 resume_steps
        pipe = _expand(stages[1], imports=[{"name": "rollout", "obs_root": "obs://b/cc_trajs/t1"}],
                       resume_steps=True)
        self.assertEqual(pipe["steps"][1]["code"]["same_as"], "node2")
        self.assertEqual(pipe["steps"][0]["imports"], [{"name": "rollout", "obs_root": "obs://b/cc_trajs/t1"}])
        self.assertTrue(pipe["resume_steps"])
        parsed = _hive_pipeline().parse_pipeline(pipe, default_tar="/a.tar", default_python_file="m.py")
        self.assertEqual([i.name for i in parsed[0].imports], ["rollout"])
        # 多阶段不能整体展开成一个实例
        with self.assertRaises(pt.PipelineTemplateError):
            _expand(steps)

    def test_explicit_imports(self):
        steps = pt.validate_steps([ROLLOUT, NODE2, dict(NODE2, id="node3", imports=["rollout", "node2"])])
        self.assertEqual(steps[2]["imports"], ["rollout", "node2"])
        steps = pt.validate_steps([ROLLOUT, dict(NODE2, imports=[])])
        self.assertEqual(steps[1]["imports"], [])

    def test_multi_stage_rejections(self):
        self.assertRejected([ROLLOUT, dict(NODE2, imports=["nope"])], "只能引用前面阶段")
        self.assertRejected([dict(ROLLOUT, imports=["x"])], "只有非第一阶段")
        self.assertRejected([ROLLOUT, REFORMAT, NODE2,
                             dict(REFORMAT, id="r2", inputs={"stats": "rollout.stats"})], "其它阶段")
        self.assertRejected([ROLLOUT, dict(NODE2, max_concurrency=2)], "concurrent_num")
        self.assertRejected([dict(RESTORE, overrides={"config_template_id": 3}), REFORMAT], "配置模板")
        self.assertRejected([ROLLOUT, dict(REFORMAT, overrides={"rules": {"formats": ["xml"]}})], "rules")
        self.assertRejected([ROLLOUT, dict(REFORMAT, overrides={"rules": {"nope": 1}})], "不认识")
        self.assertRejected([ROLLOUT] + [dict(NODE2, id=f"n{i}") for i in range(4)], "阶段")

    def test_config_template_override(self):
        steps = pt.validate_steps([ROLLOUT, dict(NODE2, overrides={"config_template_id": 7, "model_id": "m2"})])
        self.assertEqual(steps[1]["overrides"]["config_template_id"], 7)
        # config_template_id 不是 InstanceCreate 字段，由调用方单独展开
        self.assertEqual(pt.rollout_request_overrides([steps[1]]), {"model_id": "m2"})


class StepTemplateTest(unittest.TestCase):
    """配置模板并进步骤：智能体模板 → 请求字段 + input_version；算子模板 → reuse 步骤覆盖项。"""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = settings.DB_PATH
        settings.DB_PATH = os.path.join(self._tmp.name, "t.db")
        db.init_db()

    def tearDown(self):
        settings.DB_PATH = self._old
        self._tmp.cleanup()

    def _tpl(self, kind, params):
        from api.services import config_template_params as ctp
        p = ctp.normalize(kind, params)
        with db.get_connection() as conn:
            return conn.execute(
                "INSERT INTO config_templates (name, owner, kind, params_json) VALUES (?, 'u', ?, ?)",
                (f"{kind}-{len(params)}", kind, json.dumps(p))).lastrowid

    def test_resolve_and_expand(self):
        agent = self._tpl("agent", {"harness_type": "codex", "model_id": "glm", "input_version": 3,
                                    "user_config_dir": "ds/x"})
        op = self._tpl("operator", {"code_repo_id": 324, "timeout": 600, "rules": {"formats": ["roller"]},
                                    "on_reject": "continue"})
        steps = pt.validate_steps([
            dict(ROLLOUT, overrides={"config_template_id": agent}),
            dict(REFORMAT, overrides={"config_template_id": op, "timeout": 900})])
        with db.get_connection() as conn:
            out = pt.resolve_step_templates(conn, steps)
        self.assertEqual(out[0][pt.TEMPLATE_REQUEST]["harness_type"], "codex")
        self.assertEqual(out[0]["overrides"]["input_version"], 3)
        self.assertNotIn(pt.TEMPLATE_REQUEST, steps[0], "原 steps 不应被改")
        ov = out[1]["overrides"]
        self.assertEqual((ov["code_repo_id"], ov["timeout"], ov["rules"]), (324, 900, {"formats": ["roller"]}))
        self.assertEqual(out[1]["on_reject"], "continue")
        # 节点显式写了 on_reject 就用节点的
        steps2 = pt.validate_steps([ROLLOUT, dict(REFORMAT, on_reject="stop", overrides={"config_template_id": op})])
        with db.get_connection() as conn:
            self.assertEqual(pt.resolve_step_templates(conn, steps2)[1]["on_reject"], "stop")
        # 规则覆盖 input.yaml 里的同名键
        pipe = _expand([out[0] | {"overrides": {}}, out[1]],
                       input_of=_inputs({(324, 1): "formats: [roller, panguml]\nkeep: 1\n"}, {324: 1}),
                       repo_of=lambda rid: {"tar": f"/r{rid}.tar", "main_python_file": "scripts/step_reformat.py"})
        self.assertEqual(pipe["steps"][1]["params"], {"formats": ["roller"], "keep": 1})

    def test_kind_mismatch(self):
        agent = self._tpl("agent", {"model_id": "m"})
        op = self._tpl("operator", {"timeout": 5})
        for steps in ([ROLLOUT, dict(REFORMAT, overrides={"config_template_id": agent})],
                      [dict(ROLLOUT, overrides={"config_template_id": op}), REFORMAT],
                      [ROLLOUT, dict(REFORMAT, overrides={"config_template_id": 999})]):
            with db.get_connection() as conn, self.assertRaises(pt.PipelineTemplateError):
                pt.resolve_step_templates(conn, pt.validate_steps(steps))


class ExpandTest(unittest.TestCase):
    def test_expand_and_hive_parses_it(self):
        steps = pt.validate_steps([dict(ROLLOUT, overrides={"timeout": 900}), REFORMAT])
        pipe = _expand(steps, main_code_tar="/code/openclaw-task.tar",
                       main_python_file="harness_automation.py",
                       repo_of=lambda _id: self.fail("不应查代码仓"))
        first, second = pipe["steps"]
        self.assertEqual(first["code"], {"tar": "/code/openclaw-task.tar",
                                         "main_python_file": "harness_automation.py"})
        self.assertEqual(first["step_env"], {"HIVE_SKIP_INLINE_EXPORT": "1"})
        self.assertEqual(first["timeout"], 900)
        self.assertEqual(second["code"], {"same_as": "rollout",
                                          "main_python_file": "scripts/step_reformat.py"})
        self.assertEqual(second["max_concurrency"], 4)

        parsed = _hive_pipeline().parse_pipeline(
            pipe, default_tar="/code/openclaw-task.tar",
            default_python_file="harness_automation.py")
        self.assertEqual([s.id for s in parsed], ["rollout", "reformat"])
        self.assertEqual(parsed[1].inputs["stats"], "rollout.stats")

    def test_step_with_own_repo(self):
        steps = pt.validate_steps([ROLLOUT, dict(REFORMAT, overrides={"code_repo_id": 7})])
        pipe = _expand(steps, repo_of=lambda rid: {"tar": f"/repos/{rid}/openclaw-task.tar",
                                                   "main_python_file": "r.py"})
        self.assertEqual(pipe["steps"][1]["code"], {"tar": "/repos/7/openclaw-task.tar",
                                                    "main_python_file": "r.py"})
        self.assertEqual(pt.referenced_repo_ids(steps), [7])

    def test_old_template_params_dropped(self):
        """老模板存过的 params 读出来时丢弃：参数只来自 input 版本。"""
        steps = pt.validate_steps([ROLLOUT, dict(REFORMAT, params={"formats": ["csv"]})])
        self.assertNotIn("params", steps[1])
        self.assertEqual(_expand(steps)["steps"][1]["params"], {})

    def test_input_version_resolution(self):
        """指定版本 / 默认版本 / 没有版本；same_as 步骤用被复用步骤的代码仓。"""
        inputs = _inputs({(1, 1): "seed: 1\n", (1, 2): "formats: [roller]\n",
                          (7, 4): "formats: [panguml]\nmin_actf: 2\n"}, defaults={1: 1, 7: 4})
        # rollout 用代码仓 1 的默认 v1；reformat same_as rollout 且指定 v2
        steps = pt.validate_steps([ROLLOUT, dict(REFORMAT, overrides={"input_version": 2})])
        first, second = _expand(steps, input_of=inputs, first_repo_id=1)["steps"]
        self.assertEqual((first["params"], first["extra_config"]),
                         ({"seed": 1}, {"repo_id": 1, "version": 1, "content": "seed: 1\n"}))
        self.assertEqual(second["params"], {"formats": ["roller"]})
        self.assertEqual(second["extra_config"]["version"], 2)
        # 自带代码仓 7，不指定版本 → 用 7 的默认 v4
        steps = pt.validate_steps([ROLLOUT, dict(REFORMAT, overrides={"code_repo_id": 7})])
        second = _expand(steps, input_of=inputs, first_repo_id=1,
                         repo_of=lambda rid: {"tar": "/r.tar", "main_python_file": "r.py"})["steps"][1]
        self.assertEqual(second["params"], {"formats": ["panguml"], "min_actf": 2})
        self.assertEqual(second["extra_config"]["version"], 4)
        # 第一步没选代码仓：两步都没有 input，不写 extra_config
        steps = pt.validate_steps([ROLLOUT, REFORMAT])
        for st in _expand(steps, input_of=inputs)["steps"]:
            self.assertEqual(st["params"], {})
            self.assertNotIn("extra_config", st)
        # 指定的版本不存在 / 没代码仓却指定版本 → 报错
        steps = pt.validate_steps([ROLLOUT, dict(REFORMAT, overrides={"input_version": 9})])
        with self.assertRaises(pt.PipelineTemplateError) as ctx:
            _expand(steps, input_of=inputs, first_repo_id=1)
        self.assertIn("v9", str(ctx.exception))
        with self.assertRaises(pt.PipelineTemplateError) as ctx:
            _expand(steps, input_of=inputs)
        self.assertIn("没有选代码仓", str(ctx.exception))

    def test_input_content_still_validated(self):
        inputs = _inputs({(1, 1): "formats: [csv]\n", (1, 2): "- x\n"})
        for v in (1, 2):
            steps = pt.validate_steps([ROLLOUT, dict(REFORMAT, overrides={"input_version": v})])
            with self.assertRaises(pt.PipelineTemplateError):
                _expand(steps, input_of=inputs, first_repo_id=1)

    def test_hive_parses_extra_config(self):
        inputs = _inputs({(1, 3): "formats: [roller]\n"}, defaults={1: 3})
        pipe = _expand(pt.validate_steps([ROLLOUT, REFORMAT]), input_of=inputs, first_repo_id=1)
        parsed = _hive_pipeline().parse_pipeline(pipe, default_tar="/a.tar", default_python_file="m.py")
        self.assertEqual((parsed[1].extra_config, parsed[1].extra_config_version),
                         ("formats: [roller]\n", 3))

    def test_overrides_yaml(self):
        steps = pt.validate_steps([dict(ROLLOUT, overrides={"timeout": 60},
                                        overrides_yaml="model_id: glm-5\ntimeout: 1"), REFORMAT])
        self.assertEqual(steps[0]["overrides"], {"model_id": "glm-5", "timeout": 60})
        self.assertNotIn("overrides_yaml", steps[0])
        with self.assertRaises(pt.PipelineTemplateError):
            pt.validate_steps([dict(ROLLOUT, overrides_yaml="model_api_key: sk-x"), REFORMAT])

    def test_parse_input_yaml(self):
        self.assertEqual(pt.parse_input_yaml(""), {})
        self.assertEqual(pt.parse_input_yaml("a: 1\nb: [x]"), {"a": 1, "b": ["x"]})
        for bad in ("- a", "a: ["):
            with self.assertRaises(pt.PipelineTemplateError):
                pt.parse_input_yaml(bad)


class RestoreTest(unittest.TestCase):
    """restore 作为第一步：跳过 rollout，把 OBS 上已有的轨迹交给 reformat。"""

    def test_validate_restore_first(self):
        steps = pt.validate_steps([RESTORE, {"type": "reformat"}])
        self.assertEqual(steps[0]["sandbox"], "new")
        self.assertEqual(steps[1]["inputs"], {
            "task_root": "restore.task_root", "stats": "restore.stats",
            "proxy_logs": "restore.proxy_logs"}, "reformat 的缺省连线应改连到第一步")
        with self.assertRaises(pt.PipelineTemplateError) as ctx:
            pt.validate_steps([ROLLOUT, RESTORE])
        self.assertIn("只能作为第一步", str(ctx.exception))
        with self.assertRaises(pt.PipelineTemplateError) as ctx:
            pt.validate_steps([dict(RESTORE, overrides={"model_id": "m"}), REFORMAT])
        self.assertIn("不使用参数", str(ctx.exception))

    def test_expand_restore_and_hive_parses_it(self):
        steps = pt.validate_steps([RESTORE, REFORMAT])
        pipe = _expand(
            steps, main_code_tar="/code/openclaw-task.tar", main_python_file="harness_automation.py",
            traj_save_path="cc_trajs/traj_new", source_traj_path="obs://bkt/cc_trajs/traj_old/")
        first, second = pipe["steps"]
        self.assertEqual(first["type"], "restore")
        self.assertFalse(first["harness_start"])
        self.assertEqual(first["params"], {"source_traj_path": "cc_trajs/traj_old"})
        self.assertEqual(first["code"]["tar"], "/code/openclaw-task.tar")
        self.assertEqual(second["code"]["same_as"], "restore")

        parsed = _hive_pipeline().parse_pipeline(
            pipe, default_tar="/code/openclaw-task.tar", default_python_file="harness_automation.py")
        self.assertTrue(parsed[0].is_restore)
        self.assertEqual(parsed[1].inputs["stats"], "restore.stats")

    def test_form_source_traj_path(self):
        steps = pt.validate_steps([RESTORE, REFORMAT])
        pipe = _expand(steps, traj_save_path="cc_trajs/new", source_traj_path="cc_trajs/old")
        self.assertEqual(pipe["steps"][0]["params"], {"source_traj_path": "cc_trajs/old"})
        # 新建任务页填的优先于 input.yaml 里的同名键
        inputs = _inputs({(1, 1): "source_traj_path: cc_trajs/from_yaml\n"}, defaults={1: 1})
        pipe = _expand(steps, traj_save_path="cc_trajs/new", source_traj_path="cc_trajs/old",
                       input_of=inputs, first_repo_id=1)
        self.assertEqual(pipe["steps"][0]["params"], {"source_traj_path": "cc_trajs/old"})
        # 第一步不是 restore 时填了源路径：报错，不静默忽略
        with self.assertRaises(pt.PipelineTemplateError) as ctx:
            _expand(pt.validate_steps([ROLLOUT, REFORMAT]), source_traj_path="cc_trajs/old")
        self.assertIn("源轨迹保存路径", str(ctx.exception))

    def test_expand_restore_source_checks(self):
        steps = pt.validate_steps([RESTORE, REFORMAT])
        for src, needle in (("", "源轨迹保存路径"), ("  ", "源轨迹保存路径"),
                            ("obs://bkt/cc_trajs/same/", "覆盖源轨迹")):
            with self.assertRaises(pt.PipelineTemplateError) as ctx:
                _expand(steps, traj_save_path="cc_trajs/same", source_traj_path=src)
            self.assertIn(needle, str(ctx.exception))


class SummarizeTest(unittest.TestCase):
    def test_latest_record_wins(self):
        lines = [json.dumps(r) for r in [
            {"config_name": "a.json", "step_id": "rollout", "decision": "pass", "elapsed": 10},
            {"config_name": "a.json", "step_id": "reformat", "decision": "error", "error_code": "P002"},
            {"config_name": "a.json", "step_id": "reformat", "decision": "pass", "elapsed": 2},  # 重跑
            {"config_name": "b.json", "step_id": "rollout", "decision": "error", "error_code": "T001"},
            {"config_name": "b.json", "step_id": "reformat", "decision": "skipped"},
        ]] + ["not json", ""]
        out = {s["step_id"]: s for s in pt.summarize_steps_jsonl(lines, ["rollout", "reformat"])}
        self.assertEqual((out["rollout"]["pass"], out["rollout"]["error"]), (1, 1))
        self.assertEqual(out["rollout"]["error_codes"], {"T001": 1})
        self.assertEqual((out["reformat"]["pass"], out["reformat"]["skipped"]), (1, 1))
        self.assertEqual(out["reformat"]["error_codes"], {})
        self.assertEqual(out["reformat"]["pass_rate"], 0.5)

    def test_internal_markers_ignored(self):
        lines = [json.dumps({"config_name": "a.json", "step_id": "_upload", "decision": "pass"})]
        self.assertEqual(pt.summarize_steps_jsonl(lines), [])


class CreateInstanceWithTemplateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        # task_data.db 缺省放在主库同级的 database/ 下，也落在临时目录里。
        self._old = (settings.DB_PATH, settings.INSTANCE_DIR)
        settings.DB_PATH = os.path.join(self._tmp.name, "test.db")
        settings.INSTANCE_DIR = os.path.join(self._tmp.name, "instances")
        os.makedirs(settings.INSTANCE_DIR)
        db.init_db()
        with db.get_connection() as conn:
            conn.execute("INSERT INTO users (username, hashed_password, role) VALUES ('op1','x','operator')")

        from api.routers import pipeline_templates as router_mod
        app = FastAPI()
        app.include_router(router_mod.router)
        app.include_router(router_mod.instance_router)
        from api.routers import code_repos as code_repos_mod
        app.include_router(code_repos_mod.router)
        self.client = TestClient(app)
        self.headers = {"Authorization": f"Bearer {create_access_token({'sub': 'op1'})}"}

    def tearDown(self):
        settings.DB_PATH, settings.INSTANCE_DIR = self._old
        self._tmp.cleanup()

    def test_template_crud_and_create_instance(self):
        r = self.client.get("/api/pipeline-templates/step-types", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        self.assertEqual({t["type"] for t in r.json()}, {"rollout", "restore", "reformat"})

        bad = self.client.post("/api/pipeline-templates", headers=self.headers, json={
            "name": "bad", "steps": [ROLLOUT, dict(REFORMAT, overrides={"image_name": "x"})]})
        self.assertEqual(bad.status_code, 400)

        r = self.client.post("/api/pipeline-templates", headers=self.headers, json={
            "name": "rollout+reformat",
            "steps": [dict(ROLLOUT, overrides={"model_id": "override-model"}), REFORMAT]})
        self.assertEqual(r.status_code, 200, r.text)
        tpl_id = r.json()["id"]

        from api.models.instance import InstanceCreate
        from api.routers.instances import create_instance_impl
        req = InstanceCreate(name="t", task_name="pipe", harness_type="openclaw",
                             model_id="form-model", model_base_url="http://127.0.0.1:9/v1",
                             model_api_key="sk-test", pipeline_template_id=tpl_id)
        info = asyncio.run(create_instance_impl(req, created_by="op1"))

        cfg = OmegaConf.to_container(OmegaConf.load(
            os.path.join(settings.INSTANCE_DIR, info.id, "config.yaml")), resolve=True)
        pipe = cfg["run_config"]["pipeline"]
        self.assertEqual([s["id"] for s in pipe["steps"]], ["rollout", "reformat"])
        self.assertEqual(pipe["steps"][0]["code"]["tar"], cfg["run_config"]["task"]["main_code_tar"])
        self.assertEqual(pipe["steps"][0]["step_env"]["HIVE_SKIP_INLINE_EXPORT"], "1")

        with db.get_connection() as conn:
            row = conn.execute("SELECT create_params FROM task_instances WHERE id=?", (info.id,)).fetchone()
        cp = json.loads(row["create_params"])
        self.assertEqual(cp["model_id"], "override-model", "rollout 覆盖应改写请求")
        self.assertEqual(cp["pipeline_template_name"], "rollout+reformat")
        self.assertEqual(cp["pipeline"], pipe)

        # 实例按步汇总：没有 steps.jsonl 时各步计数为 0
        r = self.client.get(f"/api/instances/{info.id}/steps", headers=self.headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["enabled"])
        self.assertEqual([s["step_id"] for s in r.json()["steps"]], ["rollout", "reformat"])

    def test_repo_input_versions_and_create_instance(self):
        bad = self.client.post("/api/code-repos", headers=self.headers, json={
            "name": "openclaw-task", "version": "bad", "obs_path": "obs://b/x/openclaw-task/",
            "input_yaml": "- not a mapping"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn("键值映射", bad.json()["detail"])
        r = self.client.post("/api/code-repos", headers=self.headers, json={
            "name": "openclaw-task", "version": "reformat-test", "obs_path": "obs://b/x/openclaw-task/",
            "main_python_file": "scripts/step_reformat.py",
            "input_yaml": "formats: [roller, panguml]\nmin_actf: 1\n"})
        self.assertEqual(r.status_code, 200, r.text)
        repo_id = r.json()["id"]
        # 建仓时带的 input.yaml 成为 v1 且是默认版本
        self.assertEqual((r.json()["default_input_version"], r.json()["input_version_count"]), (1, 1))

        r = self.client.post(f"/api/code-repos/{repo_id}/inputs", headers=self.headers,
                             json={"content": "formats: [roller]\nmin_actf: 2\n", "note": "只要 roller"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["version"], r.json()["is_default"]), (2, False))

        r = self.client.post("/api/pipeline-templates", headers=self.headers, json={
            "name": "own-reformat-repo",
            "steps": [ROLLOUT, {"id": "reformat", "type": "reformat",
                                "overrides": {"code_repo_id": repo_id, "input_version": 2}}]})
        self.assertEqual(r.status_code, 200, r.text)
        tpl_id = r.json()["id"]

        from api.models.instance import InstanceCreate
        from api.routers.instances import create_instance_impl
        req = InstanceCreate(name="t", task_name="pipe2", harness_type="openclaw",
                             model_id="m", model_base_url="http://127.0.0.1:9/v1", model_api_key="sk-test",
                             pipeline_template_id=tpl_id,
                             step_params={"reformat": {"formats": ["panguml"]}})   # 旧字段：被忽略
        info = asyncio.run(create_instance_impl(req, created_by="op1"))

        def step_of(iid):
            cfg = OmegaConf.to_container(OmegaConf.load(
                os.path.join(settings.INSTANCE_DIR, iid, "config.yaml")), resolve=True)
            return cfg["run_config"]["pipeline"]["steps"][1]
        step = step_of(info.id)
        self.assertEqual(step["params"], {"formats": ["roller"], "min_actf": 2})
        self.assertEqual(step["extra_config"]["version"], 2)
        self.assertIn("min_actf: 2", step["extra_config"]["content"])
        self.assertEqual(step["code"]["main_python_file"], "scripts/step_reformat.py")

        # 默认版本改成 v1、模板改成不指定版本：新实例拿 v1；已建实例的快照不变
        r = self.client.patch(f"/api/code-repos/{repo_id}", headers=self.headers,
                              json={"default_input_version": 1})
        self.assertEqual(r.status_code, 200, r.text)
        self.client.put(f"/api/pipeline-templates/{tpl_id}", headers=self.headers, json={
            "steps": [ROLLOUT, {"id": "reformat", "type": "reformat",
                                "overrides": {"code_repo_id": repo_id}}]})
        info2 = asyncio.run(create_instance_impl(req.model_copy(update={"task_name": "pipe3"}),
                                                 created_by="op1"))
        self.assertEqual(step_of(info2.id)["extra_config"]["version"], 1)
        self.assertEqual(step_of(info.id)["extra_config"]["version"], 2)
        # 实例详情的步骤列表：每步代码仓 / input 版本（快照）
        cfg = self.client.get(f"/api/instances/{info.id}/steps", headers=self.headers).json()["config"]
        self.assertEqual([(c["id"], c["input_version"]) for c in cfg], [("rollout", None), ("reformat", 2)])
        self.assertEqual(cfg[1]["code_repo"], "openclaw-task / reformat-test")

        # 版本接口：列表倒序、详情带内容、默认版本必须存在
        r = self.client.get(f"/api/code-repos/{repo_id}/inputs", headers=self.headers)
        self.assertEqual([(v["version"], v["is_default"]) for v in r.json()], [(2, False), (1, True)])
        self.assertNotIn("content", {k for k, v in r.json()[0].items() if v is not None})
        r = self.client.get(f"/api/code-repos/{repo_id}/inputs/2", headers=self.headers)
        self.assertEqual(r.json()["note"], "只要 roller")
        r = self.client.patch(f"/api/code-repos/{repo_id}", headers=self.headers,
                              json={"default_input_version": 9})
        self.assertEqual(r.status_code, 400)
        r = self.client.post(f"/api/code-repos/{repo_id}/inputs", headers=self.headers,
                             json={"content": "a: ["})
        self.assertEqual(r.status_code, 400)

    def test_create_instance_with_restore(self):
        r = self.client.post("/api/pipeline-templates", headers=self.headers,
                             json={"name": "restore+reformat", "steps": [RESTORE, REFORMAT]})
        self.assertEqual(r.status_code, 200, r.text)
        tpl_id = r.json()["id"]

        from fastapi import HTTPException
        from api.models.instance import InstanceCreate
        from api.routers.instances import create_instance_impl
        common = dict(name="t", task_name="re", harness_type="claude-code", model_id="m",
                      model_base_url="http://127.0.0.1:9/v1", model_api_key="sk-test",
                      pipeline_template_id=tpl_id)
        same = InstanceCreate(**common, traj_save_path="cc_trajs/traj_old",
                              source_traj_path="cc_trajs/traj_old")
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(create_instance_impl(same, created_by="op1"))
        self.assertEqual(ctx.exception.status_code, 400)

        req = InstanceCreate(**common, traj_save_path="cc_trajs/traj_new",
                             source_traj_path="obs://bkt/cc_trajs/traj_old/")
        info = asyncio.run(create_instance_impl(req, created_by="op1"))
        cfg = OmegaConf.to_container(OmegaConf.load(
            os.path.join(settings.INSTANCE_DIR, info.id, "config.yaml")), resolve=True)
        first = cfg["run_config"]["pipeline"]["steps"][0]
        self.assertEqual((first["id"], first["harness_start"]), ("restore", False))
        self.assertEqual(first["params"]["source_traj_path"], "cc_trajs/traj_old")
        self.assertEqual(cfg["run_config"]["obs"]["traj_save_path"], "cc_trajs/traj_new")
        with db.get_connection() as conn:
            row = conn.execute("SELECT create_params FROM task_instances WHERE id=?", (info.id,)).fetchone()
        self.assertEqual(json.loads(row["create_params"])["source_traj_path"], "cc_trajs/traj_old",
                         "快照保存去桶前缀后的值，复制实例时回填")

        no_tpl = InstanceCreate(name="t", task_name="re2", source_traj_path="cc_trajs/traj_old")
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(create_instance_impl(no_tpl, created_by="op1"))
        self.assertIn("流水线模板", ctx.exception.detail)

    def test_legacy_input_yaml_migrated(self):
        """旧版单份 input_yaml 启动时迁成 v1 并设为默认；重复跑不会再加版本。"""
        with db.get_connection() as conn:
            conn.execute("INSERT INTO code_repos (name, version, obs_path, input_yaml, created_by) "
                         "VALUES ('legacy', 'v1', 'obs://b/l/', 'formats: [roller]', 'op1')")
            rid = conn.execute("SELECT id FROM code_repos WHERE name='legacy'").fetchone()[0]
            self.assertEqual(db.migrate_code_repo_inputs(conn), 1)
            self.assertEqual(db.migrate_code_repo_inputs(conn), 0)
            row = conn.execute("SELECT default_input_version FROM code_repos WHERE id=?", (rid,)).fetchone()
            self.assertEqual(row[0], 1)
            n = conn.execute("SELECT COUNT(*) FROM code_repo_inputs WHERE repo_id=?", (rid,)).fetchone()[0]
            self.assertEqual(n, 1)

    def test_repo_workspace_endpoints(self):
        from unittest import mock
        from api.services import code_repo_sync
        r = self.client.post("/api/code-repos", headers=self.headers, json={
            "name": "openclaw-task", "version": "ws", "obs_path": "obs://b/x/openclaw-task/",
            "input_yaml": "formats: [roller]\n"})
        repo_id = r.json()["id"]
        self.assertEqual(self.client.get(f"/api/code-repos/{repo_id}", headers=self.headers).json()["version"], "ws")

        code_dir = os.path.join(self._tmp.name, "code")
        root = os.path.join(code_dir, "src", "openclaw-task", "ws", "openclaw-task")
        os.makedirs(os.path.join(root, "scripts"))
        os.makedirs(os.path.join(root, ".git"))
        with open(os.path.join(root, "scripts", "step_reformat.py"), "w") as f:
            f.write("print('hi')\n")
        with open(os.path.join(root, "blob.bin"), "wb") as f:
            f.write(b"\x00\x01")
        os.symlink("/etc", os.path.join(root, "etc_link"))
        with mock.patch.object(code_repo_sync, "_code_dir", lambda: code_dir):
            r = self.client.get(f"/api/code-repos/{repo_id}/files", headers=self.headers)
            self.assertEqual(r.status_code, 200, r.text)
            names = [i["name"] for i in r.json()["items"]]
            self.assertEqual(names[0], "scripts")          # 目录在前
            self.assertNotIn(".git", names)
            r = self.client.get(f"/api/code-repos/{repo_id}/file", headers=self.headers,
                                params={"path": "scripts/step_reformat.py"})
            self.assertEqual(r.json()["content"], "print('hi')\n")
            r = self.client.get(f"/api/code-repos/{repo_id}/file", headers=self.headers, params={"path": "blob.bin"})
            self.assertTrue(r.json()["binary"])
            for bad in ("../../../../etc/passwd", "etc_link/passwd", "/etc/passwd"):
                r = self.client.get(f"/api/code-repos/{repo_id}/file", headers=self.headers, params={"path": bad})
                self.assertIn(r.status_code, (400, 404), bad)
                self.assertNotIn("root:", r.text)
            r = self.client.get(f"/api/code-repos/{repo_id}/file", headers=self.headers, params={"path": ".git/config"})
            self.assertEqual(r.status_code, 404)

        # 未下载：404 + 提示
        with mock.patch.object(code_repo_sync, "_code_dir", lambda: os.path.join(self._tmp.name, "none")):
            r = self.client.get(f"/api/code-repos/{repo_id}/files", headers=self.headers)
            self.assertEqual(r.status_code, 404)

        # 校验：语法错 / schema 错 / 通过
        v = lambda c: self.client.post(f"/api/code-repos/{repo_id}/inputs/validate", headers=self.headers,
                                       json={"content": c}).json()
        self.assertFalse(v("a: [1")["ok"])
        bad = v("formats: [csv]\n")
        self.assertFalse(bad["ok"])
        self.assertIn("reformat", bad["error"])
        good = v("formats: [roller, panguml]\nmin_actf: 2\n")
        self.assertTrue(good["ok"], good)
        self.assertEqual([k["key"] for k in good["keys"]], ["formats", "min_actf"])
        self.assertEqual(next(s for s in good["steps"] if s["type"] == "reformat")["used"], ["formats"])

        # 版本对比
        self.client.post(f"/api/code-repos/{repo_id}/inputs", headers=self.headers,
                         json={"content": "formats: [roller, panguml]\nextra: 1\n"})
        d = self.client.get(f"/api/code-repos/{repo_id}/inputs-diff", headers=self.headers,
                            params={"a": 1, "b": 2}).json()
        self.assertEqual((d["added"], d["removed"]), (2, 1))
        self.assertEqual([l["type"] for l in d["lines"]], ["del", "add", "add"])
        r = self.client.get(f"/api/code-repos/{repo_id}/inputs-diff", headers=self.headers, params={"a": 1, "b": 9})
        self.assertEqual(r.status_code, 404)

    def test_disabled_template_rejected(self):
        r = self.client.post("/api/pipeline-templates", headers=self.headers,
                             json={"name": "x", "steps": [ROLLOUT, REFORMAT]})
        tpl_id = r.json()["id"]
        self.client.put(f"/api/pipeline-templates/{tpl_id}", headers=self.headers, json={"enabled": False})

        from fastapi import HTTPException
        from api.models.instance import InstanceCreate
        from api.routers.instances import create_instance_impl
        req = InstanceCreate(name="t", task_name="pipe", pipeline_template_id=tpl_id)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(create_instance_impl(req, created_by="op1"))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("停用", ctx.exception.detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
