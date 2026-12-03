---
name: task-validate
description: Hive 批跑启动前门禁：平台上**所有实例**在启动时先校验、通过后才运行 hive.py——权威实现为 scripts/prestart_gate.py（可直接覆盖 openclaw-hive 的 platform/api/services/prestart_gate.py，单一代码源；同一文件支持独立 CLI 模式对任意实例手工校验，结果写实例 main.log）。另附本地离线门禁 validate_tasks.py（提交前材料包预检）。当用户要求「校验实例 / 排查启动失败 / 部署启动门禁」时使用。
---

# Hive 批跑 · 三 task 校验（启动前门禁）

> 平台：`http://115.120.48.151:8087/`；OBS 桶：`obs://s3-asset-b-hd-cce-aifm-nlp-exp/`。
> **应用场景**：不是创建任务时的同步校验，而是**实例启动链路的强制门禁**——平台上所有实例（不区分创建者、不区分任务类型）在「启动」时先过门禁、通过后才运行 `hive.py`；权威实现即本 skill 的 `scripts/prestart_gate.py`，直接覆盖平台同名文件即完成部署。
> 校验脚本：`scripts/prestart_gate.py`（启动门禁权威实现，双模式——平台模式强制门禁、独立模式对任意实例手工校验）、`scripts/validate_tasks.py`（提交前的本地材料包离线门禁）。
> 数据根为本 skill 目录的**上级目录**（用例目录，含 `待处理任务.xlsx`、`测试数据.rar`、`skills_library/`（技能库）、`task_configs/`、`test_profiles/`）。


## 0. 目标与执行分工

> 目标：任何一条 gate 不通过就不允许启动，避免实例起来后才在沙箱里报错，浪费资源与排队时间。
> 提交前的本地离线校验由 `scripts/validate_tasks.py` 执行（见第 7 节）；实例校验与启动强制门禁由 `scripts/prestart_gate.py` 执行（R 类需实例 config.yaml / 平台 DB / 网络探测）。

### 1. 输入源

| 输入 | 来源 | 读取方式 | 是否抽样 |
|---|---|---|---|
| `task.json` | OBS：`obs://{bucket_name}/{用户Config目录}/`（本地同 `task_configs/`） | `obsutil cat` + `json.loads` | **抽样**（默认 1 个） |
| `create_params` | 平台 API：`GET /api/instances/{id}/create-params` | JSON | 全量 |
| `user_proxy_model.json` | 平台固定文件 `configs/user_proxy_model.json` | 直接读文件 | 全量 |
| `config.yaml` | 平台配置（含 `s3.bucket_name`、`sandbox.env`、`resources`） | 直接读文件 | 全量 |

**抽样策略**（只作用于 `task.json`）：默认前 **1** 个（同批由同一模板生成）；`TASK_CONFIG_SAMPLE_SIZE=0` 全量；`=N` 抽前 N 个。

**统一输出格式**：`{"id": "R02.1", "category": "serper工具校验", "status": "pass|warn|fail|skip", "detail": "..."}`；`skip` 表示上游条件不成立，不计入失败。

**校验点细化类别**（校验输出与日志的 `category` 字段统一取细化名称，与 `scripts/` 实现同步）：

| 校验点 | 细化类别 |
|---|---|
| T0.1 / T0.2 | 任务存在性(Config目录) / 任务存在性(JSON解析) |
| T01.1 / T01.2 / T01.3 | 字段校验(system) / 字段校验(通信参数) / 字段校验(容器类型) |
| T02.1 / T02.2 / T02.3 / T02.4 / T02.5 / T02.6 | Agent配置(agent_dir) / Agent配置(md文件) / Agent配置(skill_dir) / Agent配置(skill存在性) / Agent配置(name唯一) / Agent配置(model为空) |
| T03.1 / T03.2 | queries配置(agent声明) / queries配置(三要素) |
| T04.1 / T04.2 | Simulator配置(轮次上限) / Simulator配置(固定路径) |
| T05.1–T05.5 | Evaluator(评估agent) / Evaluator(必需字段) / Evaluator(rubrics) / Evaluator(rubrics_ref) / Evaluator(scoring_ref) |
| T06.1 / T06.2 / T06.3 / T06.4 | user_dir路径(首段) / user_dir路径(画像JSON) / user_dir路径(MAP JSON) / user_dir路径(数据盘) |
| R01.1 / R01.2 / R01.3 / R01.4 / R01.5 | 主Agent模型校验 / user_simulator模型校验 / evaluator键校验 / provider字段校验(user_simulator) / provider字段校验(evaluator) |
| R02.1 / R02.2 | serper工具校验 / image-reading工具校验 |
| R03.1 | harness版本校验 |
| R04.1 / R04.2 | 路径校验(桶前缀) / 路径校验(skill路径形态) |
| R05.1 / R05.2 | TTL(max_ttl) / TTL(lease_ttl) |
| R06.1 / R06.2 | Windows沙箱(资源) / Windows沙箱(env变量) |
| 附加 MAP | 数据盘映射 |

