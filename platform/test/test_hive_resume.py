# -*- coding: utf-8 -*-
"""hive.py --resume 通道回归测试（TKT-0227 · AC2/AC7，unittest，无 pytest 依赖）。

覆盖：
  1. 命令串透传（AC2）：续跑任务命令行尾部按固定顺序追加
     --resume-traj <沙箱绝对路径> --run-id <原run_id> [--resume-from-turn <r>]；
     与非续跑命令逐字对比 = 仅注入段差异（AC7 逐字节一致红线的结构性验证）
  2. manifest 条目校验（AC2）：非 dict / run_id 非法 / 快照缺失 / turns 空 →
     RESUME_FALLBACK_FULL 回退整跑；相对 snapshot_path 按 task_output_path 兜底
  3. 通道语义（AC2/AC7）：manifest 缺失/不可解析 → 整批 exit(2)；--resume 与 --failed
     并存 → resume 优先且不读不删 failed.jsonl；不带任何 flag 的输入集合与
     failed.jsonl 删除语义和现状一致
  4. resume_entry 覆盖实例属性、不 mutate 共享 TaskConfig（多 worker 竞态防护）

隔离性：本机缺 execution_client / env_sdk，import hive.py 前 sys.modules 桩两个
SDK 包（test_env_variant §2.6 / test_resume_restore 先例）；全部落盘走 tempfile，
不触网、不真正拉起沙箱任务（_worker 以队列记录器替身）。

运行：
  cd openclaw-hive/platform && python3 -m unittest discover -s test -p 'test_hive_resume.py' -v
"""
import asyncio
import importlib.util
import json
import logging
import os
import shutil
import sys
import tempfile
import types
import unittest
from types import SimpleNamespace

# ---------------------------------------------------------------------------
# sys.modules 桩（必须在 import hive.py 之前；与 test_resume_restore 同一套）
# ---------------------------------------------------------------------------

_HIVE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class _StubRequest:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def to_dict(self):
        return dict(self.__dict__)


class _StubErrorCode:
    SUCCESS = (0,)


