---
name: generate-reject-rule
description: 为 OpenClaw Hive 设计、编写、修改和离线验证逐步拒采脚本 reject_rule.py。当用户希望按质量标准、业务规则或实验目标，结合请求上下文、历史交互、工具结果和当前候选响应决定是否重采这一步时使用。可自定义放行条件或拒采条件，涵盖指令遵循、事实一致性、代码生成、工具使用和多轮 Agent 行为。支持 Messages、Chat Completions 和 Responses 的 JSON 与 SSE。
---

# 为模型的每一步制定采样策略

把用户的目标转化为一个可单独下发的 `reject_rule.py`。网关在把本步响应交给客户端之前调用 `check(request, response)`。脚本用请求中可见的上下文和本次完整响应做判断，返回 `True` 请求重采当前步骤，返回 `False` 放行。已执行的步骤不会因拒采而重跑。

只生成任务材料时使用 `generate-task`，只提交实例时使用 `submit-task`。用户同时要求配置拒采时，再将规则脚本纳入任务材料。

## 1. 把用户目标转成可验证的条件

先看用户要在哪一步得到什么结果。从任务说明、脱敏请求和响应、已有脚本中提取判据。用户可以直接给出理想结果，无需先提供失败案例。只有缺少的信息会改变判定结果且无法合理推断时才询问。

| 用户目标 | 可用依据 | 规则示例 |
| --- | --- | --- |
| 输出质量与指令遵循 | 用户指定的格式、长度、必填字段或重复阈值 | 交付步骤要求 JSON 含整数 `total`，中间工具步骤允许无正文 |
| 事实一致性 | 用户给出的完整清单、与调用 ID 对应的工具结果 | 订单查询返回未找到，候选却确认订单已发货 |
| 代码生成 | 指定语言、函数名、允许的依赖或代码结构 | 用 `ast.parse` 检查 Python 源码能否解析、是否定义了指定函数 |
| 工具使用与 Agent 行为 | 本轮实际工具名和参数、历史调用及执行结果 | 比对订单号，或在测试明确失败后识别“测试全部通过”的断言 |
| 多轮交互 | 同一任务内用户最近一次明确给出的值或更正 | 用户将数量从 2 改成 3，本步下单参数仍为 2 |
| 对照实验 | 请求中可区分的模型、任务标记和步骤 | 只对实验组模型在查询工具返回后的答复做校验 |

先判断本步是否适用，再选择规则方向。以下条件可以组合，示例不限制可编写的策略。

- **正向验收**　用户指定“满足什么条件才放行”时，在适用范围内将验收失败转成 `True`。例如交付代码必须包含 `solve` 函数，缺失就请求重采。
- **反向拒采**　用户指定“出现什么就重采”时，只有命中该条件才返回 `True`。例如正文末尾同一片段连续出现四遍。
- **组合条件**　明确哪些要求必须同时满足，哪些违规任一命中即可。例外只跳过对应检查。例如工具调用可跳过正文格式验收，工具参数仍需校验。

区分“缺少必填输出”和“缺少判断依据”。必填字段缺失可按约定重采。若工具历史被裁剪、清单不完整或无法识别当前阶段，默认跳过依赖该证据的检查，除非用户对缺失情况有明确约定。对“防幻觉”“提高质量”等目标，说明具体能验证什么、还缺什么证据。

## 2. 编写 `reject_rule.py`

从 [规则模板](assets/reject_rule.py) 生成任务的 `agents/reject_rule.py`，与 `AGENTS.md` 同级。模板的 `candidates()` 可提取流式和非流式响应的正文及工具名。检查工具参数、步骤顺序或业务字段时，按目标协议补充解析函数。

模板附带的末尾查重仅供演示。生成新脚本时用用户的条件替换它。下面以“实验组在直接交付源码时必须提供 `solve` 函数”为例，任务约定用户以 `[提交源码]` 开头，回复为无围栏的 Python 源码。

