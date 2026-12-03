---
name: task-generation
description: 从任务清单（xlsx）与依赖数据（rar）生成 Hive 批跑材料包：一行任务生成一份 task.json + 环境包（虚拟画像 / MAP / 数据盘），可启用 evaluator 评分（单文件 simple_eval_rubrics.json）与任务专属技能装配。当用户要求「生成 task.json / 构造材料包 / 生成 rubrics / 匹配任务技能」时使用。
---

# Hive 批跑 · 一 task 生成

> 平台：`http://115.120.48.151:8087/`；OBS 桶：`obs://s3-asset-b-hd-cce-aifm-nlp-exp/`。
> 数据根为本 skill 目录的**上级目录**（用例目录，含 `待处理任务.xlsx`、`测试数据.rar`、`skills_library/`、`task_configs/`、`test_profiles/`）；脚本自动定位数据根，可在任意目录执行。
> `skills_library/` 是技能库：生成阶段只把**被引用的技能名装配进 task.json**，不拷贝、不生成任何暂存目录；技能文件由提交流程按引用直接从技能库上传。

## 1. 输入

| 输入 | 说明 |
|---|---|
| 任务清单 xlsx | 列含「任务序号 / 任务场景 / 任务简述 / **任务提示词** / 备注」；**任务提示词列**为 query 原文，**一行任务 = 一份 task.json** |
| 依赖数据 rar | 解包后每个顶层场景目录 = 一个数据盘的源文件集；**行 → 场景目录**的匹配以「备注 / 任务简述」列文本中出现的目录名为准 |
| 技能库 skills_library/ | 每个子文件夹 = 一个技能（含 `SKILL.md`）；按任务的**输入文件形态 + 交付物要求**挑选，经 `--skills` 映射装配进 task.json |
| 行为约束 md agents/ | 手写的 agent 行为约束 md 文件（如「优先调用 serper 工具」），经 `--agent-md` 装配进 task.json，见 3.3 |

## 2. 目录布局（生成物）

```text
<数据根>/
├── skills_library/                       ← 技能库（只作引用来源，不拷贝暂存）
├── agents/                               ← 行为约束 md（手写于此，--agent-md 引用）
├── task_configs/                         ← 用户Config目录（每行一份，平铺）
│   └── {batch}-t{NN}.json
└── test_profiles/                        ← 用户Profile目录
    └── {batch}-t{NN}/                    ← task.json 的 input_dir.user_dir.path = 目录名
        ├── user_profile.json             ← 虚拟用户画像
        ├── simple_eval_rubrics.json      ← --evaluator 时：评分材料单文件
        │                                   （rubrics_ref→#/rubrics、scoring_ref→#/scoring）
        ├── MAP_Linux.json                ← 仅数据盘任务
        └── {batch}-t{NN}/{场景目录}/     ← 数据盘（与 user_dir.path 同名子目录）
```

`task_configs/` 内只放 `task-*.json`，不混入其他文件或文件夹；环境包目录名与 `input_dir.user_dir.path` 取值一致。

## 3. 生成约定

1. **MAP 目标路径**：`map_file` 中 value 以 `~` 开头时运行时解析为执行 agent 的 workspace 根目录，该取值已包含 workspace 层级，无需再写 `workspace/` 一级。合规形态：`{"场景目录": "~/场景目录"}`。
2. **默认技能**：`serper` 为平台默认技能，所有 agent 默认可用，**不要**在 `agents[].skills` 中显式指定；`skills` 只列举默认技能之外的任务专属技能（技能名 = `skills_library/` 下的文件夹名）。
3. **无数据盘任务**：`map_file` 置 `null`，且 `user_dir.path` 下**不创建**与 path 同名的源文档子目录。原因：运行时按「`user_dir.path` 下与 path 末段同名的子目录」装配数据盘；若声明了 `map_file` 却没有该子目录，启动前门禁会判定「数据盘缺失但映射非空」直接拒绝启动。
4. **多轮交互**：`queries[].use_simulator` 缺省 `false`；需要模拟用户多轮追问时置 `true`，同时必须满足两个顶层配置，缺一则多轮模式不生效且启动被门禁拦截：
   - `user_max_turn > 1`：模拟用户的最大追问次数；
   - `simulator_config == "configs/user_proxy_model.json"`：平台固定路径，运行时从这里加载 `user_simulator`（用户模拟模型）与 `evaluator`（评估模型）的配置，该路径不可改。
5. **提示词路径改写**：提示词/备注里的**本地路径**（如 `D:\...`）在沙箱内不存在，生成时必须改写——占位符（如「表格的路径在XXX」）替换为「工作区『{场景目录}』文件夹」；有数据盘而提示词未提位置时，追加一句输入文件的工作区位置说明。
6. **超时口径**：`queries[].timeout` 与顶层 `gateway_timeout` 均为单任务最长执行时长（秒），**必须 ≥ 14400**；低于 14400 会在启动前门禁被拒（长程任务按 4 小时下限设计）。