def _stub_module(name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


_stub_module("execution_client", __path__=[])
_stub_module("execution_client.client", __path__=[])
_stub_module("execution_client.client.client",
             ExecutionClient=type("ExecutionClient", (), {}),
             make=lambda *a, **k: None)
_stub_module("execution_client.core", __path__=[])
_stub_module("execution_client.core.error_code", ErrorCode=_StubErrorCode)
_stub_module("execution_client.core.logger",
             init_logger=lambda *a, **k: None,
             get_logger=lambda: logging.getLogger("hive_resume_test"))
_stub_module("execution_client.core.utils", generate_random_port=lambda: 30000)
_stub_module("execution_client.models", __path__=[])
_stub_module("execution_client.models.request",
             EnvMakeRequest=_StubRequest,
             ExtendExecCommand=_StubRequest,
             ExtendUploadFile=_StubRequest)
_stub_module("execution_client.models.response", Result=type("Result", (), {}))


def _fake_build_make_config(_flavor, config=None):
    return SimpleNamespace(env_make=SimpleNamespace())


_stub_module("env_sdk", __path__=[])
_stub_module("env_sdk.compat", __path__=[])
_stub_module("env_sdk.compat.legacy_adapter", build_make_config=_fake_build_make_config)

if _HIVE_ROOT not in sys.path:
    sys.path.insert(0, _HIVE_ROOT)

_spec = importlib.util.spec_from_file_location("hive", os.path.join(_HIVE_ROOT, "hive.py"))
hive = importlib.util.module_from_spec(_spec)
sys.modules["hive"] = hive   # dataclass 解析注解按 __module__ 回查 sys.modules
_spec.loader.exec_module(hive)

_TMP = tempfile.mkdtemp(prefix="hive_resume_test_")
_HIVE_LOGGER_NAME = "hive_resume_test"

_RUN_ID = "20261112_103012_ab12cd"
_CODE_STEM = "openclaw-task"


def _write_yaml_s3(path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(
            "s3:\n"
            "  bucket_name: obs://fake-bucket\n"
            "  endpoint: ''\n"
            "  s3_download_script: obsutil\n"
            "sandbox_id_prefix: hrt\n"
            "run_config:\n"
            "  concurrent_num: 2\n"
            "  throttle:\n"
            "    enabled: false\n"
        )


def _write_task_config(path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "system": {},
            "agents": [{"name": "assistant1"}],
            "queries": [{"agent_name": "assistant1", "text": "q"}],
        }, f, ensure_ascii=False)


def _make_task(**task_kwargs):
    yaml_path = os.path.join(_TMP, "config.yaml")
    _write_yaml_s3(yaml_path)
    hive.set_agent_framework("openclaw")
    cfg = hive.TaskConfig(
        run_config_file=yaml_path,
        task_input_path=os.path.join(_TMP, "configs"),
        task_output_path=os.path.join(_TMP, "outputs"),
        main_code_tar=f"uploads/{_CODE_STEM}.tar",
        obs_config=hive.ObsBucketConfig(traj_save_path="trajs/jobx"),
        **task_kwargs,
    )
    return hive.OpenClawDistillationTask(cfg)


class _CaptureClient:
    """假执行器：记录 extend 调用并返回成功。"""

    def __init__(self):
        self.calls: list = []

    async def extend(self, args):
        self.calls.append(args)
        return SimpleNamespace(code=_StubErrorCode.SUCCESS[0],
                               data={"exit_code": 0, "stdout": "", "stderr": ""})


def _bash_scripts(client) -> list:
    return [c["command"][2] for c in client.calls
            if c.get("command") and len(c["command"]) > 2]


class SharedSkillsTests(unittest.IsolatedAsyncioTestCase):
    async def test_downloads_declared_union_into_receiving_environment(self):
        from unittest.mock import AsyncMock
        task = _make_task()
        task.config.obs_config.skill_download_path = "shared/library"
        task.client_config.s3.s3_download_script = "obsutil"
        task._run_skill_cmd = AsyncMock()
        case = {"harness_type": "dsh", "student_assistance": {"delivery": "memory"},
                "input_dir": {"skill_dir": "inputs/skills", "user_dir": {"path": "environments/one"}},
                "agents": [{"skills": ["chart", "common"]}, {"skills": ["common", "verify"]}]}
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".json") as f:
            json.dump(case, f)
            f.flush()
            await task._download_s3_skills(f.name, "linux")
            calls = task._run_skill_cmd.await_args_list
            self.assertEqual([c.kwargs["detail"] for c in calls], ["chart", "common", "verify"])
            for c in calls:
                self.assertIn("/openclaw-task/environments/one/skills", c.args[0])
                self.assertIn("shared/library/" + c.kwargs["detail"] + "/", c.args[0])
                self.assertTrue(c.args[0].endswith(f" && test -f /home/ma-user/workspace/openclaw-task/environments/one/skills/{c.kwargs['detail']}/SKILL.md"))
            task.config.obs_config.skill_download_path = ""
            with self.assertRaisesRegex(ValueError, "OBS library"):
                await task._download_s3_skills(f.name, "linux")


    async def test_pinned_skill_download_checks_content_address(self):
        from unittest.mock import AsyncMock

        task = _make_task()
        pin = "a" * 64
        task.config.obs_config.skill_download_path = "outputs/skill-libraries/" + pin
        task.client_config.s3.s3_download_script = "obsutil"
        task._run_skill_cmd = AsyncMock()
        config = {"harness_type": "dsh", "student_assistance": {"delivery": "memory"},
                  "input_dir": {"skill_dir": "inputs/skills", "user_dir": "environments/example"},
                  "agents": [{"skills": ["common"]}]}
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".json") as f:
            json.dump(config, f)
            f.flush()
            await task._download_s3_skills(f.name, "linux")
        download, verify = task._run_skill_cmd.await_args_list
        self.assertIn(f"{pin}/files/common/", download.args[0])
        self.assertIn(f"{pin}/index.json", verify.args[0])
        self.assertTrue(verify.args[0].endswith(f' "$tmp/index.json" {pin} exact common'))

    def test_pinned_download_rejects_changed_bytes_and_extra_files(self):
        import hashlib
        from pathlib import Path

        from utils.skill_snapshot import verify

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "skills"
            entry = root / "common" / "SKILL.md"
            entry.parent.mkdir(parents=True)
            entry.write_bytes(b"first")
            index = Path(tmp) / "index.json"
            index.write_text(json.dumps({"format": 1, "files": {
                "common/SKILL.md": hashlib.sha256(b"first").hexdigest(),
                "other/SKILL.md": hashlib.sha256(b"other").hexdigest(),
            }}))
            pin = hashlib.sha256(index.read_bytes()).hexdigest()
            verify(root, index, pin, ["common"])
            entry.write_bytes(b"alter")
            with self.assertRaisesRegex(ValueError, "differ from the pinned snapshot"):
                verify(root, index, pin, ["common"])
            entry.write_bytes(b"first")
            (entry.parent / "unexpected").touch()
            with self.assertRaisesRegex(ValueError, "differ from the pinned snapshot"):
                verify(root, index, pin, ["common"])
            with self.assertRaisesRegex(ValueError, "does not match its address"):
                verify(root, index, "0" * 64, ["common"])


