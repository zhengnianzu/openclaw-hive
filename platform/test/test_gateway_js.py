"""本地网关查看器纯函数（frontend/src/utils/gateway.js）的对账测试。

与 test_trajectory_js.py 同一套做法：本仓前端没有测试设施，gateway.js 是纯 ESM、
不 import Vue，node 直接能跑，于是挂在现有 unittest 入口下。

覆盖：
  - 分组判定（logs_proxy / workdir/proxy.log 归「本地网关」，普通 .log 不误伤）
  - index.jsonl 与 data/*.jsonl 按 id 合并、排序、间隔、缺正文的降级
  - messages 的四种形态（字符串 / blocks / tool_calls / tool 角色）
  - 流式 SSE 拼接、usage、error_body 提取
  - 鉴权字段脱敏
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

PLATFORM_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATEWAY_JS = os.path.join(PLATFORM_DIR, "frontend", "src", "utils", "gateway.js")
ARTIFACTS_JS = os.path.join(PLATFORM_DIR, "frontend", "src", "utils", "artifacts.js")
HAVE_NODE = shutil.which("node") is not None and os.path.isfile(GATEWAY_JS)
SKIP_REASON = "需要 node 与 frontend/src/utils/gateway.js"


def run_node(script, files):
    """在 node 里执行脚本；files 是 {argv[2]..: 内容}，按顺序写入临时目录。"""
    with tempfile.TemporaryDirectory() as d:
        mjs = os.path.join(d, "run.mjs")
        with open(mjs, "w", encoding="utf-8") as f:
            f.write(script)
        args = []
        for i, content in enumerate(files):
            path = os.path.join(d, "in%d.txt" % i)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            args.append(path)
        out = subprocess.run([shutil.which("node"), mjs, *args],
                             capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise AssertionError("node failed: %s" % out.stderr[:2000])
    return json.loads(out.stdout)


SCRIPT = """
import { readFileSync } from 'fs'
import {
  buildGatewayModel, normalizeMessages, extractResponse, maskSecrets,
  fileLabelOf, isGatewayEntry, fmtGap,
} from %s
import { groupOfEntry, previewKindOfEntry } from %s

const indexText = readFileSync(process.argv[2], 'utf8')
const dataText = readFileSync(process.argv[3], 'utf8')
const model = buildGatewayModel([
  { rel: 'logs_proxy/traj/index.jsonl', text: indexText },
  { rel: 'logs_proxy/traj/data/2026120320.jsonl', text: dataText },
])

const byId = Object.fromEntries(model.requests.map(r => [r.id, r]))
const rich = model.requests.find(r => r.id === 'a3')
const err = model.requests.find(r => r.id === 'a1')
const idxOnly = model.requests.find(r => r.id === 'a4')

