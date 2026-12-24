# -*- coding: utf-8 -*-
"""断点续跑失败轮定位（TKT-0227 · resume-failed 离线定位 worker 的纯逻辑层）。

只做纯函数 / 纯数据类，无 FastAPI / DB 依赖（unittest 直测；编排见
routers/instances._resume_failed_worker）。职责（设计 /workspace/reports/TKT-0227-design.md §5.5）：

1. 主 session 识别 —— gateway session jsonl 里排除 ``[Subagent Context]`` 子代理会话；
   双主 session 同首轮 user 重跑时按最新 ts 取胜。
2. 轮完成计数 —— 兼容两种已观测事件格式（设计 §4.4）：
   - 事件流格式（主判定路径，同构 offline_analysis.analyze_trajectory）：``data.turn`` 显式
     给轮号；轮 t completed ⟺ 存在 (turn=t) 的 assistant/message 步骤，其消息含正文文本
     且该 (turn, step) 无伴随 tool/call。
   - QC 调用格式（兜底路径，同构 traj_to_converted.group_calls）：按
     ``session.started…session.ended`` 分组为调用序列；轮起点 = 某调用的编译消息列表中
     最后一条 user 消息是「新鲜文本 prompt」（非 toolResult / 非 ``[Subagent Context]``
     前缀）；轮 completed ⟺ 该轮最后一个调用存在带最终文本、无 pending toolCalls 的
     ``model.completed``。
   - k = max{t : turn t completed}；末条 prompt 无最终回复 → 不计入。
3. run_id 选取 —— 权威锚 = OBS ``logs/trajectories/<run_id>/`` 目录名；session jsonl
   顶层 ``runId`` 字段仅交叉校验；不一致/缺失 → 落选不猜。
4. manifest 组装与原子写 —— openclaw 条目三字段 {run_id, resume_from_turn, snapshot_path}；
   DSH 追加第 4 字段 ``mode``（native/turn，由 staging 拉回的 raw session 判定）。
   resume_from_turn = len(快照 turns)+1，快照是 harness 唯一消费物，内部自洽优先。
"""
from __future__ import annotations

import errno
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Iterable

logger = logging.getLogger("hive.resume_locator")

# openclaw 派发子代理任务时注入的固定前缀；主 session 没有这个标记
_SUBAGENT_PREFIX = "[Subagent Context]"

# 主 session 首轮 user 正文的事件来源（轻量扫描，不做 compact/stub 深兜底）：
# prompt.submitted / context.compiled / model.completed(messagesSnapshot) 属 QC 调用格式，
# user/message 属事件流格式。
_USER_TEXT_EVENT_TYPES = ("prompt.submitted", "context.compiled", "model.completed", "user/message")


# ============================================================================
# 数据类（设计 §4.3）
# ============================================================================

@dataclass
class SessionTurn:
    """主 session 单轮的定位摘要。"""

    turn: int            # 主 session 轮号（1-based）
    completed: bool      # 该轮有最终回复（见模块 docstring 判定）
    run_id: str = ""     # 事件顶层 runId（可为空：事件未携带）
    ts: float = 0.0      # 首事件 ts（双主 session 取胜用）


@dataclass
class LocateResult:
    """单任务定位结论；ok=False 时 reason 落日志/DB error_summary。"""

    ok: bool
    config_name: str = ""
    k: int = 0                       # session-jsonl 定位的主 session 已完成轮数
    run_id: str = ""                 # 权威来源 = logs/trajectories/ 目录名；runId 字段交叉校验
    session_file: str = ""           # 选中的主 session jsonl（staging 内绝对路径）
    snapshot_rel: str = ""           # staging 内相对路径 logs/trajectories/<run_id>/<session>.json
    reason: str = ""                 # ok=False 时的落选原因
    mode: str = ""                   # DSH 恢复模式 native/turn；openclaw 为空
    mode_reason: str = ""            # mode 判定依据（日志/排障用）
    warnings: list = field(default_factory=list)  # 交叉校验不一致等非致命告警