**`create_params` 字段映射**（构成 `agent_model_config` / `obs_path` 两个内存字典）：

| 字典字段 | create_params 字段 | 说明 |
|---|---|---|
| `harness_type` | `harness_type` | 实例 harness |
| `base_url` / `api_key` / `model` | `model_base_url` / `model_api_key` / `model_id` | 主 Agent 模型 |
| `harness_config_version` | `harness_config_version` | R03 判定用 |
| `skill_download_path` | `skill_dir` | 技能目录 |
| `agents_download_path` | `agent_dir` | Agent 目录 |
| `user_config_download_path` | `user_config_dir` | 用户Config目录 |
| `user_profile_download_path` | `user_profile_dir` | 用户Profile目录 |
| `traj_save_path` | `traj_save_path` | 轨迹保存路径 |

### 2. 执行顺序

```text
① 前置：任务存在性        T0
② 材料包结构校验          T01 → T06
③ 运行配置校验            R01 → R06
④ 汇总裁决                任一 gate = fail → 拒绝启动
```

建议**全量扫描后统一汇总**，而不是遇错即停——一次把问题报全，避免反复提交。

### 3. 前置检验（任务存在性 T0）

**规则描述**

`task.json` 是整个批跑的入口描述文件，也是 T01–T06 所有校验的输入前提。若该文件在 OBS 上不存在或无法解析为合法 JSON，后续材料包校验无法开展，亦将造成实例启动后才暴露的无效排队与资源占用。因此前置设为独立门禁，遵循「先确认可读、再校验内容」的顺序。

**输入**：`obs_path`；`task.json`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T0.1 | 「用户Config目录」（`obs_path.user_config_download_path`）指向的目录为空 | `OBS 上未找到 {path}` | gate |
| T0.2 | 该 `task.json` 可解析为 JSON | `{path} 不是合法 JSON：{err}` | gate |

**不通过时**：直接停止，先修正 OBS 路径或文件内容，不要继续后续步骤。

### 4. 任务 TASK 校验（T01–T06）

#### 步骤 2 · T01 字段校验

**规则描述**

`task.json` 的顶层结构描述一次批跑的执行环境与输入容器，是 T02–T06 全部取值的基础。本步骤仅约束顶层字段的存在性与类型，不涉及取值域。`task.json` 中须定义以下三组字段：

1. `system`：声明执行系统环境。

   ```jsonc
   "system": { "platform": ["linux"], "python": "3.12", "tools": [] }
   ```

2. 顶层通信参数：

   ```jsonc
   "harness_type": "openclaw",
   "gateway_ws_url": "ws://127.0.0.1:18789/gateway",
   "gateway_timeout": 14400
   ```

3. 顶层输入容器：`input_dir`（对象）、`agents`（数组）、`queries`（数组）。

**输入**：`task.json`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T01.1 | `system` 是 dict 且含 `platform` 字段 | `{src} system 必须是对象且含 platform` | gate |
| T01.2 | 顶层 `harness_type` / `gateway_ws_url` / `gateway_timeout` 均存在 | `{src} 缺少 {field}` | gate |
| T01.3 | `input_dir` 是 dict；`agents`、`queries` 是 list | `{src} {field} 必须是 {type}` | gate |

#### 步骤 4 · T02 Agent 配置

**规则描述**

在 `agents` 中定义本次运行所需的角色。配置约定如下：

