"""Hive 逐步拒采模板。按任务修改 check 和对应的判断函数。
与 AGENTS.md 一起放在 agents/ 下时，设置 REJECT_RULE_PATH=agents/reject_rule.py。
变量值是沙箱任务代码根目录下的相对文件路径，省略 OBS 桶名和批次前缀。
"""

import json


def check(request: dict, response: bytes) -> bool:
    """True 请求重采，False 放行。网关在没有剩余次数时仍会返回最后一轮。"""
    return any(repeated_suffix(text) for text, tools in candidates(request, response))


# 参数示例（虚构数据，省略可选字段）。request 是发给模型的请求体副本，不含 HTTP 头。
# response 是完整的 bytes。下面用 Anthropic Messages 演示非流式响应解码后的字典。
# request = {
#     "model": "demo-model", "stream": False, "max_tokens": 512,
#     "metadata": {"session_id": "sandbox-demo"},
#     "system": "按订单号查询物流。",
#     "messages": [{"role": "user", "content": "帮我查 ORD-102 的物流。"}],
#     "tools": [{"name": "lookup_order", "input_schema": {
#         "type": "object", "properties": {"order_id": {"type": "string"}},
#         "required": ["order_id"]}}],
# }
# response_dict = {
#     "id": "msg_demo", "type": "message", "role": "assistant", "model": "demo-model",
#     "content": [
#         {"type": "text", "text": "我来查询。"},
#         {"type": "tool_use", "id": "tool_demo", "name": "lookup_order",
#          "input": {"order_id": "ORD-102"}},
#     ],
#     "stop_reason": "tool_use", "usage": {"input_tokens": 82, "output_tokens": 24},
# }
# response = json.dumps(response_dict).encode("utf-8")
# 实际写规则时用 json.loads(response) 取回字典。messages 是历史，tools 是可用工具。
# 本轮调用在 content 中按 type == "tool_use" 找，不能假定工具块一定排在第二个。
#
# 流式响应包含多个 SSE 事件。下面只展示一个正文片段，不能对整段流调用 json.loads。
# stream_request = {**request, "stream": True}
# event = {"type": "content_block_delta", "index": 0,
#          "delta": {"type": "text_delta", "text": "我来查询。"}}
# stream_response = b"data: " + json.dumps(event).encode("utf-8") + b"\n\n"
# 按顺序遍历 events(stream_request, stream_response)，每项是一个事件字典。
#
# 其他协议的非流式请求与解码结果示例（同样用 json.dumps(...).encode() 构造响应字节）。
# chat_request = {"model": "demo-model", "stream": False, "messages": request["messages"]}
# chat_reply = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "已发货。"},
#                            "finish_reason": "stop"}],
#               "usage": {"prompt_tokens": 20, "completion_tokens": 4}}
# responses_request = {"model": "demo-model", "stream": False, "input": "查询 ORD-102"}
# responses_reply = {"output": [{"type": "message", "role": "assistant",
#                                "content": [{"type": "output_text", "text": "已发货。"}]}],
#                    "usage": {"input_tokens": 20, "output_tokens": 4}}


def get_current_message(request: dict) -> dict:
    """返回当前步骤的消息，保留工具结果。没有有效消息时返回空字典。"""
    messages = request.get("messages")
    if messages is None:
        messages = request.get("input")  # Responses 也允许直接传入字符串。
        if isinstance(messages, str):
            return {"role": "user", "content": messages}
    if not isinstance(messages, list):
        return {}

    # Claude Code 会自动调整系统提示词，可能在用户消息或工具结果后追加 system 消息。
    # 只跳过末尾的 system，遇到工具结果就停，避免误用上一轮用户指令。
    for message in reversed(messages):
        if not isinstance(message, dict):
            return {}
        if message.get("role") != "system":
            return message
    return {}


def get_current_user_text(request: dict) -> str:
    """只提取本步用户正文，供按指令或标记限定范围的规则使用。"""
    message = get_current_message(request)
    if message.get("role") != "user":
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    # Anthropic Messages 也用 user 角色传回工具结果，不能把它当成新指令。
    blocks = [block for block in content if isinstance(block, dict)]
    if any(block.get("type") == "tool_result" for block in blocks):
        return ""
    return "\n".join(block["text"] for block in blocks
                     if block.get("type") in ("text", "input_text") and isinstance(block.get("text"), str))


def repeated_suffix(text: str, times: int = 4, minimum: int = 6, maximum: int = 128) -> bool:
    """只检查末尾连续重复的字符段。保留正文内部的空白与标点。"""
    text = text.rstrip()
    limit = min(maximum, len(text) // times)
    return any(text.endswith(text[-size:] * times) for size in range(minimum, limit + 1))


def events(request: dict, response: bytes):
    """普通响应读取一次。SSE 按空行分隔事件，合并同一事件内的多行 data。"""
    raw = response.decode("utf-8", errors="replace")
    if request.get("stream"):
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
        payloads = ("\n".join(line[5:].removeprefix(" ") for line in block.split("\n")
                              if line.startswith("data:")) for block in raw.split("\n\n")[:-1])
    else:
        payloads = [raw]
    for payload in payloads:
        if not payload or payload.strip() == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def candidates(request: dict, response: bytes):
    """每个独立候选返回一组 (正文, 工具名列表)。不拼接历史、思考或工具参数。"""
    parts, tools = [], []
    choices = {}
    for event in events(request, response):
        kind = event.get("type")
        # Chat 的多个 choice 可能交错到达。工具名分片按工具索引拼接。
        for pos, choice in enumerate(event.get("choices") or []):
            chunks, names = choices.setdefault(choice.get("index", pos), ([], {}))
            msg = choice.get("delta") or choice.get("message") or {}
            content = msg.get("content")
            if isinstance(content, str):
                chunks.append(content)
            for i, call in enumerate(msg.get("tool_calls") or []):
                key = call.get("index", i)
                name = (call.get("function") or {}).get("name") or ""
                names[key] = names.get(key, "") + name

        # Anthropic Messages 的工具名在起始块，正文在 text_delta。
        if kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                parts.append(delta.get("text", ""))
        blocks = [event["content_block"]] if kind == "content_block_start" else event.get("content") or []
        for block in blocks:
            if block.get("type") == "text":
                parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                tools.append(block.get("name", ""))

        # Responses 完成事件包含完整快照，有快照时以它为准，避免再次拼入增量。
        if kind == "response.output_text.delta":
            parts.append(event.get("delta", ""))
        if kind == "response.output_item.added" and event["item"].get("type") == "function_call":
            tools.append(event["item"].get("name", ""))
        obj = event.get("response") if kind == "response.completed" else event
        if isinstance(obj, dict) and isinstance(obj.get("output"), list):
            parts, tools = [], []
            for item in obj["output"]:
                if item.get("type") == "function_call":
                    tools.append(item.get("name", ""))
                elif item.get("type") == "message":
                    parts.extend(b.get("text", "") for b in item.get("content") or []
                                 if b.get("type") == "output_text")

    if choices:
        for chunks, names in choices.values():
            yield "".join(chunks), list(names.values())
    elif parts or tools:
        yield "".join(parts), tools
