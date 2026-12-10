---
title: 平台任务生成skill
category: 平台使用
tags:
- 新手
- 入门
- 批跑
summary: 可以输入给agent，让agent把已有资料整理成hive平台可正确识别的任务定义
is_pinned: true
sort_order: 100
author: zengxiang
created_at: '2026-12-10T17:40:52.570826'
updated_at: '2026-12-10T17:40:52.570826'
---

````skill
---
name: generate-task
description: 按四步流程生成 Hive 批跑材料包——query 是唯一核心必填输入（一条 query 生成一份 task.json + 环境包：虚拟画像 / MAP / 数据盘），来源形态不限：清单文件、对话直接给定等均可，只要求明确指认 query 的 text 内容；数据盘、技能库、行为约束 md、自定义画像均为可选附属，按需提供、缺失自动降级。当用户要求「生成 task.json / 构造材料包 / 生成 rubrics / 匹配任务技能」时使用。
---

# 生成 Hive 平台的 task（材料包）

> 平台：`http://115.120.48.151:8087/`；
> 配套文件：`task_template.jsonc`（task.json 目标形态模板）。
> 数据根为本 skill 目录的**上级目录**（用例目录，典型含 query 来源文件、可选附属输入、`skills_library/`、`task_configs/`、`test_profiles/`）。
> `skills_library/` 是技能库：生成阶段只把**被引用的技能名装配进 task.json**，不拷贝、不生成任何暂存目录；技能文件由提交流程按引用直接从技能库上传。

## 0. 总流程

```text
① 确定 query 来源（唯一必填）
② 准备可选附属（数据盘 / 技能 / 行为约束 / 画像）
③ 逐条 query 决策（场景匹配 / 路径改写 / 多轮 / evaluator / 超时）
④ 生成 task.json + 环境包（按 task_template.jsonc）
```

一条 query = 一条任务提示词原文，**一条 query = 一份 task.json + 一个环境包**。

## 1. 步骤①：确定 query 来源（唯一必填）

**输入形态不限**：query 可以来自任务清单文件（xlsx / csv / txt / JSON…）、对话中直接给出、或任何其他载体。唯一的硬性要求是——**用户必须明确指认哪部分内容是 query 的 `text`**（即写进 `queries[].text` 的任务提示词原文）；指认不清时先向用户确认，不要自行揣测。

示例一：**任务清单 xlsx**——「任务提示词」列为 query 的 `text`；「备注 / 任务简述」列可作为 `ref`（场景匹配与路径改写的依据）。

示例二：**直接给定**——query 字符串列表，或 `{"text":..., "ref":..., "seq":...}` 对象列表。

## 2. 步骤②：准备可选附属输入

**附属输入同样不拘形态**：用户给什么形态就用什么形态（目录、压缩包、清单文件、对话描述均可），生成侧的职责是把它们**落成环境包文件并在 task.json 中正确引用**。query 无该类依赖时整个环节跳过（自动降级）。

### 2.1 数据盘

query 依赖数据文件（表格、文档、图片等）时，须提供**源文件集**：每个顶层场景目录 = 一个数据盘的源文件集合。无数据依赖的任务不提供，`map_file` 置 `null`。

约定：

1. **数据落位**：源文件集复制到环境包内 `user_dir.path` 同名子目录下；`input_dir.map_file` 声明「源相对路径 → 沙箱目标路径」的映射。
2. **MAP 目标路径**：`map_file` 中 value 以 `~` 开头时运行时解析为执行 agent 的 workspace 根目录，已含 workspace 层级，无需再写 `workspace/` 一级。合规形态：`{"场景目录": "~/场景目录"}`。
3. **无数据盘任务**：`map_file` 置 `null`，且 `user_dir.path` 下**不创建**与 path 同名的源文档子目录。原因：运行时按「`user_dir.path` 下与 path 末段同名的子目录」装配数据盘——声明了 `map_file` 而没有该子目录属于「数据盘缺失但映射非空」的错误形态。

### 2.2 技能库

用户需要为任务装配技能时，请其提供**技能库目录**（每个子文件夹 = 一个技能，含 `SKILL.md`）。按任务的**输入文件形态 + 交付物要求**挑选适配技能，形成「任务序号 → 技能名列表」的映射（如 `{"1": ["xlsx", "pdf"]}`）。约定：

1. **默认技能**：`serper` 为平台默认技能，所有 agent 默认可用，**不要**在 `agents[].skills` 中显式指定；`skills` 只列举默认技能之外的任务专属技能。
2. 装配只写 task.json，不拷贝文件：技能名写入 `agents[0].skills`，同时置 `input_dir.skill_dir` 为技能目录名（默认 `skills`，即提交时 OBS 技能目录末段），两者必须一致。
3. 引用的每个技能名必须真实存在于技能库（提交上传后即存在于 OBS 技能目录），缺失即拦。

### 2.3 行为约束 md

如需约束 agent 行为——例如**优先调用 serper 工具**、固定回答口径、限制工具顺序——把行为约束写成 md 文件，置于数据根 `agents/` 目录（约定名如 `Agents.md`），批级生效（所有任务的 main agent 均注入）：

