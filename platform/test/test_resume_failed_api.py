# -*- coding: utf-8 -*-
"""断点续跑平台端点回归测试（TKT-0227 · AC4/AC6，unittest，无 pytest 依赖）。

覆盖：
  1. 端点分支（AC4）：404 / 非 openclaw 400『暂不支持自动定位』/ running+pid 400 /
     preparing 400 / completed+manifest 已存在 400 / 无失败任务 400
  2. 后台 worker（AC4）：obsutil 桩拉取 → 定位 → 快照落 resume/<config_name>.json →
     manifest 恰三字段逐字段断言 → last_turn 回填 → 拉起 hive --resume（Popen 桩）→
     running/pid 回填；无任务定位成功 → 回退 prev_status + error_summary
  3. 端点立即返回（定位在后台任务内）
  4. last_turn 列（AC6）：旧库 migrate 补列 / upsert 幂等 / _sync_task_records
     UPSERT 不清零 / 非续跑实例恒 NULL

隔离性（重要，同 test_external_validation 先例）：
  - 进程级 DB_PATH 指临时 sqlite，测试绝不动生产库；
  - settings.OBSUTIL_PATH 指向本目录生成的假 obsutil（把 obs://<bucket>/<path> 映射到
    FAKE_OBS_ROOT 本地 fixture 目录），绝不真连 OBS；
  - subprocess.Popen 桩掉，绝不真正拉起 hive.py。

运行：
  cd openclaw-hive/platform && python3 -m unittest discover -s test -p 'test_resume_failed_api.py' -v
"""
import asyncio
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
import uuid

# 先设环境再 import api.*：settings 在 import 时读一次 DB_PATH
_TMP = tempfile.mkdtemp(prefix="hive_resume_api_test_")
os.environ["DB_PATH"] = os.path.join(_TMP, "hive.db")

_PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PLATFORM_DIR not in sys.path:
    sys.path.insert(0, _PLATFORM_DIR)

from omegaconf import OmegaConf          # noqa: E402
from fastapi import HTTPException        # noqa: E402
from api.core.database import init_db, get_connection   # noqa: E402
from api.core.config import settings     # noqa: E402
from api.routers import instances as inst_mod   # noqa: E402

# 全量 discover 下 api.* 可能已被先导入的模块（test_external_validation）按其临时
# DB_PATH 初始化过, 且其 tearDownModule 会删自己的目录 —— 显式把 DB_PATH 重指到
# 本文件的临时库, 保证本模块用例与其它模块互不串库。
settings.DB_PATH = os.environ["DB_PATH"]
init_db()

_RUN_ID = "20261112_103012_ab12cd"
_CONFIG_STEM = "00001_t1"
_CONFIG_NAME = f"{_CONFIG_STEM}.json"

# session jsonl（事件流格式）: 轮1完成、轮2只有 user（中断）→ k=1
_SESSION_LINES = [
    {"type": "user/message", "ts": 1.0, "runId": _RUN_ID,
     "data": {"turn": 1, "message": {"role": "user",
                                     "content": [{"type": "text", "text": "第一问"}]}}},
    {"type": "assistant/message", "ts": 1.1, "runId": _RUN_ID,
     "data": {"turn": 1, "step": 1,
              "message": {"role": "assistant",
                          "content": [{"type": "text", "text": "回复一"}]}}},
    {"type": "user/message", "ts": 2.0, "runId": _RUN_ID,
     "data": {"turn": 2, "message": {"role": "user",
                                     "content": [{"type": "text", "text": "第二问"}]}}},
]
_SNAPSHOT = {"query": "第一问", "agent_name": "assistant1",
             "turns": [{"turn": 1, "user_input": "第一问", "agent_content": "回复一"}],
             "outcome": None, "evaluations": [], "session_name": "main",
             "simulator_state": {"messages": []}}

FAKE_OBSUTIL = os.path.join(_TMP, "fake_obsutil.py")
FAKE_OBS_ROOT = os.path.join(_TMP, "obsroot")