# ============================================================================
# 行级解析辅助
# ============================================================================

def _load_jsonl(path: str) -> list[dict]:
    """读 session jsonl 为 dict 列表；坏行跳过（与 offline_analysis 同风格）。"""
    out: list[dict] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


def _text_from_content(content) -> str:
    """从 str / content blocks / 消息 dict 提取正文文本（轻量版）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict):
        # 整条消息 dict（含 role/content）或单个 block
        if "content" in content:
            return _text_from_content(content.get("content"))
        if content.get("type") == "text":
            return str(content.get("text") or "").strip()
        return ""
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p).strip()
    return ""


def _message_user_text(msg) -> str:
    """单条消息 dict 的 user 正文；非 user 或空正文返回空串。"""
    if not isinstance(msg, dict):
        return ""
    if str(msg.get("role", "")).lower() != "user":
        return ""
    return _text_from_content(msg.get("content"))


def _event_user_text(obj: dict) -> str:
    """单条事件里的 user 正文（_first_user_text 的逐事件视图）。"""
    etype = obj.get("type")
    data = obj.get("data") or {}
    if not isinstance(data, dict):
        return ""
    if etype == "user/message":
        # 事件流格式：data.message 是完整消息
        return _message_user_text(data.get("message"))
    if etype in ("prompt.submitted", "context.compiled"):
        # QC 格式：data.messages 首条有正文 user；兜底 data.prompt（本次调用用户输入原文）
        messages = data.get("messages")
        if isinstance(messages, list):
            for msg in messages:
                text = _message_user_text(msg)
                if text:
                    return text
        text = _text_from_content(data.get("prompt"))
        if text:
            return text
    if etype == "model.completed":
        # QC 格式兜底：messagesSnapshot 首条有正文 user
        snapshot = data.get("messagesSnapshot")
        if isinstance(snapshot, list):
            for msg in snapshot:
                text = _message_user_text(msg)
                if text:
                    return text
    return ""


def _first_user_text(path: str) -> tuple[str, float]:
    """取 session jsonl 首条有正文 user 的 (文本, 事件 ts)。

    缺失时返回 ("", 0.0)，调用方按无主文本处理并告警（设计 §5.5：不做 compact/stub 深兜底）。
    """
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            text = _event_user_text(obj)
            if text:
                ts = obj.get("ts")
                try:
                    return text, float(ts)
                except (TypeError, ValueError):
                    return text, 0.0
    return "", 0.0


# ============================================================================
# 主 session 识别（设计 §5.5 find_main_sessions）
# ============================================================================

def find_main_sessions(jsonl_paths: Iterable[str]) -> list[tuple[str, str, float]]:
    """从候选 session jsonl 中挑出主 session，返回 [(path, first_user_text, ts)]。

    主 session = 首轮 user 正文非空且不以 ``[Subagent Context]`` 开头；
    ≥2 个主 session → 按 ts 取最新（同首轮 user 重跑场景，参照 qc 归一逻辑）。
    无主文本的文件按非主处理并告警。
    """
    mains: list[tuple[str, str, float]] = []
    for path in jsonl_paths:
        text, ts = _first_user_text(path)
        if not text:
            logger.warning("[locate] session 无首轮 user 正文, 按非主处理: %s", path)
            continue
        if text.startswith(_SUBAGENT_PREFIX):
            continue
        mains.append((path, text, ts))
    if len(mains) >= 2:
        mains.sort(key=lambda item: item[2])
        keep = mains[-1]
        dropped = [p for p, _t, _s in mains[:-1]]
        logger.info("[locate] 双主 session, 按最新 ts 取胜 %s (落选: %s)", keep[0], dropped)
        return [keep]
    return mains


# ============================================================================
# 轮完成计数（设计 §4.4）
# ============================================================================

def _parse_event_stream(objs: list[dict]) -> list[SessionTurn]:
    """事件流格式 → SessionTurn 序列（data.turn 显式轮号）。

    轮 t completed ⟺ 存在 (turn=t) 的 assistant/message 步骤：消息含正文文本，
    且该 (turn, step) 无伴随 tool/call（= plain 最终回复，与 analyze_trajectory
    的 plain_rounds 判定同构）。turn 的 user 正文以 ``[Subagent Context]`` 开头
    → 该轮窗口整体跳过（子代理消息不计轮）。
    """
    tool_steps: dict = {}       # (turn, step) -> bool(伴随 tool/call)
    assistant_text: dict = {}   # (turn, step) -> 最终正文文本（空串=无正文）
    first_ts: dict = {}         # turn -> 首事件 ts
    prompt_text: dict = {}      # turn -> 首条有正文 user 文本
    run_ids: dict = {}          # turn -> 该轮首个非空 runId

    for obj in objs:
        etype = obj.get("type")
        data = obj.get("data") or {}
        if not isinstance(data, dict):
            continue
        run_id = str(obj.get("runId") or "")
        ts = obj.get("ts")
        try:
            ts = float(ts)
        except (TypeError, ValueError):
            ts = 0.0

        if etype in ("assistant/message", "tool/call", "user/message"):
            turn = data.get("turn")
            if not isinstance(turn, int):
                continue
            first_ts.setdefault(turn, ts)
            if run_id:
                run_ids.setdefault(turn, run_id)

            if etype == "assistant/message":
                step = data.get("step")
                key = (turn, step if isinstance(step, int) else -1)
                assistant_text[key] = _text_from_content((data.get("message") or {}).get("content"))
            elif etype == "tool/call":
                step = data.get("step")
                key = (turn, step if isinstance(step, int) else -1)
                tool_steps[key] = True
            else:  # user/message
                text = _text_from_content((data.get("message") or {}).get("content"))
                if text:
                    prompt_text.setdefault(turn, text)

    turns: list[SessionTurn] = []
    all_turns = set(first_ts) | set(prompt_text)
    for turn in sorted(all_turns):
        p_text = prompt_text.get(turn, "")
        skipped = bool(p_text) and p_text.startswith(_SUBAGENT_PREFIX)
        completed = False
        if not skipped:
            steps = {step for (t, step) in assistant_text if t == turn}
            completed = any(
                (assistant_text.get((turn, step)) or "") and not tool_steps.get((turn, step))
                for step in steps
            )
        turns.append(SessionTurn(
            turn=turn,
            completed=completed,
            run_id=run_ids.get(turn, ""),
            ts=first_ts.get(turn, 0.0),
        ))
    return turns


def _call_snapshot_messages(call: dict) -> list:
    """一次 QC 调用的编译消息列表（仅 context.compiled / prompt.submitted）。

    注意不含 model.completed.messagesSnapshot：完成快照恒以 assistant/toolResult 结尾，
    对「末条是否新鲜 prompt」的判定没有信息量（TKT-0230 同口径），只在轮完成判定用。
    """
    events = call.get("events") or {}
    for etype in ("context.compiled", "prompt.submitted"):
        data = (events.get(etype) or {}).get("data") or {}
        messages = data.get("messages")
        if isinstance(messages, list) and messages:
            return messages
    return []


def _call_turn_start(call: dict) -> tuple[str, bool]:
    """判定一次调用是否开启新轮。返回 (prompt 文本, 是否新鲜 prompt)。

    轮起点 = 编译消息列表中最后一条消息是 user 且为新鲜文本 prompt
    （非 toolResult / 非 ``[Subagent Context]`` 前缀）；末条是 toolResult/assistant
    → 同轮继续。消息列表缺失/为空（stub）时兜底同事件 data.prompt（context.compiled /
    prompt.submitted 携带的本次调用用户输入原文）。
    """
    events = call.get("events") or {}
    for etype in ("context.compiled", "prompt.submitted"):
        data = (events.get(etype) or {}).get("data") or {}
        messages = data.get("messages")
        if isinstance(messages, list) and messages:
            last = messages[-1]
            if isinstance(last, dict) and str(last.get("role", "")).lower() == "user":
                text = _text_from_content(last.get("content"))
                if text and not text.startswith(_SUBAGENT_PREFIX):
                    return text, True
            return "", False
        text = _text_from_content(data.get("prompt"))
        if text and not text.startswith(_SUBAGENT_PREFIX):
            return text, True
    return "", False


def _call_completed(call: dict) -> bool:
    """该调用是否存在带最终文本、无 pending toolCalls 的 model.completed。"""
    events = call.get("events") or {}
    data = (events.get("model.completed") or {}).get("data") or {}
    snapshot = data.get("messagesSnapshot")
    final_text = ""
    pending_tool = False
    if isinstance(snapshot, list):
        # 末条 assistant 消息 = 本次调用的最终回复；含 tool_use block → pending toolCalls
        for msg in reversed(snapshot):
            if isinstance(msg, dict) and str(msg.get("role", "")).lower() == "assistant":
                content = msg.get("content")
                if isinstance(content, list):
                    pending_tool = any(
                        isinstance(b, dict) and b.get("type") in ("tool_use", "toolCall")
                        for b in content
                    )
                final_text = _text_from_content(content)
                break
    else:
        # snapshot 被 stub 掉时兜底 model.completed 顶层的 message/content 字段
        final_text = _text_from_content(data.get("message") or data.get("content"))
    return bool(final_text) and not pending_tool


def _parse_qc_calls(objs: list[dict]) -> list[SessionTurn]:
    """QC 调用格式 → SessionTurn 序列（session.started…session.ended 分组，同构 group_calls）。"""
    calls: list[dict] = []
    current: dict | None = None
    for obj in objs:
        etype = obj.get("type")
        if etype == "session.started" and current is not None:
            calls.append(current)
            current = None
        if current is None:
            current = {"run_id": str(obj.get("runId") or ""), "ts": 0.0, "events": {}}
            try:
                current["ts"] = float(obj.get("ts"))
            except (TypeError, ValueError):
                pass
        if etype:
            current["events"][etype] = {"ts": obj.get("ts"), "data": obj.get("data") or {}}
        elif current is not None and not current["run_id"]:
            current["run_id"] = str(obj.get("runId") or "")
    if current is not None:
        calls.append(current)

    # 按轮窗口分组：turn-start 调用开启一轮，其后同轮调用（末条 toolResult）归入同轮
    turns: list[SessionTurn] = []
    window: list[dict] = []      # 当前轮的全部调用
    window_prompt = ""
    window_ts = 0.0
    window_run_id = ""
    turn_no = 0

    def _flush():
        nonlocal window
        if not window:
            return
        completed = _call_completed(window[-1])
        # 子代理窗口整段跳过：不计轮，也不占用轮号
        if window_prompt.startswith(_SUBAGENT_PREFIX):
            window = []
            return
        turns.append(SessionTurn(
            turn=turn_no, completed=completed,
            run_id=window_run_id, ts=window_ts,
        ))

    for call in calls:
        prompt, is_start = _call_turn_start(call)
        if is_start:
            _flush()
            turn_no += 1
            window = [call]
            window_prompt = prompt
            window_ts = call.get("ts") or 0.0
            window_run_id = call.get("run_id") or window_run_id
        elif window:
            window.append(call)
            if not window_run_id:
                window_run_id = call.get("run_id") or ""
        # window 为空且非 turn-start（如文件从某轮中段开始）→ 丢弃，不猜
    _flush()
    return turns


def count_completed_turns(session_path: str) -> tuple[int, list[str], list[SessionTurn]]:
    """主 session 轮计数。返回 (k, run_ids, turns)。

    事件流 / QC 两种解析器各出一份 SessionTurn 序列，按轮号合并（两份都有意见的轮
    取「语义一致」——completed 相与；只有一份有意见的轮采信该份）；
    k = max{t : t completed}。run_ids 为全部事件顶层 runId 去重序列。
    """
    objs = _load_jsonl(session_path)
    ev_turns = _parse_event_stream(objs)
    qc_turns = _parse_qc_calls(objs)

    by_turn: dict[int, SessionTurn] = {}
    for t in ev_turns:
        by_turn[t.turn] = t
    for t in qc_turns:
        if t.turn in by_turn:
            prev = by_turn[t.turn]
            prev.completed = prev.completed and t.completed   # 两份都 completed 才算完成
            prev.run_id = prev.run_id or t.run_id
            prev.ts = prev.ts or t.ts
        else:
            by_turn[t.turn] = t

    run_ids: list[str] = []
    for obj in objs:
        rid = str(obj.get("runId") or "")
        if rid and rid not in run_ids:
            run_ids.append(rid)

    k = max((t.turn for t in by_turn.values() if t.completed), default=0)
    ordered = [by_turn[t] for t in sorted(by_turn)]
    return k, run_ids, ordered


# ============================================================================
# run_id 选取（权威锚 = trajectories 目录名）
# ============================================================================

def pick_run_id(snapshot_dirs: list[str], session_run_ids: list[str]) -> str:
    """从 OBS logs/trajectories/ 目录名中选权威 run_id；不可定返回空串（调用方落选不猜）。

    唯一目录直接取；多目录时与 session runId 集合交集取最新（目录名含时间戳前缀，
    字典序即时间序）；交集为空/目录缺失 → 空串。
    """
    dirs = sorted({d for d in snapshot_dirs if d})
    if not dirs:
        return ""
    if len(dirs) == 1:
        return dirs[0]
    overlap = [d for d in dirs if d in set(session_run_ids)]
    if not overlap:
        return ""
    return overlap[-1]


# ============================================================================
# 快照与 manifest（设计 §4.1 / §5.5）
# ============================================================================

def snapshot_resume_turn(snapshot_path: str) -> int:
    """读 T1 快照，返回续跑起点 resume_from_turn = len(turns)+1。

    快照缺失 / JSON 非法 / turns 非非空 list → 0（调用方落选）。
    """
    try:
        with open(snapshot_path, encoding="utf-8") as f:
            snap = json.load(f)
        turns = snap.get("turns") if isinstance(snap, dict) else None
        if isinstance(turns, list) and turns:
            return len(turns) + 1
    except (OSError, json.JSONDecodeError):
        pass
    return 0


def build_manifest_entry(snapshot_path: str, run_id: str, mode: str = "") -> dict | None:
    """按 manifest 契约组装单任务条目（openclaw 三字段；DSH 追加 mode 第 4 字段）。"""
    resume_from_turn = snapshot_resume_turn(snapshot_path)
    if resume_from_turn <= 1 or not run_id:
        return None
    entry = {
        "run_id": run_id,
        "resume_from_turn": resume_from_turn,
        "snapshot_path": os.path.abspath(snapshot_path),
    }
    if mode:
        entry["mode"] = mode
    return entry


def write_manifest_atomic(manifest_path: str, manifest: dict) -> None:
    """manifest 原子写（tmp + rename）；在 SFS Turbo/NFSv3 不支持 rename 时回退校验原地写。"""
    parent = os.path.dirname(manifest_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    tmp = manifest_path + ".tmp"
    tmp_active = True
    try:
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
        try:
            os.replace(tmp, manifest_path)
            tmp_active = False
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOSYS, errno.EOPNOTSUPP, errno.EXDEV):
                raise
            with open(manifest_path, "wb") as dst:
                dst.write(payload)
                dst.flush()
            if os.path.getsize(manifest_path) != len(payload):
                raise OSError(errno.EIO, f"manifest 写入字节数不匹配: {manifest_path}")
    finally:
        if tmp_active and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ============================================================================
# 编排入口（设计 §5.5 locate_resume）
# ============================================================================

def find_session_files(staging_dir: str) -> list[str]:
    """staging 下 ``agents/**`` 的 session jsonl（排除 *trajectory*，同 find_openclaw_sessions）。"""
    out: list[str] = []
    agents_dir = os.path.join(staging_dir, "agents")
    for root, _dirs, files in os.walk(agents_dir):
        for fn in sorted(files):
            if fn.endswith(".jsonl") and "trajectory" not in fn:
                out.append(os.path.join(root, fn))
    return out


def find_snapshot_dirs(staging_dir: str) -> list[str]:
    """staging 下 ``trajectories/`` 的 run_id 目录名列表（权威锚）。"""
    root = os.path.join(staging_dir, "trajectories")
    if not os.path.isdir(root):
        return []
    return [name for name in os.listdir(root) if os.path.isdir(os.path.join(root, name))]


def locate_resume(staging_dir: str, config_name: str, traj_save_path: str = "") -> LocateResult:
    """单任务断点定位编排：主 session → 轮计数 → run_id → 快照交叉校验。

    staging 布局（instances._resume_failed_worker 拉取产物）：
      <staging>/agents/**                      session jsonl
      <staging>/trajectories/<run_id>/*.json   T1 快照（logs/trajectories 展平拉取）
    """
    res = LocateResult(ok=False, config_name=config_name)

    sessions = find_main_sessions(find_session_files(staging_dir))
    if not sessions:
        res.reason = "no_main_session: staging 无主 session jsonl"
        return res
    session_file = sessions[0][0]

    k, run_ids, _turns = count_completed_turns(session_file)
    res.session_file = session_file
    res.k = k
    if k <= 0:
        res.reason = "no_completed_turn: 主 session 无已完成轮, 无断点可续"
        return res

    run_id = pick_run_id(find_snapshot_dirs(staging_dir), run_ids)
    if not run_id:
        res.reason = (
            f"run_id_undetermined: trajectories 目录={find_snapshot_dirs(staging_dir)} "
            f"session runId={run_ids[:5]}"
        )
        return res
    res.run_id = run_id

    session_name = os.path.splitext(os.path.basename(session_file))[0]
    snap_root = os.path.join(staging_dir, "trajectories", run_id)
    snapshot = os.path.join(snap_root, f"{session_name}.json")
    if not os.path.isfile(snapshot):
        # session jsonl 与快照名不一致时回退缺省 main
        fallback = os.path.join(snap_root, "main.json")
        if os.path.isfile(fallback):
            snapshot = fallback
        else:
            res.reason = f"snapshot_missing: {snapshot} 不存在"
            return res
    res.snapshot_rel = os.path.relpath(snapshot, staging_dir)

    k_snap = snapshot_resume_turn(snapshot)
    if k_snap <= 1:
        res.reason = f"snapshot_invalid: 快照 turns 为空或不可解析 ({snapshot})"
        return res
    if k_snap - 1 != k:
        warn = f"cross_check_mismatch: session k={k} vs 快照 turns={k_snap - 1}, 以快照为准"
        logger.warning("[locate] %s %s: %s", config_name, os.path.basename(session_file), warn)
        res.warnings.append(warn)

    res.ok = True
    return res


# ============================================================================
# DSH 定位（2026-11-27）：直接消费 harness 自己写的 Trajectory 快照
# ============================================================================

def _dsh_snapshot_turns(snapshot_path: str) -> tuple[int, str]:
    """校验 DSH 快照(exeuctor 的 Trajectory JSON)：turns 必须为 1..k 连续。

    与 ``openclaw-task/src/executor.load_resume_trajectory`` 的校验保持一致 ——
    定位侧先挡掉非法快照，避免把坏文件交给 hive --resume 后在沙箱里才失败。
    """
    try:
        with open(snapshot_path, encoding="utf-8") as f:
            snap = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        return 0, f"unreadable({e})"
    if not isinstance(snap, dict):
        return 0, "not_object"
    turns = snap.get("turns")
    if not isinstance(turns, list) or not turns:
        return 0, "empty_turns"
    nums = [t.get("turn") for t in turns if isinstance(t, dict)]
    if len(nums) != len(turns):
        return 0, "malformed_turn"
    if nums != list(range(1, len(nums) + 1)):
        return 0, f"turn_not_contiguous({nums[:8]})"
    return len(turns), ""


# ============================================================================
# DSH 恢复模式判定（2026-12-01 Phase 2）：staging 的 raw session 能否支撑 native
# ============================================================================

# staging 下 obsutil 拉取 ``<base>/logs/dsh_harness/home/sessions`` 后的落点
# （obsutil cp src dest 会追加源 basename，故为 <staging>/sessions）。
_DSH_SESSIONS_DIRNAME = "sessions"


def _snapshot_session_name(snapshot_path: str) -> str:
    """读 DSH 快照的 session_name（缺省 main）；不可读时按 main。"""
    try:
        with open(snapshot_path, encoding="utf-8") as f:
            snap = json.load(f)
    except (OSError, json.JSONDecodeError):
        return "main"
    name = snap.get("session_name") if isinstance(snap, dict) else None
    return str(name).strip() if isinstance(name, str) and name.strip() else "main"


def _read_session_header_id(path: str) -> str | None:
    """读 raw session.jsonl 首行 header 的 id；读不到返回 None。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("type") == "session":
                    value = obj.get("id")
                    return str(value) if value is not None else None
                return None
    except (OSError, ValueError):
        return None
    return None


def _count_turn_ends(path: str) -> tuple[int, str]:
    """统计 raw session.jsonl 的 ``turn/end`` 条数；坏行返回 (0, 原因)。

    与 harness 侧 ``dsh_session_preflight.align_session_log`` 同口径：原生续跑要求
    会话日志的 turn/end 数不少于轨迹快照的 k（多出的半轮由 harness 截断）。
    """
    completed = 0
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f, 1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    return 0, f"session.jsonl 第 {idx} 行非法 JSON, 按 turn"
                if isinstance(obj, dict) and obj.get("type") == "turn/end":
                    completed += 1
    except OSError as e:  # noqa: BLE001
        return 0, f"读取 session.jsonl 失败({e}), 按 turn"
    return completed, ""


def find_dsh_session_log(staging_dir: str, run_id: str, base_session: str) -> tuple[str, str]:
    """在 staging 的 sessions 树里找本会话 raw session.jsonl。

    返回 ``(path_or_"", 未命中原因)``。目录布局同 harness 侧：
    ``sessions/<agent>/<base_session>_<run_id>/--<cwd>--/<encoded>/session.jsonl``。
    优先 header id = ``<agent>-<base_session>_<run_id>`` 精确匹配；未命中且只有
    一个 raw 候选时接受它；多个候选拒绝（含 evaluator 的 ``eval_`` 会话不匹配本目录名）。
    """
    root = os.path.join(staging_dir, _DSH_SESSIONS_DIRNAME)
    if not os.path.isdir(root):
        return "", f"no_sessions: staging 无 {_DSH_SESSIONS_DIRNAME}/ 目录"
    target = f"{base_session}_{run_id}"
    raws: list[tuple[str, str]] = []
    zsts: list[str] = []
    try:
        agents = sorted(os.listdir(root))
    except OSError as e:  # noqa: BLE001
        return "", f"no_sessions: 读取 {root} 失败({e})"
    for agent in agents:
        base = os.path.join(root, agent, target)
        if not os.path.isdir(base):
            continue
        for dirpath, _dirs, files in os.walk(base):
            for fn in files:
                path = os.path.join(dirpath, fn)
                if fn.endswith(".jsonl"):
                    raws.append((agent, path))
                elif fn.endswith(".jsonl.zstd"):
                    zsts.append(path)
    if not raws:
        if zsts:
            return "", f"zstd 压缩会话无法对齐(compression 应为 none): {zsts[0]}"
        return "", f"no_session: 未找到 {target}/session.jsonl"
    matched = [
        (agent, path) for agent, path in raws
        if _read_session_header_id(path) == f"{agent}-{target}"
    ]
    if matched:
        return matched[0][1], ""
    if len(raws) == 1:
        path = raws[0][1]
        return path, f"header id 未命中预期, 按唯一候选 {path}"
    return "", f"ambiguous_sessions: 候选过多且 header id 未命中: {[p for _a, p in raws]}"


def decide_dsh_recover_mode(
    staging_dir: str, run_id: str, base_session: str, k: int,
) -> tuple[str, str]:
    """判定 DSH 续跑模式：返回 ``(native|turn, 依据)``。

    native 要求 staging 里存在本会话 raw session.jsonl，且 turn/end 数 ≥ 快照 k；
    其余情况一律 turn（交由 harness 隔离旧会话、从轮边界重跑）。
    """
    if k <= 0:
        return "turn", "k<=0(无已完成轮)"
    path, why = find_dsh_session_log(staging_dir, run_id, base_session)
    if not path:
        return "turn", why
    if why:
        logger.warning("[locate] DSH session 候选告警 %s: %s", path, why)
    completed, parse_error = _count_turn_ends(path)
    if parse_error:
        return "turn", parse_error
    if completed < k:
        return "turn", f"会话只有 {completed} 个 turn/end, 少于快照 k={k}"
    reason = f"ok(completed_turns={completed})"
    return "native", f"{reason}; {why}" if why else reason


def locate_resume_dsh(staging_dir: str, config_name: str = "") -> LocateResult:
    """DSH 断点定位：直接用 ``logs/trajectories/<run_id>/<session>.json``。

    与 openclaw 不同，DSH 不需要解析 gateway session jsonl —— executor 每轮覆盖写的
    Trajectory 快照就是续跑消费物（契约与 T1 快照一致：``turns`` + ``session_name``）。
    staging 布局（instances._pull_resume_staging 拉取产物）：
      <staging>/trajectories/<run_id>/<session>.json
      <staging>/sessions/**                    raw session.jsonl（mode 判定用，可缺）
    """
    res = LocateResult(ok=False, config_name=config_name)

    run_dirs = find_snapshot_dirs(staging_dir)
    if not run_dirs:
        res.reason = "no_snapshot: staging 无 trajectories/<run_id> 目录"
        return res
    if len(run_dirs) > 1:
        # DSH 正常一次运行只有一个 run_id；旧目录残留才可能多，取最新并留痕。
        run_dirs.sort(
            key=lambda name: os.path.getmtime(os.path.join(staging_dir, "trajectories", name)),
            reverse=True,
        )
        res.warnings.append(f"multiple_run_ids: {run_dirs[:5]}, 取最新 {run_dirs[0]}")
    run_id = run_dirs[0]
    res.run_id = run_id

    snap_root = os.path.join(staging_dir, "trajectories", run_id)
    candidates = sorted(fn for fn in os.listdir(snap_root) if fn.endswith(".json"))
    if not candidates:
        res.reason = f"no_snapshot: {snap_root} 无 *.json"
        return res

    by_name = {fn: os.path.join(snap_root, fn) for fn in candidates}
    snapshot = None
    for preferred in ("main.json", "query1.json"):
        if preferred in by_name:
            snapshot = by_name[preferred]
            break
    if snapshot is None:
        # 多 session：取 turns 最多者（与 openclaw「只续第一个匹配 query」同口径）。
        best_k = 0
        for path in by_name.values():
            k, _ = _dsh_snapshot_turns(path)
            if k > best_k:
                snapshot, best_k = path, k
        if snapshot is None:
            res.reason = f"snapshot_invalid: {candidates} 均无合法 turns"
            return res
    if len(candidates) > 1:
        res.warnings.append(
            f"multiple_sessions: {candidates}, 续跑 {os.path.basename(snapshot)}"
        )

    k, problem = _dsh_snapshot_turns(snapshot)
    if k <= 0:
        res.reason = f"snapshot_invalid: {os.path.basename(snapshot)} {problem}"
        return res

    res.k = k
    res.snapshot_rel = os.path.relpath(snapshot, staging_dir)
    # Phase 2：staging 已最佳努力拉回 sessions；有够轮数的 raw 会话走 native，否则 turn。
    res.mode, res.mode_reason = decide_dsh_recover_mode(
        staging_dir, run_id, _snapshot_session_name(snapshot), k,
    )
    res.ok = True
    return res