1. 每个 agent 支持 `name`、`config`、`skills`、`system_prompt` 四项字段。
2. `name` 全局唯一，供 `queries[].agent_name` 引用。
3. `config` 列出该 agent 使用的 `AGENT.md` 等文件；对应资源存于 `obs_bucket/{agents_download_path}/`，并将 `agents_download_path` 的末段填入 `input_dir.agent_dir`。
4. `skills` 列出该 agent 使用的技能名；对应资源存于 `obs_bucket/{skill_download_path}/`，并将 `skill_download_path` 的末段填入 `input_dir.skill_dir`。
5. `system_prompt` 为角色系统提示词，缺省 `null`。
6. 兼容旧格式，新版配置 `agents[].model` 字段应为空或缺失，模型统一由 `agent_model_config` 提供。

**输入**：`task.json`；`obs_path`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T02.1 | `agents[].config` 非空 → `input_dir.agent_dir` 为非空字符串 | `{src} agents[{i}] 引用 md，但 agent_dir={val!r} 缺失` | gate |
| T02.2 | `agents[].config` 列举的md文件在 `obs_path.agents_download_path/` 下存在 | `{src} agents[{i}] 引用 md，但 {file} 不存在于 obs_path.agents_download_path/` | gate |
| T02.3 | `agents[].skills` 非空 → `input_dir.skill_dir` 为非空字符串 | `{src} agents[{i}] 引用 skill，但 skill_dir={val!r} 缺失` | gate |
| T02.4 | `agents[].skills` 列举的skill文件夹在 `obs_path.skill_download_path/` 下存在 | `{src} agents[{i}]：{skill} 不存在于 obs_path.skill_download_path/` | gate |
| T02.5 | `agents[].name` 存在、非空且全局唯一 | `{src} agents[{i}].name={val!r} 为空，或与其他 agent 重复` | gate |
| T02.6 | `agents[].model` 必须缺失或为空 | `{src} agents[{i}].model={val!r} 应为空` | **warning** |

#### 步骤 5 · T03 queries 配置

**规则描述**

`queries` 定义本次批跑的执行序列，元素为一次完整对话任务，按数组顺序串行执行。

1. **单任务单 query**：三个字段构成最小可执行单元——`agent_name` 须在 `agents` 中注册声明；`session_name` 决定会话粒度，同名共用上下文，异名相互隔离；`text` 为用户侧原始指令。单 query 执行完即结束，不触发后续任务。
2. **多任务串行**：以数组形式拼接多条 query，通过 `agent_name` 与 `session_name` 的组合编排执行流。`session_name` 控制上下文隔离：取值相同的 query 共享同一会话上下文，用于模拟多轮交互；取值不同则各自开启独立会话。`agent_name` 控制执行主体：取值不同即在多个 agent 间串行调度。串行执行期间任一 query 结束或中断，后续 query 不再执行，整个批跑程序立即终止。

**输入**：`task.json`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T03.1 | `queries[].agent_name` ∈ `agents[].name` | `{src} queries[{i}].agent_name={val!r} 未在 agents 中声明` | gate |
| T03.2 | `queries[].agent_name` / `session_name` / `text` 三个字段必须存在且非空 | `{src} queries[{i}] 缺少 {field} 或值为空` | gate |

#### 步骤 6 · T04 Simulator 配置

**规则描述**

默认执行模式为单轮：agent 完成一次回复后任务终止。多轮模式通过引入用户模拟模型（`user_simulator`）实现——该模型依据 agent 的回复生成后续追问，并在判定任务完成时输出 `【Task_Done】`、判定失败时输出 `【Task_Failed】`。

启用开关为 `queries[].use_simulator`，缺省 `false`。置 `true` 时须同时满足以下两项顶层配置，缺一则多轮模式不生效（`use_simulator` 未配置或为 `false` 时整条规则 skip，相关字段不参与校验）：

1. `user_max_turn > 1`：设置轮次上限，即模拟用户的最大追问次数。
2. `simulator_config == "configs/user_proxy_model.json"`：路径固定，用于加载 `user_simulator` 的模型配置。

**输入**：`task.json`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T04.1 | 任一 `queries[].use_simulator=true` → 顶层 `user_max_turn > 1` | `{src} 启用 simulator，user_max_turn={val} 必须 >1` | gate |
| T04.2 | `simulator_config == "configs/user_proxy_model.json"` | `{src} simulator_config={val!r}，固定路径应为 configs/user_proxy_model.json` | gate |