```python
import ast

def check(request: dict, response: bytes) -> bool:
    if request.get("model") != "demo-model" or not get_current_user_text(request).startswith("[提交源码]"):
        return False
    for text, tools in candidates(request, response):
        if tools:  # 允许先使用工具，只验收本步直接提交的源码
            continue
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return True
        if not any(isinstance(node, ast.FunctionDef) and node.name == "solve" for node in tree.body):
            return True
    return False
```

本例只验证语法树中存在顶层同步函数，无法证明实现正确。若用户要求验收工具写入的文件，应检查本轮写入参数或后续工具返回的文件内容，不能从一句“已完成”推断文件内容。

**重采次数由网关控制。** 默认最多重采 3 次。若 4 轮都命中，网关丢弃前 3 轮，交付第 4 轮，其中的工具仍可能执行。下一步重新计数。`REJECT_MAX_RESAMPLES` 可设为 0～19，含网络重试最多请求 20 次。需要强制禁止某项操作时，应由工具权限或执行器保障，拒采无法保证拦截。

修改已有脚本时保留无关规则和原有路径。用本地 Python 标准库实现同步函数，返回布尔值。规则抛异常或返回非布尔值会导致网关报错。不要调用模型、联网、执行候选代码或工具、写文件、打印请求和响应，也不要自行重试或用全局变量跨请求计数。

### 需要看原始字段时

`request` 是发给模型的请求体副本，不含 HTTP 头。`response` 是本轮完整响应的字节串。网关跳过健康探测、上游错误和未正常结束的流。一次 `check` 的返回值作用于整份响应。若响应含多个候选，先明确任一命中还是全部命中才重采。网关无法只替换其中一个候选。

下面用虚构的 Anthropic Messages 数据演示，可在模板目录单独运行。

```python
import json
from reject_rule import candidates

request = {
    "model": "demo-model", "stream": False,
    "messages": [{"role": "user", "content": "查询订单 ORD-102"}],
    "tools": [{"name": "lookup_order", "input_schema": {"type": "object"}}],
}
response_dict = {
    "role": "assistant",
    "content": [
        {"type": "text", "text": "我来查询。"},
        {"type": "tool_use", "name": "lookup_order", "input": {"order_id": "ORD-102"}},
    ],
    "stop_reason": "tool_use", "usage": {"input_tokens": 82, "output_tokens": 24},
}
response = json.dumps(response_dict).encode()
assert list(candidates(request, response)) == [("我来查询。", ["lookup_order"])]
```

**检查工具参数**　`request["tools"]` 只是可用工具。上例的实际订单号在响应的 `tool_use.input` 中。流式响应请用 `events(request, response)` 逐个读取事件，按调用 ID 或索引分别拼齐参数后再解析 JSON。判断工具是否成功时，在后续请求中查找对应的执行结果。当前候选里的调用尚未执行。

生成脚本时保留目标协议的参数示例注释。[模板](assets/reject_rule.py) 中还有 SSE、Chat Completions 和 Responses 示例。

### 区分当前指令、历史和工具结果

Claude Code 调整系统提示词时，可能在 `messages` 末尾追加 `system` 消息。用模板函数读取当前步骤，避免直接取 `messages[-1]`。

```python
def check(request: dict, response: bytes) -> bool:
    # 只在当前用户指令含 [查重] 时检查本轮输出。
    if "[查重]" not in get_current_user_text(request):
        return False
    return any(repeated_suffix(text) for text, tools in candidates(request, response))
```

- `get_current_message(request)` 跳过末尾的系统消息，保留工具结果。
- `get_current_user_text(request)` 只取本步用户正文。遇到工具结果返回空字符串，不回查历史指令。

两者都支持 `messages` 和 Responses 的 `input`。上例只在当前用户指令含标记时生效。若规则需延续到工具返回后，按任务边界查找最近的有效指令，并处理后续更正。不要搜索整个历史字符串来判断当前任务，也不要假设请求体包含 Hive 题号、Agent 身份或重采次数。