```markdown
# 行为约束
- 回答任何事实性问题前，优先调用 serper 工具检索求证，再给结论。
- 检索无结果时明确说明，不编造来源。
```

约定：文件名列表写入 `agents[0].config`，同时置 `input_dir.agent_dir` 为 agent 目录名（默认 `agents`，即提交时 OBS agent 目录末段）；`config` 列举的每个 md 文件必须真实存在于数据根 `agents/`。运行时由平台下载注入对应 agent 上下文。

### 2.4 自定义画像

如需定制模拟用户人设，提供用户画像 JSON 即可（结构化人设，按主题分块：基本信息 / 生活与工作喜好 / 常用工具网站 / 业务领域块等）；缺省用内置虚拟人设（合成虚构，与真实个人无关）。画像文件落位于 `user_dir.path` 下，须为合法 JSON。

## 3. 步骤③：逐条 query 的生成决策

### 3.1 场景匹配

有数据盘时，按 query 的 `ref`（或清单「备注」类文本）中出现的场景目录名，把该 query 挂到对应数据盘；匹配不到则该任务无数据盘。

### 3.2 提示词路径改写

提示词 / 备注里的**本地路径**（如 `D:\...`）在沙箱内不存在，生成时必须改写——占位符（如「表格的路径在XXX」）替换为「工作区『{场景目录}』文件夹」；有数据盘而提示词未提位置时，追加一句输入文件的工作区位置说明。

### 3.3 多轮交互

`queries[].use_simulator` 缺省 `false`；需要模拟用户多轮追问时置 `true`，同时必须满足两个顶层配置，缺一则多轮模式不生效：

- `user_max_turn > 1`：模拟用户的最大追问次数，同时约束多轮交互的执行轮次，避免死循环；
- `simulator_config == "configs/user_proxy_model.json"`：平台固定路径，运行时从这里加载 `user_simulator`（用户模拟模型）配置，该路径不可改。

### 3.4 evaluator 评分

启用 evaluator 后，每个任务生成独立评估配置：`agents` 追加 `{"name": "evaluator", "config": [], "skills": [], "system_prompt": null}`，query 挂 `evaluate` 块。evaluator 在任务执行中按评分项打分、可把结论回灌给用户模拟器引导追问，不参与任务终止判定。

1. **evaluate 块字段**：
   - `agent_name`：评估 agent 名，必须在 `agents[].name` 中声明且非空；
   - `session_name`：评估会话标识（区分评估轨迹与执行轨迹），非空；生成约定 `{task}-eval`；
   - `eval_step`：评估频率，每 N 轮对话触发一次、只投喂最近 N 轮窗口；生成固定 `1`；
   - `to_simulator`：评估结论是否回灌 `user_simulator`；生成固定 `true`。
2. **评分材料单文件约定**：全部评分材料写入**一个文件** `simple_eval_rubrics.json`（随环境包生成于 `user_dir.path` 下），内含两个顶层键：
   - **`rubrics`**：评分项数组，每条——`id`（唯一标识，如 `G1`/`C1`，供 bucket_map 引用）；`when`（`gate` / `per_turn` / `final`，**仅 gate 参与一票否决**）；`evaluator`（`llm_judge` / `oracle_cmp` / `program`）；`text`（判定内容描述）；`formula`（可选，半形式化判据）；`gt_ref`（可选，ground-truth 引用路径，仅 `oracle_cmp` 需要）；
   - **`scoring`**：`gate_zero`（gate 失败总分归零，生成固定 `true`）；`weights`（维度权重映射，如 `{"correctness": 0.6, "process": 0.2, "provenance": 0.2}`）；`bucket_map`（**评分维度 → rubric id 列表**，如 `{"correctness": ["C1", "C2"]}`）。方向只有这一种：键是维度名、值是 rubric id 数组
3. **引用与解引用**：`rubrics_ref="simple_eval_rubrics.json#/rubrics"`、`scoring_ref="simple_eval_rubrics.json#/scoring"` 同时指向该文件，`#` 后为 JSON-Pointer。合规形态：引用形如 `<文件名>#/<指针>`；引用文件必须存在于 `user_dir.path` 下、可解析为合法 JSON、含指针首段指定的顶层键。
4. **rubrics 定制**：可按任务序号提供自定义 rubric 数组；缺省用通用模板——1 条 `gate`（核心交付物已产出，一票否决）+ `correctness` / `process` 加权评分项，按 id 首字母分桶（`G`=gate、`C`=correctness、`P`=process、`V`=provenance），空桶自动剔除。

### 3.5 超时口径

`queries[].timeout` 与顶层 `gateway_timeout` 均为单任务最长执行时长（秒），**必须 ≥ 1800**。

## 4. 步骤④：生成产物

### 4.1 目录布局