#### 步骤 7 · T05 Evaluator 检测

**规则描述**

`evaluator` 是独立的评估 agent，在任务执行过程中读取原始指令、最近若干轮对话、工具调用记录与工作区文件，按 rubric 逐项打分，并可将评估结论回灌至 `user_simulator` 以引导后续追问。evaluator 仅负责评估与建议，不参与任务终止判定。

若需在 query 执行过程中加入 evaluator，须在 `queries[i]` 中定义 `evaluate` 对象（`evaluate` 缺失时整条规则 skip）。各字段独立约定如下：

- **`agent_name`**：指定评估 agent，须在 `agents` 中声明定义。
- **`session_name`**：评估会话标识，用于区分评估轨迹与执行轨迹。
- **`eval_step`**：评估频率，每 N 轮对话触发一次评估，仅投喂最近 N 轮窗口。
- **`to_simulator`**：布尔开关，决定评估结论是否回灌至 `user_simulator` 以引导后续追问。
- **`rubrics`**：内联评分项数组，与 `rubrics_ref` 二选一。每条 rubric 为一个对象，包含以下字段：
  - `id`：rubric 唯一标识（如 `C_DEV_0001`、`G1`），供 `scoring.bucket_map` 引用；
  - `when`：触发时机，取值 `gate` / `per_turn` / `final`，仅 `gate` 参与一票否决，其余均为参与加权的评分项；
  - `evaluator`：判定方式，取值 `llm_judge`（模型判定）/ `oracle_cmp`（与 ground-truth 精确比对）/ `program`（程序化判定）；
  - `text`：rubric 自然语言描述，说明判什么；
  - `formula`（可选）：半形式化判据（伪代码 DSL，非可执行代码），供 evaluator 依据语义精确比对；
  - `gt_ref`（可选）：oracle 中对应 ground-truth 字段的引用路径，供 `oracle_cmp` 比对。
- **`rubrics_ref`**：外部 JSON-Pointer 引用，形如 `<文件名>#/<指针>`，与 `rubrics` 二选一。引用文件存于 `obs_bucket/{user_profile_download_path}/{input_dir.user_dir.path}/` 下，指针所指向的内容须为合法 rubric 数组（结构同上），解引用后注入运行时。
- **`scoring_ref`**：评分块的 JSON-Pointer 引用，形如 `<文件名>#/<指针>`，可为空。解引用后得到 `scoring` 对象，包含：
  - `gate_zero`：布尔，任一 gate 项失败时总分是否归零；
  - `weights`：各评分维度的权重映射（如 `correctness: 0.6`、`provenance: 0.2`、`process: 0.2`）；
  - `bucket_map`：rubric id 到评分维度的分桶映射（如 `correctness: ["C_DEV_0001", ...]`）。
- **单文件约定**：`rubrics_ref` 与 `scoring_ref` 可同时指向同一文件（脚本缺省即此形态）——`simple_eval_rubrics.json` 内定义 `rubrics` 与 `scoring` 两个顶层键，分别以 `#/rubrics`、`#/scoring` 指针解引用。
- **`oracle_ref`**：Ground Truth 文件的相对路径，可为空。该文件承载 `oracle_cmp` / `program` 类 rubric 比对所需的真值数据，`gt_ref` 指向其中的具体字段；未配置 oracle 时应避免定义 `oracle_cmp` 类 rubric。

**输入**：`task.json`；`obs_path`（`user_profile_download_path`）；`rubrics_ref` / `scoring_ref` 引用的 OBS 文件。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T05.1 | `evaluate.agent_name` 出现在 `agents[].name` | `{src} evaluate.agent_name={val!r} 未在 agents 中声明` | gate |
| T05.2 | `agent_name` / `session_name` / `eval_step` / `to_simulator` 四个字段必须存在且非空 | `{src} evaluate 缺少必需字段 {field}` | gate |
| T05.3 | `rubrics` 或 `rubrics_ref` 至少一个存在且值非空 | `{src} evaluate 缺少 rubrics / rubrics_ref` | gate |
| T05.4 | `rubrics_ref` 引用的文件存在于 `{bucket}/{user_profile_download_path}/{user_dir.path}/`，且顶层包含 `rubrics` | `{src} rubrics_ref 引用的 {path} 在 OBS 上不存在，或缺失 rubrics 字段` | gate |
| T05.5 | `scoring_ref` 引用的文件存在于 `{bucket}/{user_profile_download_path}/{user_dir.path}/`，且顶层包含 `scoring` | `{src} scoring_ref 引用的 {path} 在 OBS 上不存在，或缺失 scoring 字段` | gate |