def _write_fake_obsutil() -> None:
    """生成假 obsutil：obs://<bucket>/<path> → FAKE_OBS_ROOT/<path> 的本地 cp。"""
    script = (
        "#!/usr/bin/env python3\n"
        "import os, shutil, sys\n"
        "args = sys.argv[1:]\n"
        "if len(args) >= 3 and args[0] == 'cp':\n"
        "    src, dest = args[1], args[2]\n"
        "    key = src[len('obs://'):] if src.startswith('obs://') else src\n"
        "    fail = os.environ.get('FAKE_OBS_FAIL_SUBSTR') or ''\n"
        "    if fail and fail in key:\n"
        "        sys.exit(9)  # 模拟指定子树拉取失败\n"
        "    parts = key.split('/', 1)\n"
        "    rel = parts[1] if len(parts) > 1 else ''\n"
        "    local = os.path.join(os.environ['FAKE_OBS_ROOT'], rel)\n"
        "    target = os.path.join(dest, os.path.basename(src.rstrip('/')))\n"
        "    if os.path.isdir(local):\n"
        "        shutil.copytree(local, target, dirs_exist_ok=True)\n"
        "        sys.exit(0)\n"
        "    if os.path.isfile(local):\n"
        "        os.makedirs(dest, exist_ok=True)\n"
        "        shutil.copyfile(local, target)\n"
        "        sys.exit(0)\n"
        "    sys.exit(9)  # 源不存在, 模拟 obsutil 失败\n"
        "sys.exit(1)\n"
    )
    with open(FAKE_OBSUTIL, "w", encoding="utf-8") as f:
        f.write(script)
    os.chmod(FAKE_OBSUTIL, os.stat(FAKE_OBSUTIL).st_mode | stat.S_IEXEC)


_write_fake_obsutil()


def _seed_obs_fixture() -> None:
    """OBS fixture: trajs/jobx/<stem>/agents/** + logs/trajectories/<rid>/main.json。"""
    base = os.path.join(FAKE_OBS_ROOT, "trajs", "jobx", _CONFIG_STEM)
    session = os.path.join(base, "agents", "assistant1", "sessions", "main.jsonl")
    os.makedirs(os.path.dirname(session), exist_ok=True)
    with open(session, "w", encoding="utf-8") as f:
        for line in _SESSION_LINES:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    snap = os.path.join(base, "logs", "trajectories", _RUN_ID, "main.json")
    os.makedirs(os.path.dirname(snap), exist_ok=True)
    with open(snap, "w", encoding="utf-8") as f:
        json.dump(_SNAPSHOT, f, ensure_ascii=False)


_seed_obs_fixture()


# DSH sessions 的 OBS 布局：<base>/logs/dsh_harness/home/sessions/<agent>/<base_session>_<run_id>/...
# _SNAPSHOT 的 session_name="main"，故目录名 = main_<run_id>。
_DSH_SESSION_DIR = f"main_{_RUN_ID}"


def _dsh_sessions_path(agent: str = "assistant1") -> str:
    return os.path.join(
        FAKE_OBS_ROOT, "trajs", "jobx", _CONFIG_STEM,
        "logs", "dsh_harness", "home", "sessions", agent, _DSH_SESSION_DIR,
    )


