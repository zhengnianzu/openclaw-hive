# -*- coding: utf-8 -*-
"""断点续跑失败轮定位回归测试（TKT-0227 · AC5，unittest，无 pytest 依赖）。

覆盖 resume_locator.py 纯函数（设计 §5.5 / §4.4）：
  1. 主/子代理识别：[Subagent Context] 前缀 session 不算主 session；
     无首轮 user 正文的文件按非主处理；双主 session 同首轮 user 重跑按最新 ts 取胜
  2. 双格式轮计数（事件流格式 / QC 调用格式 fixture 各钉死一套语义）：
     末轮 prompt 无最终回复不计入 k；工具轮 (assistant+tool/call 同 step) 不算完成、
     同轮后续 plain step 算完成；runId 顶层字段收集
  3. run_id 选取：唯一目录直取；多目录与 session runId 交集取最新；不一致拒绝（不猜）
  4. locate_resume 端到端：staging 布局（agents/** + trajectories/<rid>/）→
     快照缺失 / turns 空 / run_id 不可定 → ok=False；快照 k 与 session k 交叉校验
  5. manifest：build_manifest_entry 恰三字段；write_manifest_atomic 原子写

隔离性：全部走 tempfile，setUp/tearDown 清理；不触网、不 import hive.py。

运行：
  cd openclaw-hive/platform && python3 -m unittest discover -s test -p 'test_resume_locator.py' -v
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

_PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PLATFORM_DIR not in sys.path:
    sys.path.insert(0, _PLATFORM_DIR)

from api.services import resume_locator as rl  # noqa: E402

_TMP = tempfile.mkdtemp(prefix="resume_locator_test_")


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _write(path: str, lines: list) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for line in lines:
            f.write((_j(line) if isinstance(line, dict) else line) + "\n")
    return path


# ── 事件流格式 fixture（data.turn 显式轮号，runId 在事件顶层）──

def _ev_user(turn, text, ts, run_id="R1"):
    return {"type": "user/message", "ts": ts, "runId": run_id,
            "data": {"turn": turn,
                     "message": {"role": "user", "content": [{"type": "text", "text": text}]}}}


def _ev_assistant(turn, step, text, ts, run_id="R1"):
    return {"type": "assistant/message", "ts": ts, "runId": run_id,
            "data": {"turn": turn, "step": step,
                     "message": {"role": "assistant",
                                 "content": [{"type": "text", "text": text}]}}}


def _ev_tool(turn, step, ts, run_id="R1"):
    return {"type": "tool/call", "ts": ts, "runId": run_id,
            "data": {"turn": turn, "step": step, "name": "read"}}


def _ev_step(turn, step, kind, ts, run_id="R1"):
    return {"type": f"step/{kind}", "ts": ts, "runId": run_id,
            "data": {"turn": turn, "step": step}}


def _event_stream_main_lines() -> list:
    """3 轮主 session：turn1 plain 完成、turn2 工具轮后 plain 完成、turn3 中断（只有工具步）。"""
    return [
        _ev_user(1, "第一问", 1.0),
        _ev_step(1, 1, "start", 1.05),
        _ev_assistant(1, 1, "最终回复1", 1.1),
        _ev_step(1, 1, "end", 1.2),
        _ev_user(2, "第二问", 2.0),
        _ev_step(2, 1, "start", 2.05),
        _ev_assistant(2, 1, "工具轮说明", 2.1),
        _ev_tool(2, 1, 2.2),
        _ev_assistant(2, 2, "工具结果后的回复2", 2.3),
        _ev_step(2, 2, "end", 2.4),
        _ev_user(3, "第三问", 3.0),
        _ev_step(3, 1, "start", 3.05),
        _ev_assistant(3, 1, "工具轮说明", 3.1),
        _ev_tool(3, 1, 3.2),          # 中断: turn3 无带正文且无工具的 assistant 步骤
    ]


# ── QC 调用格式 fixture（session.started…session.ended 每调用一组）──

def _qc_user(text):
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def _qc_assistant(text, tool_use=False):
    content = [{"type": "text", "text": text}]
    if tool_use:
        content.append({"type": "tool_use", "id": "t1", "name": "read", "input": {}})
    return {"role": "assistant", "content": content}


def _qc_call(run_id, ts, *, last_msg, final_assistant, prompt=""):
    """一次调用 = 7 事件（session.started → … → session.ended）。

    last_msg: context.compiled.messages 的末条消息（user=新轮 / toolResult=同轮继续）
    final_assistant: model.completed.messagesSnapshot 末条 assistant（None=无完成事件）
    """
    lines = [
        {"type": "session.started", "ts": ts, "runId": run_id,
         "sessionId": "s1", "sessionKey": "agent:main:main"},
        {"type": "context.compiled", "ts": ts + 0.1, "runId": run_id,
         "data": {"messages": [last_msg] if last_msg else [], "prompt": prompt}},
        {"type": "prompt.submitted", "ts": ts + 0.2, "runId": run_id,
         "data": {"messages": [last_msg] if last_msg else [], "prompt": prompt}},
    ]
    if final_assistant is not None:
        lines.append({
            "type": "model.completed", "ts": ts + 0.3, "runId": run_id,
            "data": {"messagesSnapshot": [_qc_user("旧文"), final_assistant]},
        })
    lines += [
        {"type": "trace.artifacts", "ts": ts + 0.4, "runId": run_id, "data": {}},
        {"type": "session.ended", "ts": ts + 0.5, "runId": run_id, "data": {}},
    ]
    return lines


def _qc_main_lines() -> list:
    """4 次调用 3 轮 QC 主 session：轮1完成(含工具续调用)、轮2完成、轮3 中断（无 model.completed）。"""
    lines = []
    lines += _qc_call("R9", 100.0, last_msg=_qc_user("第一问"),
                      final_assistant=_qc_assistant("回复一"))
    lines += _qc_call("R9", 150.0,
                      last_msg={"role": "toolResult", "content": [{"type": "text", "text": "res"}]},
                      final_assistant=_qc_assistant("回复一(工具后)"))
    lines += _qc_call("R9", 200.0, last_msg=_qc_user("第二问"),
                      final_assistant=_qc_assistant("回复二"))
    # 轮3: prompt 在场但该调用被中断（无 model.completed）→ 不计入
    lines += _qc_call("R9", 300.0, last_msg=_qc_user("第三问"),
                      final_assistant=None)
    return lines


class MainSessionTests(unittest.TestCase):
    """主 session 识别：子代理排除 / 无主文本告警 / 双主最新 ts 取胜（AC5）。"""

    def test_subagent_session_excluded(self):
        sub = _write(os.path.join(_TMP, "t1", "agents", "sub", "sessions", "sub.jsonl"),
                     [_ev_user(1, "[Subagent Context] 派发任务", 1.0),
                      _ev_assistant(1, 1, "子代理回复", 1.1)])
        self.assertEqual(rl.find_main_sessions([sub]), [])

    def test_no_user_text_treated_as_non_main(self):
        empty = _write(os.path.join(_TMP, "t1", "agents", "main", "sessions", "e.jsonl"),
                       [{"type": "session.started", "ts": 1, "runId": "R", "data": {}}])
        self.assertEqual(rl.find_main_sessions([empty]), [])

    def test_dual_main_sessions_latest_ts_wins(self):
        a = _write(os.path.join(_TMP, "t1", "agents", "main", "sessions", "a.jsonl"),
                   [_ev_user(1, "同一首轮问", 100.0)])
        b = _write(os.path.join(_TMP, "t1", "agents", "main", "sessions", "b.jsonl"),
                   [_ev_user(1, "同一首轮问", 200.0)])
        picked = rl.find_main_sessions([a, b])
        self.assertEqual(len(picked), 1)
        self.assertEqual(picked[0][0], b)   # ts 最新者胜

    def test_qc_format_first_user(self):
        f = _write(os.path.join(_TMP, "t1", "qc.jsonl"), _qc_main_lines())
        mains = rl.find_main_sessions([f])
        self.assertEqual(len(mains), 1)
        self.assertEqual(mains[0][1], "第一问")


class EventStreamTurnCountTests(unittest.TestCase):
    """事件流格式轮计数语义（AC5 主判定路径）。"""

    def setUp(self):
        self.path = _write(os.path.join(_TMP, "ev", "main.jsonl"), _event_stream_main_lines())

    def test_k_counts_only_completed_turns(self):
        k, run_ids, turns = rl.count_completed_turns(self.path)
        self.assertEqual(k, 2)          # turn3 中断不计入
        self.assertEqual(run_ids, ["R1"])
        by = {t.turn: t for t in turns}
        self.assertTrue(by[1].completed)
        self.assertTrue(by[2].completed)   # 工具 step 不算完成, 但同轮后续 plain step 算
        self.assertFalse(by[3].completed)

    def test_tool_step_alone_not_completed(self):
        path = _write(os.path.join(_TMP, "ev", "toolonly.jsonl"),
                      [_ev_user(1, "问", 1.0), _ev_tool(1, 1, 1.1)])
        k, _rids, turns = rl.count_completed_turns(path)
        self.assertEqual(k, 0)
        self.assertFalse(turns[0].completed)

    def test_subagent_window_skipped(self):
        path = _write(os.path.join(_TMP, "ev", "sub.jsonl"),
                      [_ev_user(1, "[Subagent Context] 派发", 1.0),
                       _ev_assistant(1, 1, "子代理完成", 1.1),
                       _ev_user(2, "主问", 2.0),
                       _ev_assistant(2, 1, "主回复", 2.1)])
        k, _rids, turns = rl.count_completed_turns(path)
        self.assertEqual(k, 2)
        by = {t.turn: t for t in turns}
        self.assertFalse(by[1].completed)   # 子代理窗口跳过
        self.assertTrue(by[2].completed)


class QcFormatTurnCountTests(unittest.TestCase):
    """QC 调用格式轮计数语义（AC5 兜底路径）。"""

    def setUp(self):
        self.path = _write(os.path.join(_TMP, "qc", "main.jsonl"), _qc_main_lines())

    def test_k_and_completion(self):
        k, run_ids, turns = rl.count_completed_turns(self.path)
        self.assertEqual(k, 2)          # 轮3 prompt 无最终回复不计入
        self.assertEqual(run_ids, ["R9"])
        self.assertEqual([t.turn for t in turns], [1, 2, 3])
        self.assertTrue(turns[0].completed)
        self.assertTrue(turns[1].completed)   # 末条 toolResult → 同轮继续调用
        self.assertFalse(turns[2].completed)  # 调用被中断（无 model.completed）→ 未完成
        self.assertEqual(turns[0].run_id, "R9")
        self.assertAlmostEqual(turns[0].ts, 100.0)

    def test_pending_tool_call_not_completed(self):
        # model.completed 的末条 assistant 带 tool_use block → pending toolCalls → 该轮未完成
        lines = _qc_call("RA", 10.0, last_msg=_qc_user("问"),
                         final_assistant=_qc_assistant("先调工具", tool_use=True))
        path = _write(os.path.join(_TMP, "qc", "pending.jsonl"), lines)
        k, _rids, turns = rl.count_completed_turns(path)
        self.assertEqual(k, 0)
        self.assertFalse(turns[0].completed)

    def test_prompt_fallback_when_messages_stubbed(self):
        # 编译消息列表全缺失（stub）→ 兜底 data.prompt 判轮起点
        lines = [
            {"type": "session.started", "ts": 10.0, "runId": "RA",
             "sessionId": "s", "sessionKey": "k"},
            {"type": "context.compiled", "ts": 10.1, "runId": "RA",
             "data": {"messages": [], "prompt": "只喂了 prompt 原文"}},
            {"type": "model.completed", "ts": 10.2, "runId": "RA",
             "data": {"messagesSnapshot": [_qc_assistant("完成")]}},
            {"type": "session.ended", "ts": 10.3, "runId": "RA", "data": {}},
        ]
        path = _write(os.path.join(_TMP, "qc", "stub.jsonl"), lines)
        k, rids, turns = rl.count_completed_turns(path)
        self.assertEqual(k, 1)
        self.assertEqual(rids, ["RA"])
        self.assertTrue(turns[0].completed)

    def test_mixed_formats_semantics_merge(self):
        # 事件流说 turn1 完成、QC 说 turn1 未完成 → 「语义一致」相与 → 未完成
        lines = _event_stream_main_lines()[:4]          # turn1 plain 完成(事件流视角)
        lines += _qc_call("R1", 50.0, last_msg=_qc_user("第一问"),
                          final_assistant=_qc_assistant("工具挂起", tool_use=True))
        path = _write(os.path.join(_TMP, "qc", "mixed.jsonl"), lines)
        k, _rids, turns = rl.count_completed_turns(path)
        by = {t.turn: t for t in turns}
        self.assertFalse(by[1].completed)
        self.assertEqual(k, 0)


class PickRunIdTests(unittest.TestCase):
    """run_id 选取：唯一直取 / 交集取最新 / 不一致拒绝（权威锚 = trajectories 目录名）。"""

    def test_unique_dir_taken_verbatim(self):
        self.assertEqual(rl.pick_run_id(["20261112_103012_ab12cd"], []), "20261112_103012_ab12cd")

    def test_intersection_picks_latest(self):
        dirs = ["20261112_103012_ab12cd", "20261113_090000_ff99ee"]
        session_ids = ["20261112_103012_ab12cd", "20261113_090000_ff99ee", "R99"]
        self.assertEqual(rl.pick_run_id(dirs, session_ids), "20261113_090000_ff99ee")

    def test_no_overlap_refuses_to_guess(self):
        self.assertEqual(rl.pick_run_id(["dirA", "dirB"], ["R9"]), "")

    def test_empty_dirs(self):
        self.assertEqual(rl.pick_run_id([], ["R1"]), "")


class LocateResumeTests(unittest.TestCase):
    """locate_resume 端到端 + manifest 条目（AC5 / §4.1）。"""

    def _make_staging(self, tag, session_lines, snapshots):
        staging = os.path.join(_TMP, f"staging_{tag}")
        shutil.rmtree(staging, ignore_errors=True)
        _write(os.path.join(staging, "agents", "assistant1", "sessions", "main.jsonl"),
               session_lines)
        for name, content in snapshots.items():
            _write(os.path.join(staging, "trajectories", name),
                   [])  # 目录由 _write 的 dirname 创建
        for name, content in snapshots.items():
            p = os.path.join(staging, "trajectories", name)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(_j(content) if isinstance(content, dict) else content)
        return staging

    def test_happy_path(self):
        snap = {"query": "第一问", "agent_name": "assistant1", "turns": [{"turn": 1}, {"turn": 2}],
                "outcome": None, "evaluations": [], "session_name": "main",
                "simulator_state": {"messages": []}}
        staging = self._make_staging("ok", _event_stream_main_lines(),
                                     {"20261112_103012_ab12cd/main.json": snap})
        res = rl.locate_resume(staging, "t.json")
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(res.k, 2)
        self.assertEqual(res.run_id, "20261112_103012_ab12cd")
        self.assertEqual(res.snapshot_rel,
                         os.path.join("trajectories", "20261112_103012_ab12cd", "main.json"))

    def test_session_k_vs_snapshot_mismatch_still_ok(self):
        # 快照只有 1 轮（快照内部自洽优先）→ ok, 且 resume_from_turn 按 len(turns)+1
        snap = {"query": "q", "turns": [{"turn": 1}], "session_name": "main"}
        staging = self._make_staging("mismatch", _event_stream_main_lines(),
                                     {"R1/main.json": snap})
        res = rl.locate_resume(staging, "t.json")
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(res.k, 2)
        self.assertEqual(rl.snapshot_resume_turn(os.path.join(staging, res.snapshot_rel)), 2)
        self.assertTrue(any("cross_check_mismatch" in w for w in res.warnings))

    def test_no_trajectories_fails(self):
        staging = os.path.join(_TMP, "staging_notraj")
        shutil.rmtree(staging, ignore_errors=True)
        _write(os.path.join(staging, "agents", "assistant1", "sessions", "main.jsonl"),
               _event_stream_main_lines())
        res = rl.locate_resume(staging, "t.json")
        self.assertFalse(res.ok)
        self.assertIn("run_id_undetermined", res.reason)

    def test_no_main_session_fails(self):
        staging = os.path.join(_TMP, "staging_nomain")
        shutil.rmtree(staging, ignore_errors=True)
        _write(os.path.join(staging, "agents", "assistant1", "sessions", "sub.jsonl"),
               [_ev_user(1, "[Subagent Context] 子代理", 1.0)])
        res = rl.locate_resume(staging, "t.json")
        self.assertFalse(res.ok)
        self.assertIn("no_main_session", res.reason)

    def test_snapshot_turns_empty_fails(self):
        staging = self._make_staging("emptyturns", _event_stream_main_lines(),
                                     {"R1/main.json": {"query": "q", "turns": []}})
        res = rl.locate_resume(staging, "t.json")
        self.assertFalse(res.ok)
        self.assertIn("snapshot_invalid", res.reason)

    def test_snapshot_name_fallback_to_main(self):
        # session 文件名与快照不一致 → 回退缺省 main.json
        staging = os.path.join(_TMP, "staging_fallback")
        shutil.rmtree(staging, ignore_errors=True)
        _write(os.path.join(staging, "agents", "assistant1", "sessions", "sessionA.jsonl"),
               _ev_user(1, "第一问", 1.0) and [_ev_user(1, "第一问", 1.0),
                                              _ev_assistant(1, 1, "回", 1.1)])
        snap_path = os.path.join(staging, "trajectories", "R1", "main.json")
        os.makedirs(os.path.dirname(snap_path), exist_ok=True)
        with open(snap_path, "w", encoding="utf-8") as f:
            f.write(_j({"turns": [{"turn": 1}], "session_name": None}))
        res = rl.locate_resume(staging, "t.json")
        self.assertTrue(res.ok, res.reason)
        self.assertEqual(res.snapshot_rel, os.path.join("trajectories", "R1", "main.json"))


class ManifestTests(unittest.TestCase):
    """manifest 组装与原子写（§4.1 恰三字段 / tmp+rename）。"""

    def test_entry_exactly_three_fields(self):
        snap = os.path.join(_TMP, "mf", "t.json")
        _write(snap, [{"turns": [{"turn": 1}, {"turn": 2}, {"turn": 3}, {"turn": 4}]}])
        entry = rl.build_manifest_entry(snap, "20261112_103012_ab12cd")
        self.assertEqual(set(entry.keys()), {"run_id", "resume_from_turn", "snapshot_path"})
        self.assertEqual(entry["run_id"], "20261112_103012_ab12cd")
        self.assertEqual(entry["resume_from_turn"], 5)   # k=4 → 5
        self.assertTrue(os.path.isabs(entry["snapshot_path"]))

    def test_entry_rejected_on_bad_snapshot(self):
        snap = os.path.join(_TMP, "mf", "bad.json")
        _write(snap, [{"turns": []}])
        self.assertIsNone(rl.build_manifest_entry(snap, "R1"))
        self.assertIsNone(rl.build_manifest_entry(snap, ""))
        self.assertIsNone(rl.build_manifest_entry(os.path.join(_TMP, "mf", "nope.json"), "R1"))

    def test_write_manifest_atomic(self):
        path = os.path.join(_TMP, "mf", "resume.json")
        rl.write_manifest_atomic(path, {"a.json": {"run_id": "R", "resume_from_turn": 2,
                                                   "snapshot_path": "/x/y.json"}})
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["a.json"]["resume_from_turn"], 2)
        self.assertFalse(os.path.exists(path + ".tmp"))


def setUpModule():
    os.makedirs(_TMP, exist_ok=True)


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