#### 步骤 8 · T06 user_dir 路径校验

**规则描述**

带用户侧数据输入的任务依赖三类外部资源：用户画像（为模拟用户提供稳定人设）、源文件（任务处理对象）、映射表（声明源文件在沙箱内的目标路径）。`user_dir` 即这三类资源的描述符。

1. `path`：资料根目录在桶内的相对位置，形如 `environments/task-00000`，首段为分类目录；与 `user_profile_download_path` 共同决定实际 OBS 地址 `obs_bucket/{user_profile_download_path}/{user_dir.path}/`。
2. `profile_file`：用户画像文件名，须存在于 `path` 下，且为合法 JSON。文件内容为模拟用户的结构化人设，按主题分块组织，常见块包括：
   - **基本信息**（对象）：姓名、性别、年龄、职业、所在地、家庭情况、收入水平等静态属性；
   - **生活喜好 / 学习工作喜好**（数组）：以第一人称描述的行为习惯与偏好，塑造回复的语气与选择倾向；
   - **常用电脑工具 / 常用网站**（数组）：用户熟悉的工具与信息渠道，影响其对 agent 产出形式的预期（如偏好 PPT、Excel）；
   - **理财情况**等业务领域块（对象/数组）：按任务领域定制，如金融类任务定义风险偏好、投资经验、理财目标。
3. `map_file`：映射文件名，须存在于 `path` 下，且为合法 JSON。文件内容为「源相对路径 → 沙箱目标路径」的键值对集合：key 是数据盘子目录下文件（或目录）相对于 `path` 的相对路径，value 是其在沙箱的目标位置，`~` 前缀由运行时解析为执行 agent 的 workspace 根目录。装配阶段逐条读取该映射，将数据盘文件复制到 agent workspace 的对应位置，使 agent 在任务开始时即可访问这些文件。
4. **依赖约束**：`path` 下的同名子目录承载数据盘文件；若该子目录不存在，视为任务无数据盘输入，此时 `map_file` 须为空。

**输入**：`task.json`；`obs_path`（`user_profile_download_path`）；`profile_file` / `map_file` 引用的 OBS 文件。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T06.1 | `input_dir.user_dir.path` 的首段（如 `environments`）存在于 `obs_bucket/{user_profile_download_path}/` 下 | `user_profile_download_path={cur!r} 的子目录中未找到 user_dir.path 的首段 {head!r}` | gate |
| T06.2 | `profile_file` 配置时，`{profile_obs}/{profile_file}` 存在且可解析为 JSON | `{path} 不存在或不是合法 JSON` | gate |
| T06.3 | `map_file` 配置时，对应文件可解析为 JSON | `{path} 不是合法 JSON` | gate |
| T06.4 | 若 `{profile_obs}/{profile_obs.stem}` 目录不存在，则 `map_file` 必须为空 | `未找到源文档目录 {dir}，但 map_file={val!r} 非空` | gate |

> 到这里，一个完整合格的 `task.json` 才算定义完成。

### 5. 运行配置校验（R01–R06）

#### 步骤 9 · R01 模型校验

**规则描述**

运行期涉及三类模型角色：主 Agent、`user_simulator`、evaluator。模型层常见失效原因包括凭证过期、网关鉴权拒绝、模型标识错误、Base URL 路径缺失等，任一均会在首轮调用时报错。本步骤按「配置存在性 → 模型可用性 → 结构约束」依次校验；其中 `user_simulator` 与 evaluator 为按需触发，未启用对应能力时不要求可用。

1. **配置存在性**：若 `use_simulator=true`，则 `user_simulator` 须为 `user_proxy_model.json` 的一个 key；若 `queries[i].evaluate` 存在，则 `evaluate.agent_name` 亦须为 `user_proxy_model.json` 的一个 key。
2. **模型可用性**：对主 Agent、`user_simulator`、evaluator 各执行一次**探测命令**，验证是否可用。
3. **结构约束**：`user_simulator` 条目不得出现 `provider` 字段；**evaluator 条目必须包含非空 `provider` 字段**（无默认值：提交经 `--evaluator-provider` 提供或继承最近实例的 evaluator provider，两者皆无时脚本中止并显式提示需提供的参数；平台约定取值 `local-evaluator`）。