process.stdout.write(JSON.stringify({
  stats: model.stats,
  order: model.requests.map(r => r.id),
  gaps: model.requests.map(r => r.gapMs),
  a3: { status: rich.status, success: rich.success, tokIn: rich.tokIn,
        tokOut: rich.tokOut, cacheHit: rich.cacheHit, attempts: rich.attempts,
        model: rich.model, stream: rich.stream, file: rich.file },
  idxOnly: { hasData: !!idxOnly.data, tokIn: idxOnly.tokIn, status: idxOnly.status },
  messages: normalizeMessages(rich.data.req),
  response: extractResponse(rich.data),
  errResponse: extractResponse(err.data),
  masked: maskSecrets(err.data),
  labels: [
    fileLabelOf('logs_proxy/traj/index.jsonl'),
    fileLabelOf('logs_proxy/traj/data/2026120320.jsonl'),
    fileLabelOf('workdir/proxy.log'),
  ],
  entries: [
    isGatewayEntry('logs_proxy/traj/index.jsonl'),
    isGatewayEntry('workdir/proxy.log'),
    isGatewayEntry('logs/run.log'),
    isGatewayEntry('workspace/a.jsonl'),
  ],
  groups: {
    data: groupOfEntry('logs_proxy/traj/data/2026120320.jsonl', '2026120320.jsonl'),
    log: groupOfEntry('workdir/proxy.log', 'proxy.log'),
    normalLog: groupOfEntry('logs/run.log', 'run.log'),
  },
  kinds: [
    previewKindOfEntry('logs_proxy/traj/index.jsonl', 'index.jsonl'),
    previewKindOfEntry('workdir/proxy.log', 'proxy.log'),
    previewKindOfEntry('workspace/a.json', 'a.json'),
  ],
  gapFmt: fmtGap(60828),
}))
""" % (json.dumps(GATEWAY_JS), json.dumps(ARTIFACTS_JS))


def index_row(rid, ts, status, tok_in=0, tok_out=0, success=None, **extra):
    row = {
        "ts": ts, "id": rid, "sandbox_id": "sb1", "provider": "ip_map1",
        "model": "glm-5.3", "tok_in": tok_in, "tok_out": tok_out,
        "status_code": status, "success": status < 400 if success is None else success,
        "file": "data/2026120320.jsonl", "total_attempts": 1,
        "stream_status": "SUCCESS" if status == 200 else "ERROR",
        "offset": 0, "length": 100,
    }
    row.update(extra)
    return row


def data_row(rid, ts, status, req, chunks=None, json_body=None):
    res = {"status_code": status, "headers": {"content-type": "application/json"}}
    if chunks is not None:
        res["type"] = "openai_passthrough_sse_capture"
        res["chunks"] = chunks
    if json_body is not None:
        res["json"] = json_body
    return {
        "ts": ts, "id": rid, "sandbox_id": "sb1", "provider": "ip_map1",
        "protocol": "openai", "method": "POST", "path": "/v1/chat/completions",
        "headers": {"authorization": "Bearer sk-secret-token-1234567890",
                    "session-id": "sess-1"},
        "req": req, "res": res,
    }


def build_fixtures():
    idx = [
        index_row("a1", "20261203201753755", 401),
        index_row("a2", "20261203201853755", 401),
        index_row("a3", "20261203201914583", 200, tok_in=13331, tok_out=10),
        index_row("a4", "20261203202000000", 200, tok_in=10, tok_out=10),
    ]
    base_req = {
        "model": "glm-5.3", "stream": True, "max_tokens": 131072,
        "reasoning_effort": "max", "tool_choice": "auto",
        "messages": [
            {"role": "system", "content": "You are a helper."},
            {"role": "user", "content": [
                {"type": "text", "text": "hello block"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            ]},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "read",
                              "arguments": json.dumps({"path": "a.txt"})}},
            ]},
            {"role": "tool", "tool_call_id": "call_1", "name": "read",
             "content": "file body"},
        ],
        "tools": [{"type": "function", "function": {
            "name": "read", "description": "Read a file\nmore",
            "parameters": {"type": "object"}}}],
    }
    ok_chunks = [
        {"type": "openai_passthrough_sse_meta", "status_code": 200,
         "headers": {"content-type": "text/event-stream"}},
        {"choices": [{"delta": {"content": "hello ", "role": "assistant"}, "index": 0}]},
        {"choices": [{"delta": {"content": "world"}, "index": 0}]},
        {"choices": [{"delta": {}, "finish_reason": "stop", "index": 0}]},
        {"choices": [], "usage": {"prompt_tokens": 13331, "completion_tokens": 10,
                                  "prompt_tokens_details": {"cached_tokens": 10624}}},
    ]
    err_chunks = [
        {"type": "openai_passthrough_sse_meta", "status_code": 401,
         "headers": {"content-type": "application/json"}},
        {"type": "error_body",
         "body": json.dumps({"error": {"message": "Invalid token",
                                       "type": "new_api_error"}})},
    ]
    data = [
        data_row("a1", "20261203201753755", 401, base_req, chunks=err_chunks),
        data_row("a2", "20261203201853755", 401, base_req, chunks=err_chunks),
        data_row("a3", "20261203201914583", 200, base_req, chunks=ok_chunks),
        # a4 故意只有索引行：验证「正文未上传」的降级
    ]
    dump = lambda rows: "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    return dump(idx), dump(data)


class GatewayJsTest(unittest.TestCase):
    @unittest.skipUnless(HAVE_NODE, SKIP_REASON)
    def test_gateway_model(self):
        index_text, data_text = build_fixtures()
        out = run_node(SCRIPT, [index_text, data_text])

        # 合并与统计
        self.assertEqual(out["stats"]["total"], 4)
        self.assertEqual(out["stats"]["failed"], 2)
        self.assertEqual(out["stats"]["success"], 2)
        self.assertEqual(out["stats"]["tokIn"], 13341)
        self.assertEqual(out["stats"]["tokOut"], 20)
        self.assertEqual(out["stats"]["cached"], 10624)
        self.assertAlmostEqual(out["stats"]["cacheHit"], 10624 / 13341, places=6)
        self.assertEqual(out["order"], ["a1", "a2", "a3", "a4"])

        # 时间间隔：a1→a2 60s，a2→a3 20.828s
        self.assertEqual(out["gaps"][0], None)
        self.assertEqual(out["gaps"][1], 60000)
        self.assertEqual(out["gaps"][2], 20828)

        # 成功请求
        a3 = out["a3"]
        self.assertEqual(a3["status"], 200)
        self.assertTrue(a3["success"])
        self.assertEqual((a3["tokIn"], a3["tokOut"]), (13331, 10))
        self.assertAlmostEqual(a3["cacheHit"], 10624 / 13331, places=6)
        self.assertEqual(a3["model"], "glm-5.3")
        self.assertTrue(a3["stream"])
        self.assertEqual(a3["file"], "logs_proxy/traj/data/2026120320.jsonl")

        # 只有索引、没有正文：仍出现，data 为空
        self.assertFalse(out["idxOnly"]["hasData"])
        self.assertEqual(out["idxOnly"]["tokIn"], 10)
        self.assertEqual(out["idxOnly"]["status"], 200)

        # messages 的四种形态
        msgs = out["messages"]
        self.assertEqual([m["role"] for m in msgs],
                         ["system", "user", "assistant", "tool"])
        self.assertEqual(msgs[0]["blocks"][0]["text"], "You are a helper.")
        self.assertFalse(msgs[0]["hasBlocks"])
        self.assertTrue(msgs[1]["hasBlocks"])
        self.assertEqual(len(msgs[1]["blocks"]), 2)
        self.assertEqual(msgs[1]["blocks"][1]["type"], "image_url")
        self.assertEqual(msgs[1]["blocks"][1]["text"], "[image data]")
        self.assertEqual(msgs[2]["toolCalls"][0]["name"], "read")
        self.assertIn('"path"', msgs[2]["toolCalls"][0]["args"])
        self.assertEqual(msgs[3]["toolCallId"], "call_1")

        # 响应：SSE 拼接 / usage / finish_reason
        resp = out["response"]
        self.assertEqual(resp["text"], "hello world")
        self.assertEqual(resp["finishReason"], "stop")
        self.assertEqual(resp["usage"]["prompt_tokens"], 13331)
        self.assertEqual(resp["upstreamStatus"], 200)

        # 错误：上游状态与 error body
        err = out["errResponse"]
        self.assertEqual(err["upstreamStatus"], 401)
        self.assertIn("Invalid token", err["errorBody"])

        # 脱敏：完整 key 不得出现在任何输出里
        dumped = json.dumps(out["masked"], ensure_ascii=False)
        self.assertNotIn("sk-secret-token-1234567890", dumped)
        self.assertIn("Bearer sk-sec", dumped)
        self.assertEqual(out["masked"]["headers"]["authorization"].count("…"), 1)

        # 分组与业务名
        self.assertEqual(out["labels"], ["请求总览", "2026-12-03 20:00 时段请求", "网关运行日志"])
        self.assertEqual(out["entries"], [True, True, False, False])
        self.assertEqual(out["groups"],
                         {"data": "gateway", "log": "gateway", "normalLog": "text"})
        self.assertEqual(out["kinds"], ["gateway", "text", "json"])
        self.assertEqual(out["gapFmt"], "1m 01s")


if __name__ == "__main__":
    unittest.main()