def _seed_dsh_sessions(turn_ends: int = 1, agent: str = "assistant1") -> str:
    """写入一份可支撑 native 的 raw session.jsonl（header id + N 个 turn/end）。"""
    path = os.path.join(_dsh_sessions_path(agent), "--cwd--", "enc", "session.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = [json.dumps({"type": "session", "id": f"{agent}-{_DSH_SESSION_DIR}"})]
    lines += [json.dumps({"type": "turn/end", "turn": i}) for i in range(1, turn_ends + 1)]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def _remove_dsh_sessions(agent: str = "assistant1") -> None:
    shutil.rmtree(os.path.join(FAKE_OBS_ROOT, "trajs", "jobx", _CONFIG_STEM,
                               "logs", "dsh_harness"), ignore_errors=True)


class ResumeFailedApiEnv:
    """每个用例一套：实例目录 + config.yaml + task_instances 行 + 观测点还原。"""

    def __init__(self, testcase, harness_type="openclaw", status="finished",
                 failed_names=(_CONFIG_NAME,), complete_names=(),
                 with_task_records=True):
        self.tc = testcase
        self.iid = f"res_{uuid.uuid4().hex[:8]}"
        self.dir = os.path.join(_TMP, self.iid)
        os.makedirs(os.path.join(self.dir, "configs"), exist_ok=True)
        os.makedirs(os.path.join(self.dir, "outputs", "config"), exist_ok=True)
        cfg = {
            "global": {"controlplane_base_url": "http://127.0.0.1:1/"},
            "s3": {"bucket_name": "obs://fake-bucket", "endpoint": ""},
            "run_config": {
                "harness_type": harness_type,
                "task": {
                    "task_input_path": os.path.join(self.dir, "configs"),
                    "task_output_path": os.path.join(self.dir, "outputs"),
                },
                "obs": {"traj_save_path": "trajs/jobx"},
            },
        }
        self.config_path = os.path.join(self.dir, "config.yaml")
        OmegaConf.save(OmegaConf.create(cfg), self.config_path)
        _write_task = os.path.join(self.dir, "configs", _CONFIG_NAME)
        with open(_write_task, "w", encoding="utf-8") as f:
            json.dump({"queries": [{"agent_name": "assistant1", "text": "q"}]}, f)

        with open(os.path.join(self.dir, "outputs", "config", "failed.jsonl"), "w") as f:
            for n in failed_names:
                f.write(n + "\n")
        with open(os.path.join(self.dir, "outputs", "config", "complete.jsonl"), "w") as f:
            for n in complete_names:
                f.write(n + "\n")

        cp = json.dumps({"harness_type": harness_type})
        pid = 4242 if status == "running" else None
        with get_connection() as conn:
            conn.execute(
                "INSERT INTO task_instances (id,name,config_path,status,created_by,"
                "total_tasks,concurrent_num,create_params,pid) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (self.iid, "job", self.config_path, status, "tester", 3, 1, cp, pid))
            if with_task_records:
                for n in failed_names:
                    if n in complete_names:
                        continue
                    conn.execute(
                        "INSERT INTO task_records (instance_id, config_name, status,"
                        " error_code, error_category) "
                        "VALUES (?,?,?,?,?)",
                        (self.iid, n, "任务异常", "T007", "T"))
                for n in complete_names:
                    conn.execute(
                        "INSERT INTO task_records (instance_id, config_name, status) "
                        "VALUES (?,?,'任务成功')", (self.iid, n))

    def output_dir(self) -> str:
        return os.path.join(self.dir, "outputs", "config")

    def db_row(self) -> dict:
        with get_connection() as conn:
            row = conn.execute("SELECT * FROM task_instances WHERE id=?",
                               (self.iid,)).fetchone()
        return dict(row)

    def cleanup(self):
        with get_connection() as conn:
            conn.execute("DELETE FROM task_records WHERE instance_id=?", (self.iid,))
            conn.execute("DELETE FROM task_instances WHERE id=?", (self.iid,))
        inst_mod._status_cache.pop(self.iid, None)


class _PopenStub:
    """_popen_hive 替身：记录 argv 并返回假 pid；raise_when 非空时抛异常（回退路径用）。"""

    def __init__(self, raise_when=None):
        self.argvs: list = []
        self.raise_when = raise_when

    def __call__(self, argv, env=None, log_file=None):
        self.argvs.append(argv)
        if self.raise_when is not None:
            raise self.raise_when
        return 4321


def _drain_endpoint(env, popen_stub, *, raise_when=None):
    """调端点 + 排干后台 worker。返回端点响应 dict。

    桩点 = inst_mod._popen_hive（不能桩全局 subprocess.Popen —— asyncio
    create_subprocess_exec 底层也用它, 假 obsutil 拉取会跟着坏）。
    """
    async def runner():
        orig = inst_mod._popen_hive
        inst_mod._popen_hive = popen_stub
        try:
            resp = await inst_mod.resume_failed(env.iid, user={"username": "t", "role": "operator"})
            for _ in range(200):
                await asyncio.sleep(0.02)
                st = env.db_row()["status"]
                if st in ("running", "finished", "failed"):
                    break
            await asyncio.sleep(0.05)   # worker 收尾
        finally:
            inst_mod._popen_hive = orig
        return resp
    return asyncio.run(runner())


class EndpointBranchTests(unittest.TestCase):
    """端点各分支状态码（AC4）。"""

    def setUp(self):
        self._orig_obsutil = settings.OBSUTIL_PATH
        settings.OBSUTIL_PATH = FAKE_OBSUTIL
        os.environ["FAKE_OBS_ROOT"] = FAKE_OBS_ROOT

    def tearDown(self):
        settings.OBSUTIL_PATH = self._orig_obsutil
        os.environ.pop("FAKE_OBS_ROOT", None)

    def test_404_unknown_instance(self):
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(inst_mod.resume_failed("no_such", user={"username": "t"}))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_non_openclaw_400(self):
        env = ResumeFailedApiEnv(self, harness_type="hermes")
        try:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(inst_mod.resume_failed(env.iid, user={"username": "t"}))
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("暂不支持自动定位", ctx.exception.detail)
        finally:
            env.cleanup()

    def test_running_with_live_pid_400(self):
        env = ResumeFailedApiEnv(self, status="running")
        try:
            # pid 4242 不存在 → _is_pid_running False → 不挡；改用进程内桩
            orig = inst_mod._is_pid_running
            inst_mod._is_pid_running = lambda pid: True
            try:
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(inst_mod.resume_failed(env.iid, user={"username": "t"}))
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertIn("正在运行", ctx.exception.detail)
            finally:
                inst_mod._is_pid_running = orig
        finally:
            env.cleanup()

    def test_preparing_400(self):
        env = ResumeFailedApiEnv(self, status="preparing")
        try:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(inst_mod.resume_failed(env.iid, user={"username": "t"}))
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("正在准备中", ctx.exception.detail)
        finally:
            env.cleanup()

    def test_completed_with_manifest_400(self):
        env = ResumeFailedApiEnv(self, status="completed")
        try:
            with open(os.path.join(env.output_dir(), "resume.json"), "w") as f:
                f.write("{}")
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(inst_mod.resume_failed(env.iid, user={"username": "t"}))
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("已全部续跑过", ctx.exception.detail)
        finally:
            env.cleanup()

    def test_no_failed_tasks_400(self):
        # 唯一失败任务已出现在 complete.jsonl → 去重后无失败任务
        env = ResumeFailedApiEnv(self, failed_names=(_CONFIG_NAME,),
                                 complete_names=(_CONFIG_NAME,))
        try:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(inst_mod.resume_failed(env.iid, user={"username": "t"}))
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("没有失败任务可续跑", ctx.exception.detail)
        finally:
            env.cleanup()

    def test_endpoint_returns_immediately_with_preparing(self):
        """端点立即返回 preparing（定位在后台任务内），不阻塞请求。"""
        env = ResumeFailedApiEnv(self)
        launched: list = []

        async def slow_worker(iid, inst, prev, names):
            launched.append(iid)
            await asyncio.sleep(5)

        orig = inst_mod._resume_failed_worker
        inst_mod._resume_failed_worker = slow_worker

        async def runner():
            resp = await inst_mod.resume_failed(env.iid, user={"username": "t", "role": "operator"})
            # 端点调用返回时后台 worker 尚未获得控制权（定位确在后台任务内）
            self.assertEqual(resp["status"], "preparing")
            self.assertEqual(launched, [])
            self.assertEqual(env.db_row()["status"], "preparing")
            await asyncio.sleep(0.05)   # 排干: 后台任务此刻才启动
            self.assertEqual(launched, [env.iid])

        try:
            asyncio.run(runner())
        finally:
            inst_mod._resume_failed_worker = orig
            env.cleanup()


class ResumeWorkerFlowTests(unittest.TestCase):
    """后台 worker 全流程（AC4）：定位 → 产物 → 拉起 → 状态回填 / 失败回退。"""

    def setUp(self):
        self._orig_obsutil = settings.OBSUTIL_PATH
        settings.OBSUTIL_PATH = FAKE_OBSUTIL
        os.environ["FAKE_OBS_ROOT"] = FAKE_OBS_ROOT

    def tearDown(self):
        settings.OBSUTIL_PATH = self._orig_obsutil
        os.environ.pop("FAKE_OBS_ROOT", None)

    def test_full_flow_produces_manifest_snapshot_last_turn_and_launch(self):
        env = ResumeFailedApiEnv(self)
        popen = _PopenStub()
        try:
            resp = _drain_endpoint(env, popen)
            self.assertEqual(resp["status"], "preparing")

            row = env.db_row()
            self.assertEqual(row["status"], "running")
            self.assertEqual(row["pid"], 4321)

            # 拉起命令 = hive.py --config <cfg> --resume
            self.assertEqual(len(popen.argvs), 1)
            argv = popen.argvs[0]
            self.assertEqual(argv[-1], "--resume")
            self.assertEqual(argv[-3], "--config")
            self.assertTrue(argv[-2].endswith("config.yaml"))

            # manifest 恰三字段逐字段断言（工单批复布局）
            manifest_path = os.path.join(env.output_dir(), "resume.json")
            with open(manifest_path, encoding="utf-8") as f:
                manifest = json.load(f)
            self.assertEqual(set(manifest.keys()), {_CONFIG_NAME})
            entry = manifest[_CONFIG_NAME]
            self.assertEqual(set(entry.keys()),
                             {"run_id", "resume_from_turn", "snapshot_path"})
            self.assertEqual(entry["run_id"], _RUN_ID)
            self.assertEqual(entry["resume_from_turn"], 2)   # k=1 → 2
            self.assertTrue(os.path.isabs(entry["snapshot_path"]))

            # 快照正文原样拷贝到 resume/<config_name>.json
            snap_path = os.path.join(env.output_dir(), "resume", _CONFIG_NAME)
            self.assertTrue(os.path.isfile(snap_path))
            with open(snap_path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), _SNAPSHOT)
            self.assertEqual(entry["snapshot_path"], os.path.abspath(snap_path))

            # last_turn = resume_from_turn - 1 = 1
            with get_connection() as conn:
                tr = conn.execute(
                    "SELECT last_turn FROM task_records WHERE instance_id=? AND config_name=?",
                    (env.iid, _CONFIG_NAME)).fetchone()
            self.assertEqual(tr["last_turn"], 1)

            # staging 目录保留（排障证据）
            self.assertTrue(os.path.isdir(
                os.path.join(env.dir, "resume_locate", _CONFIG_STEM)))
        finally:
            env.cleanup()

    def test_dsh_full_flow_uses_trajectory_snapshot(self):
        """DSH：拉 trajectories + sessions，判定 native 并产出 4 字段 manifest（Phase 2）。"""
        env = ResumeFailedApiEnv(self, harness_type="dsh")
        popen = _PopenStub()
        _seed_dsh_sessions(turn_ends=1)   # k=1 → native
        try:
            _drain_endpoint(env, popen)
            row = env.db_row()
            self.assertEqual(row["status"], "running")
            self.assertEqual(len(popen.argvs), 1)
            self.assertEqual(popen.argvs[0][-1], "--resume")

            with open(os.path.join(env.output_dir(), "resume.json"), encoding="utf-8") as f:
                entry = json.load(f)[_CONFIG_NAME]
            self.assertEqual(entry["run_id"], _RUN_ID)
            self.assertEqual(entry["resume_from_turn"], 2)   # k=1 → 2
            self.assertEqual(entry["mode"], "native")
            snap_path = os.path.join(env.output_dir(), "resume", _CONFIG_NAME)
            with open(snap_path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), _SNAPSHOT)
        finally:
            _remove_dsh_sessions()
            env.cleanup()

    def test_dsh_without_sessions_selects_turn(self):
        """staging 无 sessions（例如镜像没落盘）→ mode=turn，仍能定位并拉起续跑。"""
        env = ResumeFailedApiEnv(self, harness_type="dsh")
        popen = _PopenStub()
        _remove_dsh_sessions()
        try:
            _drain_endpoint(env, popen)
            self.assertEqual(len(popen.argvs), 1)
            with open(os.path.join(env.output_dir(), "resume.json"), encoding="utf-8") as f:
                entry = json.load(f)[_CONFIG_NAME]
            self.assertEqual(entry["mode"], "turn")
        finally:
            env.cleanup()

    def test_dsh_sessions_pull_failure_is_best_effort(self):
        """sessions 拉取失败只降级 turn，不把任务判为落选。"""
        env = ResumeFailedApiEnv(self, harness_type="dsh")
        popen = _PopenStub()
        os.environ["FAKE_OBS_FAIL_SUBSTR"] = "dsh_harness/home/sessions"
        try:
            _drain_endpoint(env, popen)
            self.assertEqual(len(popen.argvs), 1)
            with open(os.path.join(env.output_dir(), "resume.json"), encoding="utf-8") as f:
                entry = json.load(f)[_CONFIG_NAME]
            self.assertEqual(entry["mode"], "turn")
        finally:
            os.environ.pop("FAKE_OBS_FAIL_SUBSTR", None)
            env.cleanup()

    def test_turn_fallback_manifest_only_native_failed(self):
        """回退只挑 native 且本轮仍失败的任务，并改写 mode=turn。"""
        manifest = {
            "a.json": {"run_id": "r", "resume_from_turn": 2,
                       "snapshot_path": "/x/a", "mode": "native"},
            "b.json": {"run_id": "r", "resume_from_turn": 2,
                       "snapshot_path": "/x/b", "mode": "native"},
            "c.json": {"run_id": "r", "resume_from_turn": 2,
                       "snapshot_path": "/x/c", "mode": "turn"},
        }
        out = inst_mod._build_turn_fallback_manifest(manifest, {"a.json", "c.json"})
        self.assertEqual(set(out), {"a.json"})
        self.assertEqual(out["a.json"]["mode"], "turn")
        self.assertEqual(out["a.json"]["snapshot_path"], "/x/a")

    def test_retry_native_failures_relaunches_as_turn(self):
        """watcher 回退：重写 resume.json 为 turn 并再次拉起 hive --resume。"""
        env = ResumeFailedApiEnv(self, harness_type="dsh")
        popen = _PopenStub()
        _remove_dsh_sessions()
        try:
            # 模拟首轮 native 续跑结束：manifest native + 该任务仍失败
            manifest = {_CONFIG_NAME: {
                "run_id": _RUN_ID, "resume_from_turn": 2,
                "snapshot_path": os.path.join(env.output_dir(), "resume", _CONFIG_NAME),
                "mode": "native",
            }}
            with open(os.path.join(env.output_dir(), "resume.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f)
            with open(os.path.join(env.output_dir(), "failed.jsonl"), "a") as f:
                f.write(_CONFIG_NAME + "\n")

            async def runner():
                orig_popen = inst_mod._popen_hive
                orig_watch = inst_mod._watch_resume_completion

                async def _noop_watch(*_a, **_kw):
                    return None

                inst_mod._popen_hive = popen
                inst_mod._watch_resume_completion = _noop_watch
                try:
                    return inst_mod._retry_native_failures_as_turn(env.iid, env.config_path)
                finally:
                    inst_mod._popen_hive = orig_popen
                    inst_mod._watch_resume_completion = orig_watch
            ok = asyncio.run(runner())
            self.assertTrue(ok)
            self.assertEqual(len(popen.argvs), 1)
            self.assertEqual(popen.argvs[0][-1], "--resume")
            with open(os.path.join(env.output_dir(), "resume.json"), encoding="utf-8") as f:
                fallback = json.load(f)
            self.assertEqual(set(fallback), {_CONFIG_NAME})
            self.assertEqual(fallback[_CONFIG_NAME]["mode"], "turn")
            self.assertEqual(env.db_row()["status"], "running")
        finally:
            env.cleanup()

    def test_retry_native_failures_noop_when_all_turn(self):
        """manifest 已是 turn（回退只做一层）→ 不再拉起，防循环。"""
        env = ResumeFailedApiEnv(self, harness_type="dsh")
        popen = _PopenStub()
        _remove_dsh_sessions()
        try:
            manifest = {_CONFIG_NAME: {
                "run_id": _RUN_ID, "resume_from_turn": 2,
                "snapshot_path": os.path.join(env.output_dir(), "resume", _CONFIG_NAME),
                "mode": "turn",
            }}
            with open(os.path.join(env.output_dir(), "resume.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f)
            with open(os.path.join(env.output_dir(), "failed.jsonl"), "a") as f:
                f.write(_CONFIG_NAME + "\n")
            self.assertFalse(inst_mod._retry_native_failures_as_turn(env.iid, env.config_path))
            self.assertEqual(len(popen.argvs), 0)
        finally:
            env.cleanup()

    def test_dsh_t002_skipped_without_launch(self):
        """T002（达到最大轮次）不可续跑：不拉起、回退原状态并记原因。"""
        env = ResumeFailedApiEnv(self, harness_type="dsh")
        popen = _PopenStub()
        try:
            with get_connection() as conn:
                conn.execute(
                    "UPDATE task_records SET error_code='T002' WHERE instance_id=?",
                    (env.iid,))
            _drain_endpoint(env, popen)
            self.assertEqual(len(popen.argvs), 0)
            row = env.db_row()
            self.assertEqual(row["status"], "finished")
            self.assertIn("T002", row["error_summary"] or "")
        finally:
            env.cleanup()

    def test_worker_failure_rolls_back_to_prev_status(self):
        env = ResumeFailedApiEnv(self)
        popen = _PopenStub(raise_when=RuntimeError("boom-launch"))
        try:
            _drain_endpoint(env, popen, raise_when=RuntimeError("boom-launch"))
            row = env.db_row()
            self.assertEqual(row["status"], "finished")   # prev_status 回退
            self.assertIn("boom-launch", row["error_summary"] or "")
        finally:
            env.cleanup()

    def test_all_locate_failed_no_launch(self):
        # OBS fixture 缺 agents/ trajectories/ → 定位全落选 → 不拉起, 回退 prev_status
        env = ResumeFailedApiEnv(self)
        empty_obs = os.path.join(_TMP, "obsroot_empty")
        os.makedirs(empty_obs, exist_ok=True)
        os.environ["FAKE_OBS_ROOT"] = empty_obs
        popen = _PopenStub()
        try:
            _drain_endpoint(env, popen)
            row = env.db_row()
            self.assertEqual(row["status"], "finished")
            self.assertIn("无任务定位成功", row["error_summary"] or "")
            self.assertFalse(os.path.exists(
                os.path.join(env.output_dir(), "resume.json")))
        finally:
            os.environ["FAKE_OBS_ROOT"] = FAKE_OBS_ROOT
            env.cleanup()

    def test_pull_failure_marks_task_skipped(self):
        # OBS 上无该任务目录 → obsutil 源不存在 exit 9 → 任务落选（ResumeFailedApiEnv
        # 已为失败名播种 task_records 行）
        env = ResumeFailedApiEnv(self, failed_names=("99909_ghost.json",))
        popen = _PopenStub()
        try:
            _drain_endpoint(env, popen)
            self.assertEqual(env.db_row()["status"], "finished")
            self.assertEqual(popen.argvs, [])   # 未拉起
        finally:
            env.cleanup()


class LastTurnColumnTests(unittest.TestCase):
    """task_records.last_turn 列（AC6）：迁移 / 幂等 / 不被 _sync_task_records 清零。"""

    def test_migrate_adds_last_turn_to_old_db(self):
        # 模拟旧库：完整旧 schema（含索引）但缺 last_turn 列 —— init_db 的
        # CREATE TABLE/INDEX IF NOT EXISTS 均跳过, 由 migrate 补列循环补出 last_turn
        with get_connection() as conn:
            conn.execute("DROP TABLE task_records")
            conn.executescript("""
                CREATE TABLE task_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    instance_id TEXT NOT NULL,
                    task_idx INTEGER,
                    config_name TEXT NOT NULL,
                    status TEXT,
                    error_code TEXT,
                    error_category TEXT,
                    error_message TEXT,
                    eval_score REAL,
                    eval_completion REAL,
                    gate INTEGER,
                    traj_level TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(instance_id, config_name)
                );
                CREATE INDEX IF NOT EXISTS idx_task_records_inst ON task_records(instance_id);
                CREATE INDEX IF NOT EXISTS idx_task_records_cat  ON task_records(instance_id, error_category);
            """)
        init_db()   # migrate 循环应补出 last_turn
        with get_connection() as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(task_records)")}
        self.assertIn("last_turn", cols)

    def test_upsert_idempotent(self):
        iid = f"lt_{uuid.uuid4().hex[:6]}"
        try:
            inst_mod._upsert_task_last_turn(iid, "t.json", 4)
            inst_mod._upsert_task_last_turn(iid, "t.json", 4)
            with get_connection() as conn:
                rows = conn.execute(
                    "SELECT last_turn FROM task_records WHERE instance_id=?",
                    (iid,)).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["last_turn"], 4)
        finally:
            with get_connection() as conn:
                conn.execute("DELETE FROM task_records WHERE instance_id=?", (iid,))

    def test_sync_task_records_does_not_clear_last_turn(self):
        """_sync_task_records 的 UPSERT 子句不含 last_turn → 冲突更新不清零（AC6）。"""
        iid = f"lt_{uuid.uuid4().hex[:6]}"
        config_name = "00001_t1.json"
        config_path = os.path.join(_TMP, "sync_cfg.yaml")
        OmegaConf.save(OmegaConf.create({"s3": {"bucket_name": "obs://x"},
                                         "run_config": {"task": {}}}), config_path)
        inst_mod._upsert_task_last_turn(iid, config_name, 3)
        try:
            inst_mod._analyze_file_state[config_path] = {
                "task-0.log": (123.0, 456, "任务异常", "T007", config_name, "Timeout"),
            }
            inst_mod._analyze_changed[config_path] = {"task-0.log"}
            try:
                inst_mod._sync_task_records(iid, config_path)
            finally:
                inst_mod._analyze_file_state.pop(config_path, None)
                inst_mod._analyze_changed.pop(config_path, None)
            with get_connection() as conn:
                row = conn.execute(
                    "SELECT last_turn, status FROM task_records "
                    "WHERE instance_id=? AND config_name=?",
                    (iid, config_name)).fetchone()
            self.assertEqual(row["last_turn"], 3)   # 不清零
            self.assertEqual(row["status"], "任务异常")
        finally:
            with get_connection() as conn:
                conn.execute("DELETE FROM task_records WHERE instance_id=?", (iid,))

    def test_non_resume_instance_last_turn_null(self):
        """非续跑实例经 _sync_task_records 同步后 last_turn 恒 NULL（AC6）。"""
        iid = f"lt_{uuid.uuid4().hex[:6]}"
        config_name = "00002_t2.json"
        config_path = os.path.join(_TMP, "sync_cfg2.yaml")
        OmegaConf.save(OmegaConf.create({"s3": {"bucket_name": "obs://x"},
                                         "run_config": {"task": {}}}), config_path)
        try:
            inst_mod._analyze_file_state[config_path] = {
                "task-1.log": (123.0, 456, "任务成功", "", config_name, ""),
            }
            inst_mod._analyze_changed[config_path] = {"task-1.log"}
            try:
                inst_mod._sync_task_records(iid, config_path)
            finally:
                inst_mod._analyze_file_state.pop(config_path, None)
                inst_mod._analyze_changed.pop(config_path, None)
            with get_connection() as conn:
                row = conn.execute(
                    "SELECT last_turn FROM task_records "
                    "WHERE instance_id=? AND config_name=?",
                    (iid, config_name)).fetchone()
            self.assertIsNone(row["last_turn"])
        finally:
            with get_connection() as conn:
                conn.execute("DELETE FROM task_records WHERE instance_id=?", (iid,))


def tearDownModule():
    import shutil
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