class VerbatimCommandTests(unittest.TestCase):
    """命令串透传（AC2）+ 非续跑逐字节一致（AC7）。"""

    def _capture_main_script(self, resume_kwargs: dict, framework: str = "openclaw", **task_kwargs) -> str:
        task = _make_task(**task_kwargs)
        task.config.sandbox_config.harness_type = framework
        hive.set_agent_framework(framework)
        client = _CaptureClient()
        task.execution_client = client
        for key, value in resume_kwargs.items():
            setattr(task, key, value)
        config_file = os.path.join(_TMP, "00001_t1.json")
        _write_task_config(config_file)
        asyncio.run(task._run_main_script(config_file, 0))
        scripts = _bash_scripts(client)
        self.assertEqual(len(scripts), 1)   # 上游新版只有主脚本 exec
        return scripts[0]

    def test_non_resume_command_has_no_resume_args(self):
        cmd = self._capture_main_script({})
        self.assertNotIn("--resume-traj", cmd)
        self.assertNotIn("--run-id", cmd)
        self.assertNotIn("--resume-from-turn", cmd)

    def test_student_receiver_preserves_nonzero_exit_status(self):
        cmd = self._capture_main_script({}, framework="dsh", main_python_file="student_task.py")
        self.assertTrue(cmd.startswith("set -o pipefail && "))
        self.assertRegex(cmd, r"--run-id \d{8}T\d{6}")

    def test_unified_harness_automation_student_memory_preserves_exit_and_run_id(self):
        cfg_file = os.path.join(_TMP, "00002_student_assisted.json")
        with open(cfg_file, "w", encoding="utf-8") as f:
            json.dump({
                "agents": [{"name": "main"}],
                "queries": [{"text": "hi", "agent_name": "main", "timeout": 60}],
                "student_assistance": {"ref": "00002_student_assisted/assistance.json", "sha256": "0" * 64, "delivery": "memory"},
            }, f)
        task = _make_task(main_python_file="harness_automation.py")
        task.config.sandbox_config.harness_type = "dsh"
        hive.set_agent_framework("dsh")
        client = _CaptureClient()
        task.execution_client = client
        asyncio.run(task._run_main_script(cfg_file, 0))
        scripts = _bash_scripts(client)
        self.assertEqual(len(scripts), 1)
        cmd = scripts[0]
        self.assertTrue(cmd.startswith("set -o pipefail && "))
        self.assertIn("python harness_automation.py", cmd)
        self.assertRegex(cmd, r"--run-id \d{8}T\d{6}")

    def test_unified_harness_automation_inline_private_input_preserves_pipefail(self):
        cfg_file = os.path.join(_TMP, "00003_inline_private.json")
        with open(cfg_file, "w", encoding="utf-8") as f:
            json.dump({"student_private_input": {"secret": "x"}}, f)
        task = _make_task(main_python_file="harness_automation.py")
        task.config.sandbox_config.harness_type = "dsh"
        hive.set_agent_framework("dsh")
        client = _CaptureClient()
        task.execution_client = client
        asyncio.run(task._run_main_script(cfg_file, 0))
        scripts = _bash_scripts(client)
        self.assertEqual(len(scripts), 1)
        self.assertTrue(scripts[0].startswith("set -o pipefail && "))

    def test_resume_args_appended_in_fixed_order(self):
        sandbox_snap = os.path.join(
            "/home/ma-user/workspace", _CODE_STEM, "logs", "trajectories",
            _RUN_ID, "main.json")
        cmd = self._capture_main_script({
            "resume_traj": sandbox_snap,
            "resume_run_id": _RUN_ID,
            "resume_turn": 5,
        })
        needle = (f"--resume-traj {sandbox_snap} --run-id {_RUN_ID}"
                  f" --resume-from-turn 5")
        self.assertIn(needle, cmd)
        # 顺序钉死: --resume-traj 在 --run-id 之前, --run-id 在 --resume-from-turn 之前
        self.assertLess(cmd.index("--resume-traj"), cmd.index("--run-id"))
        self.assertLess(cmd.index("--run-id"), cmd.index("--resume-from-turn"))
        self.assertLess(cmd.index("--resume-from-turn"), cmd.index("2>&1 | tee"))

    def test_default_turn_not_appended(self):
        sandbox_snap = os.path.join("/home/ma-user/workspace", _CODE_STEM, "s.json")
        cmd = self._capture_main_script({
            "resume_traj": sandbox_snap,
            "resume_run_id": _RUN_ID,
        })
        self.assertIn(f"--resume-traj {sandbox_snap} --run-id {_RUN_ID}", cmd)
        self.assertNotIn("--resume-from-turn", cmd)   # 缺省 k+1 交给 harness 自动判定

    def test_dsh_recover_mode_appended_after_from_turn(self):
        """Phase 2：dsh 续跑把 manifest mode 显式下发 --recover-mode（固定顺序在末尾）。"""
        sandbox_snap = os.path.join("/home/ma-user/workspace", _CODE_STEM, "s.json")
        cmd = self._capture_main_script({
            "resume_traj": sandbox_snap,
            "resume_run_id": _RUN_ID,
            "resume_turn": 5,
            "resume_mode": "native",
        }, framework="dsh")
        needle = (f"--resume-traj {sandbox_snap} --run-id {_RUN_ID}"
                  f" --resume-from-turn 5 --recover-mode native")
        self.assertIn(needle, cmd)
        self.assertLess(cmd.index("--resume-from-turn"), cmd.index("--recover-mode"))

    def test_dsh_recover_mode_without_from_turn(self):
        sandbox_snap = os.path.join("/home/ma-user/workspace", _CODE_STEM, "s.json")
        cmd = self._capture_main_script({
            "resume_traj": sandbox_snap,
            "resume_run_id": _RUN_ID,
            "resume_mode": "turn",
        }, framework="dsh")
        self.assertIn(f"--resume-traj {sandbox_snap} --run-id {_RUN_ID} --recover-mode turn", cmd)

    def test_openclaw_ignores_recover_mode(self):
        """mode 只对 dsh 生效；openclaw 命令串不出现 --recover-mode。"""
        sandbox_snap = os.path.join("/home/ma-user/workspace", _CODE_STEM, "s.json")
        cmd = self._capture_main_script({
            "resume_traj": sandbox_snap,
            "resume_run_id": _RUN_ID,
            "resume_turn": 3,
            "resume_mode": "native",
        }, framework="openclaw")
        self.assertNotIn("--recover-mode", cmd)

    def test_resume_identical_to_non_resume_except_injection(self):
        """续跑命令 = 非续跑命令 + 固定注入段（其余逐字节一致, AC7 结构性验证）。"""
        sandbox_snap = os.path.join("/home/ma-user/workspace", _CODE_STEM, "s.json")
        base = self._capture_main_script({})
        resumed = self._capture_main_script({
            "resume_traj": sandbox_snap,
            "resume_run_id": _RUN_ID,
            "resume_turn": 3,
        })
        anchor = "--harness openclaw"
        head, tail = base.split(anchor, 1)
        self.assertEqual(resumed,
                         head + anchor + f" --resume-traj {sandbox_snap} --run-id {_RUN_ID}"
                         f" --resume-from-turn 3" + tail)