`not tools` 仅说明当前候选没有工具调用，中途追问也可能满足。仅校验最终交付时，结合任务标记、预期步骤或已返回的工具结果限定范围。模板可能不会为纯思考或空响应产生候选，要求这类响应重采时需显式检查原始字段。

## 3. 按目标组合规则

下列片段可分别替换模板中的 `check`。只组合用户要求的条件。对很长的回复限制搜索范围，避免无界回溯正则。

### A. 按输出特征拒采

```python
def check(request: dict, response: bytes) -> bool:
    # 仅去除末尾空白，保留段内空白、大小写和标点。
    return any(repeated_suffix(text, times=4, minimum=6, maximum=128)
               for text, tools in candidates(request, response))
```

`春风吹过山谷` 是 6 个字符。连续三遍放行，四遍命中，四遍后追加“结束”放行。默认仅检测末尾，`times` 至少为 2，片段长度用字符数计算。用户要求逐行检测时，按行比较相邻非空行并说明空行是否打断连续性。检查工具循环时只比较完整的工具名和规范化参数，不能仅凭工具名重复判定循环。

### B. 对照业务清单核验断言

```python
import re

# 清单仅演示用户已明确给出全部有效编号的情况。
VALID_IDS = {"ORD-101", "ORD-102"}

def check(request: dict, response: bytes) -> bool:
    for text, tools in candidates(request, response):
        # 本任务约定独占一行的“已确认订单”表示确认，仅检查无工具调用的候选。
        if tools:
            continue
        ids = re.findall(r"(?m)^已确认订单[：:] *(ORD-[0-9]+) *$", text)
        if any(code not in VALID_IDS for code in ids):
            return True
    return False
```

“已确认订单：ORD-102”放行，“已确认订单：ORD-999”命中，“未找到 ORD-999”放行。不同题目清单不同时按显式任务标识选择对应数据。缺少完整清单时不能据此断言编号不存在。

### C. 用工具结果验收下一步答复

下面的 Chat Completions 任务约定，`lookup_total` 成功时返回 `{"total": 222}`，失败时填写 `error`。查询成功后，下一步直接答复时必须返回 JSON，且 `total` 为与工具结果一致的非负整数。允许继续调用工具。示例只处理紧邻的一次调用和结果。

```python
def read_total(text):
    if not isinstance(text, str):
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, dict) or obj.get("error"):
        return None
    total = obj.get("total")
    return total if type(total) is int and total >= 0 else None

def check(request: dict, response: bytes) -> bool:
    messages = request.get("messages") or []
    if len(messages) < 2 or messages[-1].get("role") != "tool":
        return False
    previous, result = messages[-2:]
    calls = previous.get("tool_calls") or []
    if previous.get("role") != "assistant" or len(calls) != 1:
        return False
    call = calls[0]
    if not call.get("id") or call["id"] != result.get("tool_call_id"):
        return False
    if (call.get("function") or {}).get("name") != "lookup_total":
        return False
    expected = read_total(result.get("content"))
    if expected is None:  # 没有可信的金额，跳过一致性判断
        return False
    return any(not tools and read_total(text) != expected
               for text, tools in candidates(request, response))
```

工具返回 `{"total": 0}` 时，答复 `{"total": 0}` 放行，`{"total": 1}`、布尔值、缺少字段或带 Markdown 围栏的答复重采。调用 ID 对不上时跳过。并行调用需按 ID 关联各自的结果。适配 Messages 时关联 `tool_use.id` 和 `tool_result.tool_use_id`，适配 Responses 时关联 `function_call` 与 `function_call_output` 的 `call_id`。

### D. 组合工具约束和正文要求

```python
def check(request: dict, response: bytes) -> bool:
    for text, tools in candidates(request, response):
        if any(name.casefold() in {"write", "edit"} for name in tools):
            return True
        if not tools and "{{待填写}}" in text:
            return True
    return False
```

工具名称完整匹配且忽略大小写。调用 `Write` 命中，调用 `Read` 或正文提到“Write”放行。仅在无工具调用的正文中检查占位符。

## 4. 离线验证与交付