### 3.1 evaluator（可选，`--evaluator`）

启用后每个任务生成独立的评估配置，agent 之外新增一个**评估 agent**，在任务执行中按评分项打分、可把结论回灌给用户模拟器引导追问（不参与任务终止判定）：

1. **agents 声明**：追加 `{"name": "evaluator", "config": [], "skills": [], "system_prompt": null}`——评估 agent 必须在 `agents` 中声明，query 里的 `evaluate.agent_name` 才能引用它；名字未声明会被门禁拒绝。
2. **evaluate 块**（挂在 `queries[i]` 上）字段含义与要求：
   - `agent_name`：评估 agent 名，必须在 `agents[].name` 中存在且非空；
   - `session_name`：评估会话标识（区分评估轨迹与执行轨迹），非空；生成约定为 `{task}-eval`；
   - `eval_step`：评估频率，每 N 轮对话触发一次评估、只投喂最近 N 轮窗口；生成固定 `1`；
   - `to_simulator`：布尔，评估结论是否回灌 `user_simulator`；生成固定 `true`；
   - `rubrics_ref` / `scoring_ref`：评分材料的 JSON-Pointer 引用（见下）。
3. **评分材料单文件约定**：全部评分材料写入**一个文件** `simple_eval_rubrics.json`（随环境包生成于 `user_dir.path` 下），内含两个顶层键：
   - **`rubrics`**：评分项数组，每条为一个对象——
     - `id`：rubric 唯一标识（如 `G1`、`C1`），供 `scoring.bucket_map` 引用；
     - `when`：触发时机，取值 `gate` / `per_turn` / `final`——**仅 `gate` 参与一票否决**（任一 gate 项失败则整体判失败），其余为参与加权的评分项；
     - `evaluator`：判定方式，取值 `llm_judge`（模型判定）/ `oracle_cmp`（与 ground-truth 精确比对）/ `program`（程序化判定）；
     - `text`：rubric 自然语言描述，说明判什么；
     - `formula`（可选）：半形式化判据（伪代码 DSL）；`gt_ref`（可选）：ground-truth 字段引用路径（仅 `oracle_cmp` 需要）。
   - **`scoring`**：评分配置对象——
     - `gate_zero`：布尔，任一 `gate` 项失败时总分是否归零（生成固定 `true`）；
     - `weights`：评分维度权重映射（如 `{"correctness": 0.6, "process": 0.2, "provenance": 0.2}`）；
     - `bucket_map`：rubric id → 评分维度的分桶映射（如 `{"correctness": ["C1"], "process": ["P1"]}`）。
4. **引用与解引用**：`rubrics_ref="simple_eval_rubrics.json#/rubrics"`、`scoring_ref="simple_eval_rubrics.json#/scoring"` **同时指向该文件**，`#` 后为 JSON-Pointer。合规要求（任一不满足即启动被门禁拒绝）：引用形态必须为 `<文件名>#/<指针>`；引用文件必须存在于 `user_dir.path` 下；可解析为合法 JSON；且含指针首段指定的顶层键（`rubrics` / `scoring`）。
5. **rubrics 自定义**：`--rubrics` 按任务序号提供自定义 rubric 数组（JSON 文件或内联 JSON，键 = 任务序号）；缺省用内置通用模板——1 条 `gate`（核心交付物已产出，一票否决）+ `correctness` / `process` 维度的加权评分项，按 rubric id 首字母分桶（`G`=gate、`C`=correctness、`P`=process、`V`=provenance），空桶自动剔除。

### 3.2 任务专属技能（可选，`--skills`）

1. **映射形式**：`--skills` 接受 JSON 文件或内联 JSON，键 = 任务序号，值 = 技能名列表（技能名 = `skills_library/` 下的文件夹名），如 `{"1": ["xlsx", "pdf"]}`。
2. **装配方式**（只写 task.json，不拷贝文件）：
   - 技能名列表写入 `agents[0].skills`（主 agent 的专属技能）；
   - 同时置 `input_dir.skill_dir` 为技能目录名（`--skill-dir-name`，默认 `skills`）——该值是**提交时技能在 OBS 上的目录末段**，两者必须一致；
   - 技能文件本身保留在 `skills_library/` 中，**不生成暂存目录**；提交流程按 task.json 引用到的技能名，从技能库逐个上传到 OBS 的技能目录。
3. **合规要求**（任一不满足即启动被门禁拒绝）：`agents[].skills` 非空时 `input_dir.skill_dir` 必须为非空字符串；引用到的每个技能名必须真实存在于技能库中（提交上传后即存在于 OBS 技能目录下），缺失即拦。

### 3.3 行为约束 md 注入（可选，`--agent-md`）

如需约束 agent 的行为——例如**优先调用 serper 工具**、固定回答口径、限制工具使用顺序等——通过向 agent 注入 md 文件实现：