class EntryValidationTests(unittest.TestCase):
    """_resolve_resume_entry 硬性校验 + RESUME_FALLBACK_FULL 回退（AC2）。"""

    def setUp(self):
        self.out_dir = os.path.join(_TMP, "outputs")
        os.makedirs(self.out_dir, exist_ok=True)
        self.config = SimpleNamespace(task_output_path=self.out_dir)

    def _snapshot(self, name="snap.json", turns=None) -> str:
        path = os.path.join(self.out_dir, name)
        body = {"query": "q",
                "turns": [{"turn": 1}, {"turn": 2}] if turns is None else turns,
                "session_name": "main"}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(body, f)
        return path

    def test_valid_entry_normalized(self):
        snap = self._snapshot()
        entry = hive._resolve_resume_entry(self.config, "t.json", {
            "run_id": _RUN_ID, "resume_from_turn": 3, "snapshot_path": snap,
            "extra_key_ignored": True,
        })
        self.assertEqual(entry, {"run_id": _RUN_ID, "resume_from_turn": 3,
                                 "snapshot_path": os.path.abspath(snap)})

    def test_relative_snapshot_resolved_by_task_output_path(self):
        self._snapshot("rel.json")
        entry = hive._resolve_resume_entry(self.config, "t.json", {
            "run_id": _RUN_ID, "snapshot_path": "rel.json",
        })
        self.assertEqual(entry["snapshot_path"], os.path.join(self.out_dir, "rel.json"))

    def test_invalid_entries_fall_back(self):
        snap = self._snapshot()
        cases = [
            ("not_dict", "entry-is-string", None),
            ("no_run_id", {"snapshot_path": snap}, None),
            ("empty_run_id", {"run_id": "  ", "snapshot_path": snap}, None),
            ("missing_snap", {"run_id": _RUN_ID, "snapshot_path": "/nope/x.json"}, None),
            ("bad_json", {"run_id": _RUN_ID, "snapshot_path": os.path.join(self.out_dir, "bad.json")},
             "bad"),
            ("empty_turns", {"run_id": _RUN_ID, "snapshot_path": self._snapshot("e.json", [])}, None),
        ]
        os.makedirs(self.out_dir, exist_ok=True)
        with open(os.path.join(self.out_dir, "bad.json"), "w", encoding="utf-8") as f:
            f.write("not json{")
        for label, entry, _write in cases:
            with self.subTest(case=label):
                self.assertIsNone(hive._resolve_resume_entry(self.config, "t.json", entry),
                                  f"case {label} 应回退整跑")

    def test_resume_from_turn_non_int_does_not_block(self):
        snap = self._snapshot("ni.json")
        entry = hive._resolve_resume_entry(self.config, "t.json", {
            "run_id": _RUN_ID, "snapshot_path": snap, "resume_from_turn": "auto",
        })
        self.assertIsNotNone(entry)   # ⑤ 缺省/非 int 不阻断, hive 只按显式 >1 透传

    def test_mode_preserved_when_valid(self):
        """Phase 2：manifest 第 4 字段 mode 归一化后保留（native/turn/auto）。"""
        snap = self._snapshot("mode.json")
        entry = hive._resolve_resume_entry(self.config, "t.json", {
            "run_id": _RUN_ID, "snapshot_path": snap, "mode": " NATIVE ",
        })
        self.assertEqual(entry["mode"], "native")

    def test_invalid_mode_dropped_not_blocking(self):
        snap = self._snapshot("badmode.json")
        entry = hive._resolve_resume_entry(self.config, "t.json", {
            "run_id": _RUN_ID, "snapshot_path": snap, "mode": "bogus",
        })
        self.assertIsNotNone(entry)
        self.assertNotIn("mode", entry)

    def test_entry_override_keeps_taskconfig_shared(self):
        """resume_entry 覆盖实例属性、TaskConfig 批级字段保持不变（并发竞态防护）。"""
        snap = self._snapshot("ov.json")
        cfg = _make_task().config
        cfg.resume_turn = 0
        cfg.resume_traj = ""
        cfg.resume_run_id = ""
        task_a = hive.OpenClawDistillationTask(cfg, resume_entry={
            "run_id": _RUN_ID, "resume_from_turn": 4, "snapshot_path": snap})
        task_b = hive.OpenClawDistillationTask(cfg)
        self.assertEqual(task_a.resume_run_id, _RUN_ID)
        self.assertEqual(task_a.resume_turn, 4)
        self.assertEqual(task_a.resume_traj, os.path.abspath(snap))
        self.assertEqual((task_b.resume_turn, task_b.resume_traj, task_b.resume_run_id),
                         (0, "", ""))   # 批级默认不被 mutate
        self.assertEqual((cfg.resume_turn, cfg.resume_traj, cfg.resume_run_id),
                         (0, "", ""))