**输入**：`agent_model_config`；`user_proxy_model.json`；`task.json`。

```bash
# 1) OpenAI 兼容
curl -sS --max-time 3 -X POST "${BASE_URL}/v1/chat/completions" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H 'Content-Type: application/json' \
  -d '{"model":"${ID}","max_tokens":16,"messages":[{"role":"user","content":"回复 OK 就行"}]}'

# 2) Anthropic 原生
curl -sS --max-time 3 -X POST "${BASE_URL}/v1/messages" \
  -H "x-api-key: ${TOKEN}" \
  -H 'anthropic-version: 2023-06-01' \
  -H 'Content-Type: application/json' \
  -d '{"model":"${ID}","max_tokens":16,"messages":[{"role":"user","content":"回复 OK 就行"}]}'
```

**判定**：HTTP 2xx 且响应是合法 JSON → pass，否则 fail。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R01.1 | 主 Agent 读 `agent_model_config` 的 `base_url` / `api_key` / `model`（可选 `api`），实打一次返回 200 | `主 Agent 模型探测失败：{url} HTTP {code} / {err}` | gate |
| R01.2 | `use_simulator=true` 时，`user_simulator` 是 `user_proxy_model.json` 的 key，且实打一次返回 200 | `user_simulator 未在 user_proxy_model.json 中定义，或探测失败：{err}` | gate |
| R01.3 | `queries[].evaluate` 存在时，`evaluate.agent_name` 是 `user_proxy_model.json` 的 key，且实打一次返回 200 | `evaluate.agent_name={val!r} 未在 user_proxy_model.json 中定义，或探测失败：{err}` | gate |
| R01.4 | `user_simulator` 条目不能出现 `provider` 字段 | `user_simulator 不应包含 provider 字段（实际 {val!r}）` | gate |
| R01.5 | `queries[].evaluate` 存在时，`user_proxy_model.json` 的 evaluator 条目必须包含**非空 `provider` 字段**（平台约定取值 `local-evaluator`；提交侧由 `--evaluator-provider` 提供或继承最近实例，无来源时中止并显式提示） | `evaluator 条目缺少非空 provider 字段: {names}（提交时需 --evaluator-provider，平台约定取值 local-evaluator）` | gate |

#### 步骤 10 · R02 工具校验

**规则描述**

工具是 agent 在沙箱内执行任务所依赖的外部能力，凭证由平台经 `config.yaml` 的 `sandbox.env` 注入。本步骤同时校验凭证的存在性与可用性。

1. **serper 工具**：`SERPER_API_URL` 与 `SERPER_API_KEY` 均须定义且可连通。
2. **image-reading 工具**：仅 `IMAGE_READING=on` 时校验——`VL_API_URL`、`VL_API_KEY`、`VL_MODEL_ID` 均须定义且可连通（凭证缺失/探测失败的报错附「显式置 `off`」指引）；**显式 `off` 记 skip（无 VL 可校验）；未显式配置记 pass（平台默认即 `off`）**。

**输入**：`config.yaml`（`sandbox.env`）。

```bash
# Serper
curl -sS -X POST "${SERPER_API_URL%/}/search" \
  -H "Authorization: Bearer ${SERPER_API_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"q":"openai","num":1}'

# Image-Reading（VL，走 OpenAI 兼容协议）
curl -sS --max-time 3 -X POST "${VL_API_URL}/v1/chat/completions" \
  -H "Authorization: Bearer ${VL_API_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"model":"${VL_MODEL_ID}","max_tokens":16,"messages":[{"role":"user","content":"回复 OK 就行"}]}'
```

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R02.1 | `SERPER_API_URL` + `SERPER_API_KEY` 存在且可连通（200） | `serper 不可用：{url} HTTP {code} / {err}` | gate |
| R02.2 | 仅 `IMAGE_READING=on` 时校验 VL 三变量存在且可连通；显式 `off`=**skip**；未显式配置=**pass**（平台默认 off）；失败消息附置 `off` 指引 | `VL 探测失败: {err}；本实例不使用图片理解时应显式置 IMAGE_READING=off` | gate |

