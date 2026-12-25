"""将 Hive 已下载的主会话离线导出为 Roller 轨迹、ACTF 和普通 SFT。

支持 OpenClaw、OpenClaw TUI、Hermes、Claude Code、Codex、Pi、DSH 和 TaiChu。
平台在下载完成后或点击已下载的任务时，将转换结果写入任务的 roller/ 目录。

在 Linux / WSL 的 platform 目录运行，使用 Python 3.10 及以上版本：
  python -m pip install roller-agent==0.8.0
  python offline/export_roller.py --local <任务或批次目录> [更多目录 ...] -o <独立空目录>

每个主会话保留 trace.jsonl。原生 JSONL 直接复制，SQLite 按序还原，Hermes 和 DSH
转为事件流。仅在转换和校验通过时写 ACTF、普通 SFT。sft.jsonl 汇总有效的普通
SFT，可以为空。Pi 的逐次调用分段不混入普通 SFT。TaiChu 保留原生账本，借用
OpenClaw 的消息转换规则生成 ACTF。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    import zstandard
    from roller.actf.claude_code import extract_anthropic_wire_context, session_request_context
    from roller.actf.codex import session_tools
    from roller.actf.deepseek import deepseek_events_to_actf
    from roller.actf.hermes import hermes_events_to_actf
    from roller.actf.openclaw import openclaw_events_to_actf
    from roller.actf.pi_session import convert_pi_session_trace, read_pi_session
    from roller.capture import read_jsonl
    from roller.codex_tools import tool_snapshot
    from roller.compaction_sft import has_main_compaction
    from roller.harness_registry import convert_native_trace
    from roller.pi_session_sft import build_pi_session_sft
    from roller.sft import SFTConversionError, actf_to_sft, normalize_sft_record
    from roller.storage import atomic_write_json, safe_component, write_jsonl
    from roller.wire_transforms import extract_wire_tools
except ModuleNotFoundError as exc:
    if __name__ != "__main__":
        raise
    if exc.name == "fcntl":
        raise SystemExit("Roller 0.8.0 依赖 fcntl，请使用 Linux 或 WSL 运行") from exc
    raise SystemExit(f"缺少 {exc.name}，请执行 python -m pip install roller-agent==0.8.0") from exc


def _proxy_rows(task: Path, response_ids: set[str] | None = None):
    """流式读取代理记录。OpenClaw、Claude 只接受本会话的响应 ID。"""
    # None 表示由调用方按协议匹配。空集合表示该会话没有可匹配的响应，不能放宽为全量。
    if response_ids is not None and not response_ids:
        return
    for path in sorted((task / "logs_proxy/traj/data").glob("*.jsonl")):
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict) or not isinstance(row.get("req"), dict):
                    continue
                res = row.get("res") or {}
                if not res or res.get("status_code") not in (None, 200):
                    continue
                if response_ids is None:
                    yield row
                    continue
                # 流式与非流式协议的响应 ID 可能在外层，也可能位于某个事件的子对象中。
                for part in res.get("chunks") or [res.get("json")]:
                    if not isinstance(part, dict):
                        continue
                    if any(isinstance(x, dict) and x.get("id") in response_ids
                           for x in (part, part.get("message"), part.get("response"), part.get("item"))):
                        yield row
                        break


def _openclaw(task: Path, path: Path, sid: str, tmp: Path):
    """主会话提供消息和用量，运行事件提供系统提示词，代理记录补齐实际发送的工具定义。"""
    events = []
    if path.suffix == ".sqlite":
        # 新版 TUI 会将同一个会话的事件分存为明文和 Zstd 压缩块，必须按 seq 合并。
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            columns = {r[1] for r in db.execute("PRAGMA table_info(transcript_events)")}
            blob = "event_zstd" if "event_zstd" in columns else "NULL"
            zstd = zstandard.ZstdDecompressor()
            rows = [json.loads(text or zstd.decompress(data)) for text, data in db.execute(
                f"SELECT event_json, {blob} FROM transcript_events WHERE session_id=? ORDER BY seq", (sid,))]
            if db.execute("PRAGMA table_info(trajectory_runtime_events)").fetchone():
                events = [json.loads(r[0]) for r in db.execute(
                    "SELECT event_json FROM trajectory_runtime_events WHERE session_id=? "
                    "AND event_json IS NOT NULL ORDER BY seq", (sid,))]
    else:
        rows = read_jsonl(path)
        sidecar = path.with_suffix(".trajectory.jsonl")
        if sidecar.is_file():
            events = read_jsonl(sidecar)
    replies = [r["message"] for r in rows if r.get("type") == "message"
               and r["message"].get("role") == "assistant"]
    contexts = [e["data"] for e in events if e["type"] == "context.compiled"]
    prompts = [c["systemPrompt"] for c in contexts if isinstance(c.get("systemPrompt"), str) and c["systemPrompt"]]
    ids = {m["responseId"] for m in replies if m.get("responseId")}
    # wire 和 cache 是 Roller 读取上下文的临时输入，不作为沙箱交付物发布。
    wire, cache = tmp / "wire.jsonl", tmp / "cache.jsonl"
    write_jsonl(wire, ({"body": r["req"]} for r in _proxy_rows(task, ids)))
    tools = extract_wire_tools(wire)
    prompt, schemas = extract_anthropic_wire_context(wire)
    # Anthropic 的工具参数使用 input_schema，需转换为 Roller 的 function.parameters。
    if schemas and any("input_schema" in t for t in tools or []):
        tools = schemas
    if not prompts:
        # TUI 可能只保存了截断标记。此时只用实际发送的系统消息。
        with wire.open("rb") as stream:
            system = prompt or next((m["content"] for line in stream
                                     for m in json.loads(line)["body"].get("messages", [])
                                     if m.get("role") == "system" and isinstance(m.get("content"), str)), "")
        if system:
            prompts.append(system)
    if not tools and contexts and contexts[0].get("tools"):
        tools = [{"type": "function", "function": t} for t in contexts[0]["tools"]]
    write_jsonl(cache, ({"stage": "stream:context", "system": s} for s in prompts))
    if path.suffix == ".sqlite":
        path = tmp / "trace.jsonl"
        write_jsonl(path, rows)
    actf = convert_native_trace("openclaw", path, tmp / "actf.json", cache_trace=cache, wire_trace=wire, tools=tools)
    reason = None
    if any(r.get("type") == "compaction" for r in rows) or any(
        e["type"] == "model.completed" and e["data"].get("compactionCount") for e in events
    ):
        reason = "上下文已压缩"
    elif replies and replies[-1].get("stopReason") in {"error", "aborted", "length"}:
        reason = "会话异常终止"
    elif any(":subagent:" in e.get("sessionKey", "") for e in events):
        reason = "子 Agent 会话"
    elif not prompts:
        reason = "缺少可核对的系统提示词"
    model = next((m["model"] for m in replies if m.get("model")), "unknown")
    return actf, model, reason, path


def _hermes_calls(task: Path, session: dict):
    """按工具调用 ID 或唯一的回复正文关联。只还原能与会话互证的 Chat 响应。"""
    # 每个键只允许匹配一次。重复键记为 None，避免把重试或另一轮的响应套到当前消息上。
    calls = {}
    for row in _proxy_rows(task):
        req, res = row["req"], row["res"]
        if req.get("model") != session.get("model") or not req.get("messages"):
            continue
        if row["path"].endswith("/messages"):
            # Anthropic 的原始响应不是 Hermes SDK 返回的 Chat 对象，只回填可核对的用量。
            parts = res.get("chunks") or []
            ids = tuple(c["content_block"]["id"] for c in parts
                        if (c.get("content_block") or {}).get("type") == "tool_use")
            usage = next((c["usage"] for c in parts if c.get("type") == "message_delta" and c.get("usage")), {})
            if ids and "input_tokens" in usage and "output_tokens" in usage:
                cached = usage.get("cache_read_input_tokens", 0)
                tokens = {"prompt_tokens": usage["input_tokens"] + cached + usage.get("cache_creation_input_tokens", 0),
                          "completion_tokens": usage["output_tokens"]}
                if "cache_read_input_tokens" in usage:
                    tokens["prompt_tokens_details"] = {"cached_tokens": cached}
                calls[ids] = None if ids in calls else (None, None, tokens)
            continue
        if not row["path"].endswith("/completions"):
            continue
        response = res.get("json") or {}
        if res.get("chunks"):
            # SSE 的工具参数和思考文本可能跨多个 delta，不能取最后一个块。
            msg, tools, finish = {}, {}, None
            for part in res["chunks"]:
                for field in ("id", "model", "created", "system_fingerprint", "usage"):
                    if field in part and (field != "usage" or part[field]):
                        response[field] = part[field]
                if part.get("object") == "chat.completion.chunk":
                    response["object"] = "chat.completion"
                for choice in part.get("choices") or []:
                    if choice.get("index") != 0:
                        continue
                    finish = choice.get("finish_reason") or finish
                    delta = choice.get("delta") or {}
                    if delta.get("role"):
                        msg["role"] = delta["role"]
                    for field in ("content", "reasoning_content", "reasoning"):
                        if delta.get(field) is not None:
                            msg[field] = msg.get(field, "") + delta[field]
                    # 同一轮可并行调用多个工具，按 index 合并各自的名称和参数片段。
                    for call in delta.get("tool_calls") or []:
                        tool = tools.setdefault(call["index"], {"function": {}})
                        tool.update({k: call[k] for k in ("id", "type") if call.get(k)})
                        for k, v in (call.get("function") or {}).items():
                            if v:
                                tool["function"][k] = tool["function"].get(k, "") + v
            if not finish:
                continue
            if tools:
                msg["tool_calls"] = [tools[i] for i in sorted(tools)]
            response["choices"] = [{"index": 0, "message": msg, "finish_reason": finish}]
        if len(response.get("choices") or []) != 1:
            continue
        msg = response["choices"][0]["message"]
        key = tuple(t["id"] for t in msg.get("tool_calls") or []) or msg.get("content")
        if not key or not isinstance(key, (str, tuple)):
            continue
        # 纯文本回复没有调用 ID，额外核对系统提示词，排除同模型的其他会话。
        if isinstance(key, str) and not any(
            m.get("role") == "system" and m.get("content") == session.get("system_prompt")
            for m in req["messages"]
        ):
            continue
        calls[key] = None if key in calls else (row.get("ts"), req, response)
    return calls


def _hermes(task: Path, path: Path):
    """以会话文件为准排列消息，仅用 SQLite 补时间、用已匹配的代理记录还原调用。"""
    session = json.loads(path.read_bytes())
    sid = session["session_id"]
    profile = path.parents[1]
    reason = None
    log = profile / "logs/agent.log"
    if log.is_file():
        with log.open(encoding="utf-8", errors="replace") as stream:
            if any(f"[{sid}]" in line and "context compression started" in line.lower() for line in stream):
                reason = "上下文已压缩"

    # 数据库可能还含有已压缩的历史。只使用能唯一定位到原消息的落盘时间。
    times = {}
    zone = None
    # OBS 中数据库对象和目录同名，下载后数据库位于 profiles/<名称>/<名称>。
    db_path = profile / profile.name
    if db_path.is_file():
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            # 代理 ts 是沙箱本地时间。只在同一会话的本地起点与 Unix 时间可互证时换算。
            session_columns = {r[1] for r in db.execute("PRAGMA table_info(sessions)")}
            if session.get("session_start") and {"id", "started_at"} <= session_columns:
                start = db.execute("SELECT started_at FROM sessions WHERE id=?", (sid,)).fetchone()
                local = datetime.fromisoformat(session["session_start"])
                if start and start[0] and local.tzinfo is None:
                    delta = local.replace(tzinfo=timezone.utc).timestamp() - start[0]
                    # 按 15 分钟取整。起点误差达到 1 分钟或偏移超过 14 小时就不推断时区。
                    offset = round(delta / 900) * 900
                    if abs(delta - offset) < 60 and abs(offset) <= 14 * 3600:
                        zone = timezone(timedelta(seconds=offset))
            columns = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
            if {"session_id", "role", "content", "tool_call_id", "tool_calls", "timestamp"} <= columns:
                for role, text, tid, tools, ts in db.execute(
                    "SELECT role,content,tool_call_id,tool_calls,timestamp FROM messages WHERE session_id=?", (sid,)
                ):
                    key = role, tid or tuple(t["id"] for t in json.loads(tools or "[]") or []) or text
                    times[key] = None if key in times else ts

    events = []
    calls = _hermes_calls(task, session)
    for m in session["messages"]:
        msg = {k: v for k, v in m.items() if not k.startswith("_")}
        role = msg["role"]
        if role == "tool" and msg.get("tool_name") == msg.get("name"):
            msg.pop("tool_name", None)
        key = msg.get("tool_call_id") or tuple(t["id"] for t in msg.get("tool_calls") or []) or msg.get("content")
        # 多模态内容可能是列表，不能用作关联键，仍保留原始消息。
        can_match = isinstance(key, (tuple, str))
        event = {"type": "message", "message": msg}
        ts = times.get((role, key)) if can_match else None
        if ts:
            event["timestamp"] = datetime.fromtimestamp(ts, timezone.utc).isoformat()
        if role == "assistant":
            call = calls.pop(key, None) if can_match else None
            if "finish_reason" in msg:
                event["finish_reason"] = msg.pop("finish_reason")
            # Anthropic 分支只返回用量，不能用它拼出 Chat 请求和响应。
            if call and call[1] is None:
                event["usage"] = call[2]
            elif call:
                stamp, req, response = call
                choice = response["choices"][0]
                if "content" in msg:
                    choice["message"].setdefault("content", msg["content"])
                request = {k: req[k] for k in ("messages", "tools", "model", "reasoning_effort", "enable_thinking")
                           if k in req}
                if zone and re.fullmatch(r"\d{17}", str(stamp)):
                    sent = datetime.strptime(str(stamp), "%Y%m%d%H%M%S%f").replace(tzinfo=zone)
                    # 只保留回复落盘前 15 分钟内的请求时间，避免时区误判造成时间倒序。
                    if ts and 0 <= ts - sent.timestamp() < 900:
                        request["timestamp"] = sent.astimezone(timezone.utc).isoformat()
                events.append({"type": "request", **request})
                result = {"type": "response", "response": response}
                if response.get("created"):
                    result["timestamp"] = datetime.fromtimestamp(response["created"], timezone.utc).isoformat()
                events.append(result)
                event.update(message=choice["message"], finish_reason=choice.get("finish_reason"))
                if response.get("usage"):
                    event["usage"] = response["usage"]
        events.append(event)
    if not any(e["type"] == "request" for e in events):
        # 旧会话只有会话级上下文，不能据此合成逐次响应和用量。
        context = [{"role": "system", "content": session["system_prompt"]}] if session.get("system_prompt") else []
        events.insert(0, {"type": "request", "model": session.get("model"), "tools": session.get("tools") or [],
                          "messages": context})
    return hermes_events_to_actf(events), session.get("model") or "unknown", reason, events


def _dsh(task: Path, path: Path):
    """将 SDK 保存的 DeepSeek 事件还原为 Roller 的请求和 session.event 通知。"""
    events = []
    model = "unknown"
    reason = None
    request_at = None
    requests = {}
    for row in _proxy_rows(task):
        res = row["res"]
        parts = res.get("chunks") or [res.get("json")]
        # 同一响应的多个分块可重复携带 ID。只有跨请求重复的 ID 才算歧义。
        ids = {(part.get("message") or part).get("id") for part in parts if isinstance(part, dict)}
        for rid in ids - {None, ""}:
            requests[rid] = None if rid in requests else row["req"]
    opener = zstandard.open if path.suffix == ".zstd" else open
    with opener(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            event = json.loads(line)
            kind = event["type"]
            if kind == "session" and event.get("id"):
                events.append({"type": "metadata", "schema": "roller.deepseek-events/v1", "session_id": event["id"]})
            elif kind == "request/header":
                model = event["data"]["header"]["config"]["model"]
                if events and events[0]["type"] == "metadata":
                    events[0]["model"] = model
            elif "data" in event:
                if kind == "step/start":
                    request_at = None
                # 最终消息才携带响应 ID。先记住首个响应块的位置，无分块时用最终消息的位置。
                if request_at is None and kind in {
                    "assistant/chunk", "reasoning-chunks", "text-chunks", "tool-call-chunks", "assistant/message",
                }:
                    request_at = len(events)
                if kind == "assistant/message":
                    # request/header 只是会话级定义。用 SDK 保存的响应 ID 逐轮取真实请求。
                    source = event["data"]["message"].get("source") or {}
                    rid = (source.get("replayState") or {}).get("response", {}).get("responseId")
                    req = requests.pop(rid, None)
                    if not req or req.get("model") != model or not req.get("messages"):
                        raise ValueError("DSH 缺少唯一匹配的代理请求")
                    # Roller 的 DeepSeek 转换器从 messages 和 function 读取系统提示词与工具。
                    # 仅转换 Anthropic 请求中实际存在的字段，保留原有的 Chat 工具定义。
                    body = dict(req)
                    system = body.pop("system", None)
                    if system:
                        if isinstance(system, list):
                            system = "\n".join(block["text"] for block in system)
                        body["messages"] = [{"role": "system", "content": system}, *req["messages"]]
                    if "tools" in body:
                        body["tools"] = []
                        for tool in req["tools"]:
                            if "input_schema" in tool:
                                function = {"name": tool["name"], "parameters": tool["input_schema"]}
                                if "description" in tool:
                                    function["description"] = tool["description"]
                                tool = {"type": "function", "function": function}
                            body["tools"].append(tool)
                    request = {"type": "request", "turn": event["data"]["turn"], "body": body}
                    events.insert(request_at, request)
                    request_at = None
                if kind.startswith("compaction/"):
                    reason = "上下文已压缩"
                op = event.get("surfaceOp")
                if isinstance(op, dict):
                    event["surfaceOp"] = op["op"]
                events.append({"type": "notification", "method": "session.event", "payload": {"event": event}})
    try:
        return deepseek_events_to_actf(events), model, reason, events
    except ValueError as exc:
        # Roller 拒绝历史替换等事件。保留原始语义，不跳过事件强行拼接。
        return None, model, str(exc), events


def _taichu(path: Path):
    """只投影真实的输入、模型回复和工具结果，跳过重复的消息引用和运行检查点。"""
    rows = []
    model = "unknown"
    context = None
    reason = None
    with path.open("rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            event = json.loads(line)
            kind, data = event["event"], event["payload"]
            if kind == "model_input" and context is None:
                context = data
                continue
            if kind == "context_compaction":
                reason = "上下文已压缩"
                continue

            # 账本对同一回复有多种记录，只从 model_output 和 tool_result 各取一次。
            if kind == "message" and data.get("role") == "user":
                msg = data
            elif kind == "model_output":
                msg = dict(data["assistant"], role="assistant")
                model = msg["model"]
                usage = msg.get("usage") or {}
                cache_read = usage.get("cache_read", 0)
                cache_write = usage.get("cache_write", 0)
                cached = cache_read + cache_write
                # TaiChu 的 input 可能已含缓存。用总量反推含缓存输入，再扣除 Roller 会加回的部分。
                msg["usage"] = dict(usage, cacheRead=cache_read, cacheWrite=cache_write)
                if cached:
                    prompt_tokens = usage["total_tokens"] - usage["output"]
                    if prompt_tokens < cached or prompt_tokens not in (usage["input"], usage["input"] + cached):
                        raise ValueError("TaiChu 输入与缓存用量不一致")
                    msg["usage"]["input"] = prompt_tokens - cached
            elif kind == "tool_result":
                msg = {"role": "toolResult", "toolCallId": data["tool_call_id"],
                       "toolName": data["tool_name"], "isError": data["is_error"], "content": data["content"]}
            else:
                continue
            rows.append({"type": "message", "timestamp": event.get("timestamp"), "message": msg})
    if context is None:
        raise ValueError("缺少 TaiChu 模型输入")
    tools = [{"type": "function", "function": t} for t in context["tools"]]
    actf = openclaw_events_to_actf(rows, system_prompts=[context["system_prompt"]], tools=tools)
    return actf, model, reason, path


def _convert(task: Path, kind: str, path: Path, sid: str, tmp: Path):
    """返回 ACTF、模型名、跳过 SFT 的原因和轨迹来源（文件路径或还原后的事件列表）。"""
    dest = tmp / "actf.json"
    if kind == "openclaw":
        return _openclaw(task, path, sid, tmp)
    if kind == "hermes":
        return _hermes(task, path)
    if kind == "dsh":
        return _dsh(task, path)
    if kind == "taichu":
        return _taichu(path)
    if kind == "pi":
        session = read_pi_session(path, session_id=sid)
        actf = convert_pi_session_trace(session, dest)
        model = next((m["model"] for m in session.messages() if m.get("model")), "unknown")
        # Pi 的 SFT 按模型调用分段。这里只校验并记录不可用原因，不把分段混入普通 SFT。
        try:
            build_pi_session_sft(session, path)
        except SFTConversionError as exc:
            actf["sft_unavailable_reason"] = str(exc)
        return actf, model, actf.get("sft_unavailable_reason") or "Pi 仅支持逐次调用分段", path

    if kind == "claude-code":
        # 子 Agent 的记录合并进主轨迹，匹配代理请求时仍只认主会话的响应 ID。
        children = sorted(p for p in (path.with_suffix("") / "subagents").rglob("*.jsonl") if not p.is_symlink())
        if children:
            from roller.harnesses.claude_code import ClaudeCodeHarness
            ClaudeCodeHarness._combine_session_files([path, *children], tmp / "trace.jsonl")
            path = tmp / "trace.jsonl"
        rows = read_jsonl(path)
        replies = [r["message"] for r in rows if r.get("type") == "assistant" and not r.get("isSidechain")]
        ids = {m["id"] for m in replies if m.get("id")}
        wire = tmp / "wire.jsonl"
        write_jsonl(wire, ({"body": r["req"]} for r in _proxy_rows(task, ids)))
        wire = wire if wire.stat().st_size else None
        actf = convert_native_trace(kind, path, dest, wire_trace=wire)
        model = next((m["model"] for m in replies if m.get("model") and m["model"] != "<synthetic>"), "unknown")
        reason = "上下文已压缩" if has_main_compaction(path, kind) else None
        # Roller 导入模式可按调用参数推断 schema。Hive 只交付实际记录的定义。
        _, schemas = extract_anthropic_wire_context(wire) if wire else session_request_context(rows)
        if schemas is None and actf.get("tools"):
            actf["tools"] = None
            reason = "缺少可核对的工具定义"
        return actf, model, reason, path

    # Codex 的工具定义属于每一次 Responses 请求，包括没有工具调用的最后一轮。
    rows = read_jsonl(path)
    session_id = rows[0]["payload"]["id"]
    snapshots = []
    for row in _proxy_rows(task):
        if not session_id or not row["path"].endswith("/responses") or row["req"].get("prompt_cache_key") != session_id:
            continue
        res = row["res"]
        if not (any(c.get("type") == "response.completed" for c in res.get("chunks") or [])
                or (res.get("json") or {}).get("status") == "completed"):
            continue
        snapshots.append({"kind": "codex_tools", "seq": len(snapshots) + 1, "snapshot": tool_snapshot(row["req"])})
    events = [r["payload"].get("type") for r in rows if r["type"] == "event_msg"]
    tools_trace = tmp / "tools.jsonl"
    if snapshots:
        # 每轮完整调用应有一条 token_count。数量不符时不给快照写完整标记。
        if len(snapshots) == events.count("token_count"):
            snapshots.append({"kind": "codex_tools_complete", "request_count": len(snapshots)})
        write_jsonl(tools_trace, snapshots)
    elif session_tools(rows)[1] != "inferred":
        # 传 None 允许 Roller 读取会话自带的工具定义。若只能推断，沿用上面的空快照路径，
        # 让 Roller 将工具标成未采集，避免把推断结果当作真实定义。
        tools_trace = None
    actf = convert_native_trace(kind, path, dest, tools_trace=tools_trace)
    model = next((r["payload"]["model"] for r in rows if r["type"] == "turn_context"
                  and r["payload"].get("model")), "unknown")
    reason = None
    if has_main_compaction(path, kind):
        reason = "上下文已压缩"
    elif "turn_aborted" in events:
        reason = "会话中断"
    return actf, model, reason, path


def _sessions(task: Path):
    """只识别已知的原生产物位置，不遍历工作区、评审或工具生成的文件。"""
    for agent in task.glob("agents/*"):
        if agent.name != "main" and not agent.name.startswith("assistant"):
            continue
        files = [p for p in agent.glob("sessions/*.jsonl") if not p.name.endswith(".trajectory.jsonl")]
        for path in files:
            yield "openclaw", path, ""
        db_path = agent / "agent/openclaw-agent.sqlite"
        if db_path.is_file():
            # 同一目录可能保留不同版本的会话，按 ID 去重，不因存在 JSONL 而漏掉 SQLite。
            existing = {p.stem for p in files}
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                for sid, in db.execute("SELECT DISTINCT session_id FROM transcript_events"):
                    if sid not in existing:
                        yield "openclaw", db_path, sid
    for path in task.glob("profiles/*/sessions/session_*.json"):
        agent = path.parents[1].name
        if agent == "main" or agent.startswith("assistant"):
            yield "hermes", path, ""
    for path in task.glob("projects/*/*.jsonl"):
        if "evaluator" not in path.parent.name:
            yield "claude-code", path, ""
    # Pi 和 Codex 共用 sessions 目录，按首条事件区分，排除评审和子会话。
    for path in task.glob("sessions/**/*.jsonl"):
        if path.parent != task / "sessions" and not path.name.startswith("rollout-"):
            continue
        with path.open("rb") as stream:
            line = stream.readline()
        if not line.strip():
            continue
        head = json.loads(line)
        if not isinstance(head, dict) or head.get("type") not in {"session_meta", "session"}:
            continue
        meta = head.get("payload") or head
        if "evaluator" in (meta.get("cwd") or ""):
            continue
        if head.get("type") == "session_meta" and path.name.startswith("rollout-"):
            if not (isinstance(meta.get("source"), dict) and "subagent" in meta["source"]):
                yield "codex", path, ""
        elif head.get("type") == "session" and head.get("version") == 3 and path.parent == task / "sessions":
            yield "pi", path, head["id"]
    for root in (task / "sessions/main", task / "logs/dsh_harness/home/sessions/main"):
        for path in root.glob("**/session.jsonl*"):
            if path.name in {"session.jsonl", "session.jsonl.zstd"}:
                yield "dsh", path, ""
    # TaiChu 的证据目录可能重复保存原生账本，只在没有原始会话时回退到它。
    transcripts = list(task.glob(
        "agent_instances/sys_celia_main/session_workspaces/*/.taichu/session-transcripts/*.jsonl"))
    for path in transcripts or task.glob("evidence/main/native/taichu-session-ledger.jsonl"):
        yield "taichu", path, ""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--local", type=Path, nargs="+", required=True, help="本地任务或批次目录")
    parser.add_argument("-o", "--output", type=Path, required=True, help="独立输出目录")
    args = parser.parse_args()
    output = args.output.resolve()
    tasks = set()
    for root in args.local:
        root = root.resolve()
        if not root.is_dir() or output.is_relative_to(root):
            parser.error(f"输入须为已有目录，输出须在其外部：{root}")
        tasks.update([root] if any((root / d).is_dir() for d in (
            "logs", "profiles", "agents", "projects", "sessions", "agent_instances", "evidence"
        )) else root.glob("*/"))
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        parser.error("请指定新的或空的输出目录，以免混入旧记录")
    count, failed = export_roller(tasks, output)
    if not count:
        parser.error("找不到主会话，请检查是否已下载完整任务产物")
    if failed:
        raise SystemExit(1)


def export_roller(tasks, output: Path, *, flat: bool = False, harness: str | None = None) -> tuple[int, int]:
    """供下载 Worker 和离线命令共用，返回发现的会话数和失败数。"""
    if harness == "openclaw-tui":
        # TUI 与 OpenClaw 共用消息结构，存储差异由 _openclaw 处理。
        harness = "openclaw"
    paths = set()
    failed = 0
    for task in tasks:
        try:
            paths.update((task, *entry) for entry in _sessions(task) if harness is None or entry[0] == harness)
        except (OSError, ValueError, sqlite3.Error) as exc:
            failed += 1
            print(f"{task} 读取会话失败：{exc}", file=sys.stderr)
    if not paths:
        return 0, failed

    sfts = []
    written = 0
    for i, (task, kind, path, sid) in enumerate(sorted(paths)):
        try:
            with TemporaryDirectory(prefix="hive-roller-") as temp:
                actf, model, reason, trace = _convert(task, kind, path, sid, Path(temp))
                # 单会话直接展示在 roller/ 下，多会话按模型和会话分目录，避免同名覆盖。
                sample = output
                if not flat or len(paths) > 1:
                    name = f"{i:08d}_{safe_component(task.name)}__{safe_component(sid or path.stem)}"
                    sample = output / "samples" / safe_component(model) / name
                sample.mkdir(parents=True, exist_ok=True)
                if isinstance(trace, Path):
                    shutil.copyfile(trace, sample / "trace.jsonl")
                else:
                    write_jsonl(sample / "trace.jsonl", trace)
            if actf is None:
                raise ValueError(reason)
            steps = actf["steps"]
            if not steps and kind != "pi":
                raise ValueError("缺少有效的 Assistant 消息")
            atomic_write_json(sample / "trace_ACTF.json", actf)
            written += 1
            # 有效轨迹不一定适合训练。缺少上下文或最后一轮仍在等工具结果时保留 ACTF。
            if not reason:
                try:
                    sft = normalize_sft_record(actf_to_sft(actf))
                except ValueError as exc:
                    reason = str(exc)
            if not reason and (steps[-1]["assistant_content"].get("tool_calls") or
                               steps[-1]["metric"].get("stop_reason") in {"error", "aborted", "length", "max_tokens"}):
                reason = "会话未正常收尾"
            if reason:
                print(f"{path} 跳过 SFT：{reason}", file=sys.stderr)
            else:
                atomic_write_json(sample / "trace_SFT.json", sft)
                sfts.append(sample / "trace_SFT.json")
        except (ValueError, KeyError, TypeError, AttributeError, sqlite3.Error, zstandard.ZstdError) as exc:
            failed += 1
            print(f"{path} 转换失败：{exc}", file=sys.stderr)
    if output.is_dir() or not flat:
        # 逐个读取已通过校验的样本，避免批量导出时在内存中保留全部对话。
        write_jsonl(output / "sft.jsonl", (json.loads(p.read_bytes()) for p in sfts))
    print(f"会话 {len(paths)}，ACTF {written}，SFT {len(sfts)}，转换失败 {failed}")
    return len(paths), failed


if __name__ == "__main__":
    main()