class _StubTask:
    """替身任务类：替换 OpenClawDistillationTask，让真实 _worker 跑完构造/记录全流程。"""

    built: list = []
    ran: list = []

    def __init__(self, config, resume_entry=None):
        self.config = config
        self.resume_entry = resume_entry
        _StubTask.built.append(self)

    async def run(self, config_file, task_idx):
        _StubTask.ran.append((task_idx, os.path.basename(config_file)))


class RunTasksChannelTests(unittest.TestCase):
    """run_tasks + 真实 _worker 通道语义（AC2/AC7）：manifest 校验 / --failed 并存 / 现状回归。"""

    def setUp(self):
        _StubTask.built = []
        _StubTask.ran = []
        self.root = os.path.join(_TMP, f"run_{id(self)}")
        os.makedirs(os.path.join(self.root, "configs"), exist_ok=True)
        os.makedirs(os.path.join(self.root, "outputs"), exist_ok=True)
        for name in ("00001_a.json", "00002_b.json", "00003_c.json"):
            _write_task_config(os.path.join(self.root, "configs", name))
        yaml_path = os.path.join(self.root, "config.yaml")
        _write_yaml_s3(yaml_path)
        hive.set_agent_framework("openclaw")
        self.config = hive.TaskConfig(
            run_config_file=yaml_path,
            task_input_path=os.path.join(self.root, "configs"),
            task_output_path=os.path.join(self.root, "outputs"),
            obs_config=hive.ObsBucketConfig(traj_save_path="trajs/jobx"),
        )
        self._log_handler = _ListHandler()
        _lg = logging.getLogger(_HIVE_LOGGER_NAME)
        _lg.setLevel(logging.INFO)   # stub logger 默认有效级别 WARNING, INFO 会被丢
        _lg.addHandler(self._log_handler)

    def tearDown(self):
        _lg = logging.getLogger(_HIVE_LOGGER_NAME)
        _lg.removeHandler(self._log_handler)
        for h in list(_lg.handlers):
            if isinstance(h, logging.FileHandler):
                h.close()
                _lg.removeHandler(h)
        shutil.rmtree(self.root, ignore_errors=True)

    def _run(self, **kw):
        """以替身任务类跑真实 run_tasks/_worker，返回 (built 任务, ran 记录)。"""
        orig_task = hive.OpenClawDistillationTask
        hive.OpenClawDistillationTask = _StubTask
        try:
            asyncio.run(hive.run_tasks(task_config=self.config, task_num=0,
                                       concurrent_num=2, **kw))
        finally:
            hive.OpenClawDistillationTask = orig_task
            _lg = logging.getLogger(_HIVE_LOGGER_NAME)
            for h in list(_lg.handlers):
                if isinstance(h, logging.FileHandler):
                    h.close()
                    _lg.removeHandler(h)
        return _StubTask.built, _StubTask.ran

    def _write_manifest(self, manifest) -> str:
        path = os.path.join(self.config.task_output_path, "resume.json")
        with open(path, "w", encoding="utf-8") as f:
            if isinstance(manifest, str):
                f.write(manifest)
            else:
                json.dump(manifest, f, ensure_ascii=False)
        return path

    def _write_failed(self, names: list) -> str:
        path = os.path.join(self.config.task_output_path, "failed.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            for n in names:
                f.write(n + "\n")
        return path

    def test_missing_manifest_exits_2(self):
        with self.assertRaises(SystemExit) as ctx:
            self._run(resume=True)
        self.assertEqual(ctx.exception.code, 2)

    def test_corrupt_manifest_exits_2(self):
        self._write_manifest("{not json")
        with self.assertRaises(SystemExit) as ctx:
            self._run(resume=True)
        self.assertEqual(ctx.exception.code, 2)
        self.assertTrue(any("manifest 缺失或不可解析" in r.getMessage()
                            for r in self._log_handler.records))

    def test_non_dict_manifest_exits_2(self):
        self._write_manifest(["00001_a.json"])
        with self.assertRaises(SystemExit) as ctx:
            self._run(resume=True)
        self.assertEqual(ctx.exception.code, 2)

    def test_resume_runs_only_manifest_entries(self):
        self._write_manifest({"00001_a.json": {}, "00009_missing.json": {}})
        built, ran = self._run(resume=True)
        self.assertEqual(ran, [(0, "00001_a.json")])   # 缺 config 的条目跳过
        # resume 通道从未触碰 failed.jsonl（不存在即未创建/未删除任何失败记录）
        self.assertEqual(self.config.resume_manifest.keys(),
                         {"00001_a.json", "00009_missing.json"})

    def test_resume_worker_resolves_entries_and_falls_back(self):
        snap = os.path.join(self.config.task_output_path, "snap.json")
        with open(snap, "w", encoding="utf-8") as f:
            json.dump({"turns": [{"turn": 1}]}, f)
        self._write_manifest({
            "00001_a.json": {"run_id": _RUN_ID, "resume_from_turn": 2,
                             "snapshot_path": snap},
            "00002_b.json": {"run_id": _RUN_ID, "snapshot_path": "/nope/none.json"},
            "00003_c.json": {},
        })
        built, ran = self._run(resume=True)
        self.assertEqual(sorted(name for _i, name in ran),
                         ["00001_a.json", "00002_b.json", "00003_c.json"])
        # 有效条目 → 归一化 dict; 两个缺损条目 → 回退整跑 (resume_entry=None)
        self.assertEqual(sum(1 for b in built if b.resume_entry is not None), 1)
        valid = next(b for b in built if b.resume_entry is not None)
        self.assertEqual(valid.resume_entry["run_id"], _RUN_ID)
        self.assertEqual(sum(1 for b in built if b.resume_entry is None), 2)
        self.assertTrue(any("RESUME_FALLBACK_FULL" in r.getMessage()
                            for r in self._log_handler.records))

    def test_resume_with_failed_coexistence_prefers_resume(self):
        failed = self._write_failed(["00003_c.json"])
        self._write_manifest({"00001_a.json": {}})
        built, ran = self._run(resume=True, run_failed=True)
        # resume 优先: 只跑 manifest 清单, failed.jsonl 不读不删
        self.assertEqual(ran, [(0, "00001_a.json")])
        self.assertTrue(os.path.exists(failed))
        self.assertTrue(any("不读不删 failed.jsonl" in r.getMessage()
                            for r in self._log_handler.records))

    def test_no_flags_scan_and_failed_cumulative_rewrite(self):
        """回归（AC7）: 不带 resume/failed 的输入集合不变；failed.jsonl 走上游累计重写语义。"""
        failed = self._write_failed(["00003_c.json"])
        built, ran = self._run()
        seen_names = sorted(name for _idx, name in ran)
        self.assertEqual(seen_names, ["00001_a.json", "00002_b.json", "00003_c.json"])
        self.assertTrue(os.path.exists(failed))   # 上游新版：累计重写，不再直接删除

    def test_complete_record_skipped_unchanged(self):
        with open(os.path.join(self.config.task_output_path, "complete.jsonl"), "w") as f:
            f.write("00001_a.json\n")
        built, ran = self._run()
        seen_names = sorted(name for _idx, name in ran)
        self.assertEqual(seen_names, ["00002_b.json", "00003_c.json"])   # complete 跳过（现状）

    def test_failed_only_reads_and_cumulative_rewrites(self):
        """回归（AC7）: --failed 只跑失败清单；failed.jsonl 走上游累计重写语义。"""
        failed = self._write_failed(["00003_c.json"])
        built, ran = self._run(run_failed=True)
        self.assertEqual(ran, [(0, "00003_c.json")])
        self.assertTrue(os.path.exists(failed))


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records: list = []

    def emit(self, record):
        self.records.append(record)


def setUpModule():
    os.makedirs(_TMP, exist_ok=True)


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