#### 步骤 11 · R03 harness 版本

**规则描述**

harness 配置定义 agent 的运行时行为模板，涵盖工具集、系统提示、沙箱默认值等。平台随缺陷修复持续发布新版本；旧版本仍可运行，但可能包含未修复缺陷。

本规则为**提示类**而非阻断类：版本差异不构成启动阻断条件。判定依据为前端「Harness 配置」所选版本与平台该 harness 最新已发布版本的一致性，推荐使用最新已发布版本。

**输入**：`agent_model_config`（`harness_config_version`）。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R03.1 | `agent_model_config.harness_config_version` 等于该 harness 的最新已发布版本 | `当前 harness 版本 {cur}，最新版本 {latest}，建议升级` | **warning** |

#### 步骤 12 · R04 路径校验

**规则描述**

平台对路径字段统一执行前缀拼接，拼接形式为 `obs_bucket/` + 字段值。因此字段值须为桶内相对路径，不含协议头与桶名。

`skill_download_path` 是唯一例外，支持两种形态：① 桶内对象；② 预置于沙箱镜像的本地目录。后者须填写沙箱内绝对路径（Linux `/...` 或 Windows 盘符 `C:\...`）。

**输入**：`task.json`、`obs_path`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R04.1 | 下列字段的非空值不得携带 `obs://` / `bucket_name` 前缀：`traj_save_path` / `skill_download_path` / `user_config_download_path` / `user_profile_download_path` / `agents_download_path` | `{field}={val!r} 不得携带 obs:// 或 bucket 前缀，应为桶内相对路径` | gate |
| R04.2 | `skill_download_path` 若为绝对路径，必须是合法的 Linux `/...` 或 Windows 盘符路径（`C:\...`） | `skill_download_path={val!r} 既不是桶内相对路径，也不是合法的 Linux / Windows 绝对路径` | gate |

#### 步骤 13 · R05 高级配置(TTL)

**规则描述**

对于长程任务，须通过 TTL 设置控制任务执行的最长与最短周期：

- `lease_ttl_seconds`（沙箱探活检测周期）：要求 ≥ 900s。
- `max_ttl_seconds` / `max_ttl_second`（单次执行的最长存活时间）：要求 ≥ 1800s。

**输入**：`config.yaml (sandbox.x86_cpu / sandbox.windows)`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R05.1 | `max_ttl_second` 与 `max_ttl_seconds` 均为正整数且 ≥ 1800 | `{field}={val} 必须是正整数且 >=1800` | gate |
| R05.2 | `lease_ttl_seconds`（沙箱探活周期）为正整数且 ≥ 900 | `lease_ttl_seconds={val} 必须是正整数且 >=900` | gate |

#### 步骤 14 · R06 沙箱校验(Windows)

**规则描述**

Windows 沙箱运行于虚拟机，资源开销显著高于 Linux 容器，平台对其规格设下限；同时须定义一组专用环境变量完成 agent 与 VM 的接入。两项均为启动的必要条件，缺一不可（未选 Windows 沙箱时整条规则 skip）。

1. **资源规格**：下限约束，允许高于下限。`resources.requests.cpu >= 16`、`resources.requests.memory >= 32Gi`；`resources.limits` 不得低于 `resources.requests`。
2. **环境变量**：仅校验键的存在性，不校验值内容。取值随平台发布迭代，不在用户配置范围内。
3. **自动选定项**：代码仓与镜像由平台依据 Windows 环境与 harness 配置自动选定，不在用户配置范围内。

**输入**：`config.yaml`（`sandbox_type` / `resources` / `env`）。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R06.1 | `resources.requests.cpu >= 16`、`requests.memory >= 32Gi`；`resources.limits` 不得低于 `requests` | `windows 沙箱 {field}={actual!r} 低于下限 {expected!r}` | gate |
| R06.2 | `env` 必须包含以下 4 个**变量名**：`WIN11_LEGACY_API_SECRET` / `WIN11_GO_AGENT_VERSION` / `WIN11_GO_AGENT_BUILD_SHA` / `WIN11_GUEST_HTTP_PORTS` | `windows 沙箱 env 缺少变量 {missing}；请确认【高级配置】-【沙箱配置】开启了 windows 沙箱` | gate |

### 6. 汇总裁决

#### 6.1 放行条件

