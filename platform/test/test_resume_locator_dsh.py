# -*- coding: utf-8 -*-
"""DSH 断点续跑定位回归测试（2026-11-27，unittest，无 pytest 依赖）。

覆盖 resume_locator.locate_resume_dsh：
  1. 单 run_id + turns 1..k 连续 → ok，k / run_id / snapshot_rel 正确，
     build_manifest_entry 的 resume_from_turn = k+1
  2. turns 为空 / 序号不连续 / 非对象 → snapshot_invalid 落选
  3. 多个 run_id 目录 → 取 mtime 最新并记 warning
  4. 无 trajectories 目录 / 目录内无 json → no_snapshot 落选
  5. 多 session 文件 → 优先 main.json / query1.json，记 warning

隔离性：全部走 tempfile，不触网、不 import hive.py。

运行：
  cd openclaw-hive/platform && python3 -m unittest discover -s test -p 'test_resume_locator_dsh.py' -v
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

_PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PLATFORM_DIR not in sys.path:
    sys.path.insert(0, _PLATFORM_DIR)

from api.services import resume_locator as rl  # noqa: E402

_RUN_ID = "20261126T010103"
_SESSION = "query1"
_AGENT = "assistant1"


def _snapshot(turns: int) -> dict:
    return {
        "query": "q",
        "agent_name": "main",
        "turns": [
            {"turn": i, "user_input": f"u{i}", "agent_content": f"a{i}"}
            for i in range(1, turns + 1)
        ],
        "outcome": None,
        "evaluations": [],
        "session_name": _SESSION,
        "simulator_state": {"messages": []},
    }


def _session_lines(turn_ends: int, session_id: str = "") -> list[str]:
    """raw session.jsonl：header + N 个 turn/end（header id 用于候选精确匹配）。"""
    lines = [json.dumps({"type": "session", "id": session_id or f"{_AGENT}-{_SESSION}_{_RUN_ID}"})]
    lines += [json.dumps({"type": "turn/end", "turn": i, "kind": "completed"})
              for i in range(1, turn_ends + 1)]
    return lines


def _put_session(root: str, turn_ends: int, base: str = _SESSION,
                 run_id: str = _RUN_ID, agent: str = _AGENT,
                 session_id: str = "", name: str = "session.jsonl") -> str:
    """按 harness 目录布局落一份 raw session.jsonl：sessions/<agent>/<base>_<run_id>/.../session.jsonl。"""
    path = os.path.join(root, "sessions", agent, f"{base}_{run_id}",
                        "--home-ma-user-workspace--", "encoded", name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if name.endswith(".zstd"):
            f.write("compressed-bytes")
        else:
            for line in _session_lines(turn_ends, session_id):
                f.write(line + "\n")
    return path


class LocateResumeDshTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="dsh_resume_test_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _put(self, run_id: str, name: str, payload) -> str:
        path = os.path.join(self.root, "trajectories", run_id, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            if isinstance(payload, str):
                f.write(payload)
            else:
                json.dump(payload, f, ensure_ascii=False)
        return path

    def test_ok_and_manifest_entry(self):
        self._put(_RUN_ID, f"{_SESSION}.json", _snapshot(3))
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertTrue(loc.ok, loc.reason)
        self.assertEqual(loc.k, 3)
        self.assertEqual(loc.run_id, _RUN_ID)
        self.assertEqual(loc.snapshot_rel, os.path.join("trajectories", _RUN_ID, f"{_SESSION}.json"))

        snap = os.path.join(self.root, loc.snapshot_rel)
        entry = rl.build_manifest_entry(snap, loc.run_id, mode=loc.mode)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["resume_from_turn"], 4)
        self.assertEqual(set(entry), {"run_id", "resume_from_turn", "snapshot_path", "mode"})
        self.assertEqual(entry["mode"], "turn")   # 无 sessions → 默认 turn

    # ---- Phase 2：staging sessions → native/turn 判定 ----

    def test_mode_native_when_session_has_k_turns(self):
        self._put(_RUN_ID, f"{_SESSION}.json", _snapshot(2))
        _put_session(self.root, 2)
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertTrue(loc.ok, loc.reason)
        self.assertEqual(loc.mode, "native")
        self.assertIn("completed_turns=2", loc.mode_reason)
        snap = os.path.join(self.root, loc.snapshot_rel)
        entry = rl.build_manifest_entry(snap, loc.run_id, mode=loc.mode)
        self.assertEqual(entry["mode"], "native")

    def test_mode_turn_when_session_short(self):
        self._put(_RUN_ID, f"{_SESSION}.json", _snapshot(2))
        _put_session(self.root, 1)
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertTrue(loc.ok, loc.reason)
        self.assertEqual(loc.mode, "turn")
        self.assertIn("少于快照 k=2", loc.mode_reason)

    def test_mode_turn_when_session_is_zstd_only(self):
        self._put(_RUN_ID, f"{_SESSION}.json", _snapshot(2))
        _put_session(self.root, 2, name="session.jsonl.zstd")
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertEqual(loc.mode, "turn")
        self.assertIn("zstd", loc.mode_reason)

    def test_mode_turn_on_ambiguous_sessions_without_header_match(self):
        self._put(_RUN_ID, f"{_SESSION}.json", _snapshot(2))
        _put_session(self.root, 2, session_id="wrong-id-1")
        _put_session(self.root, 2, session_id="wrong-id-2", name="other.jsonl")
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertEqual(loc.mode, "turn")
        self.assertIn("ambiguous_sessions", loc.mode_reason)

    def test_mode_native_accepts_single_candidate_header_mismatch(self):
        self._put(_RUN_ID, f"{_SESSION}.json", _snapshot(1))
        _put_session(self.root, 1, session_id="header-other")
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertEqual(loc.mode, "native")
        self.assertIn("header id 未命中", loc.mode_reason)

    def test_evaluator_session_not_used_for_mode(self):
        """eval_<base>_<run_id> 目录不匹配 <base>_<run_id>，不能拿判分会话撑 native。"""
        self._put(_RUN_ID, f"{_SESSION}.json", _snapshot(2))
        _put_session(self.root, 2, base=f"eval_{_SESSION}")
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertEqual(loc.mode, "turn")
        self.assertIn("no_session", loc.mode_reason)

    def test_empty_turns_invalid(self):
        snap = _snapshot(0)
        snap["turns"] = []
        self._put(_RUN_ID, "main.json", snap)
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertFalse(loc.ok)
        self.assertIn("snapshot_invalid", loc.reason)

    def test_turn_not_contiguous_invalid(self):
        snap = _snapshot(2)
        snap["turns"][1]["turn"] = 5
        self._put(_RUN_ID, "main.json", snap)
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertFalse(loc.ok)
        self.assertIn("snapshot_invalid", loc.reason)

    def test_multiple_run_ids_pick_latest(self):
        self._put("20260101T000000", "main.json", _snapshot(1))
        time.sleep(0.02)
        self._put(_RUN_ID, "main.json", _snapshot(2))
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertTrue(loc.ok, loc.reason)
        self.assertEqual(loc.run_id, _RUN_ID)
        self.assertTrue(any("multiple_run_ids" in w for w in loc.warnings))

    def test_no_trajectories_dir(self):
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertFalse(loc.ok)
        self.assertIn("no_snapshot", loc.reason)

    def test_no_json_in_run_dir(self):
        os.makedirs(os.path.join(self.root, "trajectories", _RUN_ID), exist_ok=True)
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertFalse(loc.ok)
        self.assertIn("no_snapshot", loc.reason)

    def test_prefers_query1_and_warns_on_multiple_sessions(self):
        self._put(_RUN_ID, "query2.json", _snapshot(1))
        self._put(_RUN_ID, f"{_SESSION}.json", _snapshot(2))
        loc = rl.locate_resume_dsh(self.root, "task_x.json")
        self.assertTrue(loc.ok, loc.reason)
        self.assertEqual(loc.k, 2)
        self.assertTrue(loc.snapshot_rel.endswith(f"{_SESSION}.json"))
        self.assertTrue(any("multiple_sessions" in w for w in loc.warnings))


if __name__ == "__main__":
    unittest.main()