```text
<数据根>/
├── skills_library/                       ← 技能库（只作引用来源，不拷贝暂存）
├── agents/                               ← 行为约束 md（写入 agents[].config 引用）
├── task_configs/                         ← 用户Config目录（每条 query 一份，平铺）
│   └── {batch}-t{NN}.json
└── test_profiles/                        ← 用户Profile目录
    └── {batch}-t{NN}/                    ← task.json 的 input_dir.user_dir.path = 目录名
        ├── user_profile.json             ← 虚拟用户画像
        ├── simple_eval_rubrics.json      ← 启用 evaluator 时：评分材料单文件
        │                                   （rubrics_ref→#/rubrics、scoring_ref→#/scoring）
        ├── MAP_Linux.json                ← 仅数据盘任务
        └── {batch}-t{NN}/{场景目录}/     ← 数据盘（与 user_dir.path 同名子目录）
```

`task_configs/` 内只放 `task-*.json`，不混入其他文件或文件夹；环境包目录名与 `input_dir.user_dir.path` 取值一致。

### 4.2 task.json 模板与字段约定

完整模板见本目录 **`task_template.jsonc`**（jsonc 带注释；生成时替换注释标注的字段）。字段约定：

| 字段 | 约定 |
|---|---|
| `system` | 对象，含 `platform` |
| `harness_type` / `gateway_ws_url` / `gateway_timeout` | 顶层必填；`gateway_timeout` ≥ 1800 |
| `input_dir` / `agents` / `queries` | 对象 / 数组 / 数组 |
| `input_dir.skill_dir` | `agents[].skills` 非空时填技能目录名（默认 `skills`） |
| `input_dir.agent_dir` | `agents[].config` 非空时填 agent 目录名（默认 `agents`） |
| `user_dir.path` | 环境包目录名，与 `test_profiles/` 下目录一致 |
| `user_dir.profile_file` | 存在于 path 下且为合法 JSON |
| `user_dir.map_file` | 有数据盘填 MAP 文件名（合法 JSON）；无数据盘置 `null` |
| `agents[].name` | 非空且全局唯一 |
| `agents[].model` | 必须缺失或为空（模型由平台统一注入） |
| `agents[].skills` | 只列任务专属技能（serper 不写），且真实存在于技能库 |
| `agents[].config` | 行为约束 md 文件名，真实存在于数据根 `agents/` |
| `queries[].agent_name` | 须在 `agents[].name` 中声明 |
| `queries[].agent_name` / `session_name` / `text` | 三要素非空 |
| `queries[].use_simulator` 及顶层 `user_max_turn` / `simulator_config` | 多轮三件套：任一 query 开启时 `user_max_turn > 1` 且为平台固定路径 |
| `queries[].evaluate` | 启用 evaluator 时四字段非空 + rubrics(_ref) 存在，引用可解引用 |
| `queries[].timeout` | ≥ 1800 |

### 4.3 task_template.jsonc内容
```jsonc
{
  // task.json 模板 —— generate-task 生成产物的目标形态（jsonc，生成时去掉注释并替换标注字段）。
  // 字段约定见 SKILL.md 第 4.2 节。
  "system": {
    "platform": ["linux"],
    "python": "3.12",
    "tools": []
  },
  "harness_type": "openclaw",
  "gateway_ws_url": "ws://127.0.0.1:18789/gateway",
  "gateway_timeout": 7200,
  "workspace_base": "/home/ma-user/.openclaw",
  "input_dir": {
    "skill_dir": null,                     // 有任务专属技能时填技能目录名（默认 skills）
    "agent_dir": null,                     // 启用行为约束时填 agent 目录名（默认 agents）
    "user_dir": {
      "path": "task-00000",                // 替换：test_profiles/ 下的环境包目录名
      "profile_file": "user_profile.json",
      "map_file": "MAP_Linux.json"         // 无数据盘任务置 null
    }
  },
  "agents": [                              // 启用 evaluator 时追加 evaluator 条目（见 3.4）
    {
      "name": "main",
      "config": [],                        // 行为约束 md 文件名（见 2.3），无则留空
      "skills": []                         // 只列任务专属技能；serper 为默认技能不写
    }
  ],
  "queries": [                              // 【核心】query 列表，一条 query 一条
    {
      "agent_name": "main",
      "session_name": "task-00000",        // 替换：与 user_dir.path 一致
      "text": "……",                        // 替换：任务提示词原文（本地路径已按 3.2 改写）
      "use_simulator": true,                // 多轮交互（三件套见 3.3），可置为false则进行单轮交互
      "timeout": 1800,                     // >= 1800
      "evaluate": {                         // 可选 evaluator（启用 evaluator 时生成，见 3.4）
        "agent_name": "evaluator",
        "session_name": "task-00000-eval",
        "eval_step": 1,
        "to_simulator": true,
        "rubrics_ref": "simple_eval_rubrics.json#/rubrics",
        "scoring_ref": "simple_eval_rubrics.json#/scoring",
        "oracle_ref": null                  // Ground Truth 相对路径，无 oracle_cmp rubric 则为 null
      }
    }
  ],
  "user_max_turn": 20,
  "simulator_config": "configs/user_proxy_model.json"
}

```

````