1. **写文件**：把行为约束写成 md 文件，手写于数据根 `agents/` 目录下（约定名如 `AGENT.md`），内容即给 agent 的行为指令，例如：
   ```markdown
   # 行为约束
   - 回答任何事实性问题前，优先调用 serper 工具检索求证，再给结论。
   - 检索无结果时明确说明，不编造来源。
   ```
2. **装配（只写 task.json，不拷贝文件）**：`--agent-md AGENT.md`（可重复指定多个文件，批级生效——所有任务的 main agent 均注入）：
   - 文件名列表写入 `agents[0].config`（如 `["AGENT.md"]`）；
   - 同时置 `input_dir.agent_dir` 为 agent 目录名（`--agent-dir-name`，默认 `agents`）——该值是**提交时 md 在 OBS 上的目录末段**，两者必须一致；
   - md 文件本身保留在数据根 `agents/` 中，不生成暂存目录；提交流程按 task.json 引用到的文件名，从该目录逐个上传到 OBS 的 agent 目录。
3. **运行时语义**：实例启动准备阶段，平台从 agent 目录下载 `agents[].config` 列举的全部 md 文件并注入对应 agent 的上下文，作为行为约束生效。
4. **合规要求**（任一不满足即启动被门禁拒绝）：
   - `agents[].config` 非空时 `input_dir.agent_dir` 必须为非空字符串，且与提交体 `agent_dir` 的末段一致；
   - `config` 列举的每个 md 文件必须真实存在于数据根 `agents/` 目录（提交上传后即存在于 OBS agent 目录下），缺失即拦。

### 3.4 任务数截取（可选，`--limit N`）

仅处理任务清单前 N 行（0=全部），便于分批提交。

## 4. task.json 模板

> 模板已含全部必填字段；生成时替换注释标注的字段即可。字段齐全性要求：`system`（对象，含 `platform`）；顶层 `harness_type` / `gateway_ws_url` / `gateway_timeout`；`input_dir`（对象）与 `agents` / `queries`（数组）；`queries[].agent_name` 须在 `agents[].name` 中声明，`agent_name` / `session_name` / `text` 三要素非空。

```jsonc
{
  "system": {
    "platform": ["linux"],
    "python": "3.12",
    "tools": []
  },
  "harness_type": "openclaw",
  "gateway_ws_url": "ws://127.0.0.1:18789/gateway",
  "gateway_timeout": 14400,                 // 单任务最长执行时长，>= 14400
  "workspace_base": "/home/ma-user/.openclaw",
  "input_dir": {
    "skill_dir": null,                     // 有任务专属技能时填技能目录名（默认 skills）
    "agent_dir": null,                     // --agent-md 注入时填 agent 目录名（默认 agents）
    "user_dir": {
      "path": "task-00000",                // 替换：test_profiles/ 下的目录名
      "profile_file": "user_profile.json",
      "map_file": "MAP_Linux.json"         // 无数据盘任务置 null
    }
  },
  "agents": [                              // --evaluator 时追加 evaluator 条目
    {
      "name": "main",
      "config": [],                        // --agent-md 注入的行为约束 md 文件名（见 3.3）
      "skills": []                         // 只列任务专属技能；serper 为默认技能不写
    }
  ],
  "queries": [                              // 【核心】query 列表，一行任务一条
    {
      "agent_name": "main",
      "session_name": "task-00000",        // 替换：与 user_dir.path 一致
      "text": "……",                        // 替换：任务提示词列原文（路径已按 3-5 改写）
      "use_simulator": true,                // 多轮交互
      "timeout": 14400,                     // >= 14400
      "evaluate": {                         // 可选 evaluator（--evaluator 生成，见 3.1）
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

## 5. 脚本用法

```bash
python3 -I scripts/gen_task_configs.py \
  [--xlsx 待处理任务.xlsx] [--rar 测试数据.rar] \
  [--batch-id task-YYMMDD] [--profile 自定义画像.json] \
  [--timeout 14400] [--user-max-turn 20] [--no-simulator] [--force] \
  [--limit N]                              # 仅处理前 N 行（0=全部），见 3.3
  [--evaluator [--rubrics <自定义rubrics JSON>]]   # 启用 evaluator，见 3.1
  [--skills <任务→技能映射 JSON> [--skill-dir-name skills]]  # 装配任务专属技能，见 3.2
  [--agent-md <行为约束md文件名> [--agent-dir-name agents]]  # 注入行为约束 md，见 3.3
```

- 输出目录默认 `task_configs/` 与 `test_profiles/`；**目标目录非空时拒绝执行**，`--force` 覆盖。
- 默认画像为内置虚拟人设（合成虚构，与真实个人无关）；`--profile` 指定自定义画像。
- `use_simulator` 默认开启（`--no-simulator` 关闭）。
- `--evaluator` / `--skills` 不指定时行为与基础版完全一致（无 evaluate 块、`skill_dir=null`）。
- 生成完成后建议执行本地门禁校验（task-validate 技能的 `validate_tasks.py`），全部通过再提交。