为每条规则准备最接近判定边界的放行与重采样本。依赖上下文时，保持候选不变，只改变模型、用户更正、工具返回值或调用 ID，验证规则仅在目标范围内生效。下面的自测适用于示例 A，在生成文件所在目录运行。更换规则时同步更换输入与断言。

```python
import json
from reject_rule import check

unit = "春风吹过山谷"
for n, expected in [(3, False), (4, True)]:
    plain = {"content": [{"type": "text", "text": unit * n}]}
    assert check({"stream": False}, json.dumps(plain).encode()) is expected

    # 刻意把重复单元拆开，验证跨事件拼接。
    parts = [unit[:2], unit[2:]] * n
    events = [{"type": "content_block_delta",
               "delta": {"type": "text_delta", "text": part}} for part in parts]
    raw = b"".join(b"data: " + json.dumps(e).encode() + b"\r\n\r\n" for e in events)
    assert check({"stream": True}, raw) is expected
```

- 覆盖每个目标协议的 JSON 和 SSE、命中与放行、阈值前后、纯工具或纯思考、历史中有相同文本、拆分事件和结束标记。对多条规则分别触发，另测例外是否只影响指定条件。
- 交付时列出脚本路径、适用步骤、判定依据、证据缺失时的处理、放行与重采示例、已验证范围和可能误判的情况。说明网关负责重采和记账，额度耗尽时会放行最后一轮。
- 仅生成脚本时，给出下节对应的 OBS 目标和环境变量即可。用户要求提交任务时再衔接 `submit-task`。

## 5. Hive 下发与验收

先核实所选任务代码的 `llm_proxy_lite/app.py` 支持 `REJECT_RULE_PATH`。只下发可信脚本。Hive 在网关启动前把整个 Agent 目录下载到沙箱任务代码根目录。行为约束由执行器按 `agents[].config` 读取，规则由网关按环境变量读取。

```text
demo/v1/                         # OBS 桶内示例
├── agents/
│   ├── AGENTS.md                # 已有行为约束，按需保留
│   └── reject_rule.py           # 新增规则
└── task_configs/
    └── task_01.json
```

| 配置位置 | 填写内容 |
| --- | --- |
| OBS配置 → Agent 目录 | `demo/v1/agents`，沿用原目录 |
| OBS配置 → 用户Config目录 | `demo/v1/task_configs`，只放题目配置 |
| 环境变量配置 → 自定义环境变量 | 名称 `REJECT_RULE_PATH`，值 `agents/reject_rule.py` |
| 高级配置 → 启动本地代理 | 开启 |

通过 API 提交时合入以下实例参数。保留其他 `extra_envs`，同名项只设置一次。

```json
{
  "proxy_enable": true,
  "agent_dir": "demo/v1/agents",
  "extra_envs": [
    {"name": "REJECT_RULE_PATH", "value": "agents/reject_rule.py"}
  ]
}
```

- **路径换算**　取 OBS Agent 目录的末级目录名，再拼上脚本在该目录内的相对路径。例如文件为 `demo/v1/prompts/rules/reject_rule.py`，Agent 目录填 `demo/v1/prompts`，环境变量填 `prompts/rules/reject_rule.py`，不带桶名或批次前缀。
- **上传清单**　把规则脚本单独加入材料上传清单。即使没有行为约束 MD，也要上传脚本并传入实例的 `agent_dir`。保留原有 MD 和题目 `input_dir.agent_dir`、`agents[].config`，不要把脚本加入题目技能或行为约束列表。
- **加载顺序**　显式路径只允许任务代码目录内的 `.py` 文件。文件缺失或缺少 `check` 函数时网关启动报错。变量未设置或为空时仅检查 `llm_proxy_lite/reject_rule.py`，没有该文件就关闭拒采。
- **验收**　检查 `logs_proxy/traj/index.jsonl` 的 `reject_count`（实际丢弃次数）、`reject_fallback`（耗尽放行）及 `logs_proxy/proxy_summary.txt`。默认四轮都命中时应丢弃三轮，交付第四轮，Token 计四轮。