| 条件 | 结论 |
|---|---|
| 所有 gate = pass | ✅ 允许启动 |
| 有 gate = fail | ❌ 拒绝启动，必须修复后重跑 |
| 无 fail，但有 warning | ✅ 允许启动，报告中列出 warning 供参考 |
| 有 `skip` | 不计失败；需在报告中注明跳过原因 |

#### 6.2 跨多文件合并

抽样多个 `task.json` 时，每条规则按最严结果合并：

```text
任一文件 fail → 该规则 fail
否则有 warn   → 该规则 warn
否则          → pass
```

### 7. 本地离线校验脚本

```bash
python3 -I scripts/validate_tasks.py [--task-dir task_configs] [--profile-dir test_profiles] [--sample N|0]
```

覆盖：T0.2（JSON 可解析）、T01–T04、**T05.1–T05.5**（T05.4/T05.5 为 rubrics_ref / scoring_ref 引用文件的本地口径，平台侧对 OBS 同一文件复核）、T06（本地材料包口径：`profile_dir` 即 `user_profile_download_path`，`user_dir.path` 相对它解析）、MAP key ↔ 数据盘文件一致性、`queries[].timeout` 与 `gateway_timeout` ≥ 14400。R01–R06 需实例侧输入（实例 config.yaml / 平台 DB / 网络探测），由 `scripts/prestart_gate.py` 独立模式执行（见附章；同一套代码即启动强制门禁，报错原样显示、逐点检测不中断，末尾打印全部校验点详情与汇总裁决）；`validate_tasks.py` 的本地门禁详情写入 `validate_tasks.log`。


---

## 附：启动前门禁 prestart_gate.py（权威实现）

**单一代码源与部署方式**：本 skill 的 `scripts/prestart_gate.py` 就是平台启动门禁本身——部署/升级只需把它**直接覆盖**到 openclaw-hive 的 `platform/api/services/prestart_gate.py`，平台按 `api.services.prestart_gate` 导入，接口不变；

**生效范围**：
1. 平台上启动链路——`platform/api/routers/instances.py` 的 `_prepare_and_launch` 在准备完成（OBS 下载、配置落盘）后、拉起 `hive.py` 之前调用 `run_prestart_gate()`；
2. 任一 gate fail → 实例置 `failed`并**直接停止**，不拉起沙箱、不占排队资源；门禁自身异常同样按未通过处理。
3. 校验点详情写入实例 `outputs/config/logs/main.log`，结论行标记「通过，继续启动」或「未通过，停止启动」。

**双模式（同一文件、同一套规则）**：

| 模式 | 方式 | 说明 |
|---|---|---|
| 平台模式 | 平台内 `from ..services.prestart_gate import run_prestart_gate` 导入 | obsutil 取平台 settings；R03 harness 版本比对读平台 DB |
| 独立模式 | 命令行直接运行 | **对平台上任意已创建实例手工校验**，结果打印到终端并写该实例 main.log；exit 0=通过 / 1=未通过 |

```bash
# 独立模式：给定实例配置与 create_params
python3 -I scripts/prestart_gate.py \
  --config <实例目录>/config.yaml \
  --create-params <create_params.json 文件或内联 JSON> \
  [--obsutil <obsutil路径>] [--db-path <platform.db>]

# 独立模式：按实例 ID 从平台 DB 自动取 create_params（含 R03 版本比对）
python3 -I scripts/prestart_gate.py \
  --instance-id <实例ID> --db-path <openclaw-hive>/platform/platform.db \
  [--config <实例目录>/config.yaml]        # 缺省 --config 时用 DB 中的 config_path
```

- `--db-path` 未提供时 R03.1（harness 版本比对）降级为 warn 跳过，其余校验点不受影响；
- 抽样：`task.json` 校验默认只取第 1 个（同批同模板），特殊情况全量——平台模式经环境变量 `TASK_CONFIG_SAMPLE_SIZE`（0=全量 / N=前 N 个），独立模式经 `--sample`；
- 平台侧实现差异：直接读实例本地 `config.yaml` / `user_proxy_model.json` / `create_params` 与平台 DB，不回环调用平台 HTTP API；OBS 侧（user_profile / 技能目录）经 obsutil 读取；模型探测超时自动重试一次（鉴权类 401 不重试，如实 fail）。
