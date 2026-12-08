---
name: task-validate
description: Hive 批跑启动前门禁：平台上所有实例在启动链路中先校验、通过后才运行 hive.py。权威实现为平台内建模块 platform/api/services/prestart_gate.py（instances.py 的 _prepare_and_launch 在实例准备完成后、拉起 hive.py 之前调用，任一 gate 校验不过即置实例 failed、不启动沙箱）；校验点的类别与门禁类型由 platform/settings/prestart_gate_checks.json 配置，改完下次启动即生效。当用户要求「校验实例 / 排查启动失败 / 调整门禁校验点」时使用。
---

# Hive 批跑 · 启动前门禁

> 平台：`http://115.120.48.151:8087/`；OBS 桶：`obs://s3-asset-b-hd-cce-aifm-nlp-exp/`。
> **应用场景**：不是创建任务时的同步校验，而是**实例启动链路的强制门禁**——平台上所有实例在「启动」时先过门禁、通过后才运行 `hive.py`；权威实现即 `platform/api/services/prestart_gate.py`。
> **生效范围**：`platform/api/routers/instances.py` 的 `_prepare_and_launch` 在实例准备完成（OBS 下载、配置落盘）后、拉起 `hive.py` 之前调用 `run_prestart_gate()`；任一 gate fail → 实例置 `failed`、不拉起沙箱、不占排队资源；门禁自身异常同样按未通过处理。
> **校验类型**：校验点类别与门禁类型的唯一数据来源是 `platform/settings/prestart_gate_checks.json`（人工维护）：门禁每次执行时重新读取，改完下一次实例启动即生效、无需重启平台。


### 1. 输入源

| 输入 | 来源 | 读取方式 | 是否抽样 |
|---|---|---|---|
| `task.json` | 实例准备阶段已下载到实例本地 configs 目录（`task_input_path`） | 直接读本地文件 | **固定只取目录序首个** json（同批任务同模板），只解析这一个；目录内是否存在 json 由 T00.1 判定 |
| `create_params` | 实例行字段 | 实例 DB 行 | 全量 |
| `config.yaml` | 实例本地文件（`s3.bucket_name`、`sandbox.env`、`resources`、TTL） | 直接读文件 | 全量 |
| `user_proxy_model.json` | 实例本地固定文件 | 直接读文件 | 全量 |
| OBS 引用材料（md / 技能 / 用户环境包 / 画像 / MAP / rubrics 引用文件） | 平台 obsutil（`ls -limit=0` 全量列举、`cat`） | 按需查询 | 按引用 |
| 模型连通性 | 复用平台「验证模型」实现（协议顺序/脱敏/超时一致） | HTTP 实打，**最多 3 次、1 次成功即通过** | — |

**统一输出格式**：`{"id": "R02.1", "category": "serper工具校验", "status": "pass|warn|fail|skip", "detail": "..."}`；`skip` 表示不适用或已设 skip，不计入失败。

**校验点细化类别**（校验输出与日志的 `category` 字段统一取细化名称，与 `prestart_gate_checks.json` 同步）：

| 校验点 | 细化类别 |
|---|---|
| T00.1 / T00.2 | 任务存在性(Config目录) / 任务存在性(JSON解析) |
| T01.1 | 字段校验(容器类型) |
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

> 原 T01.1（字段校验(system)）与 T01.2（字段校验(通信参数)）已移除：`system` 块与顶层通信字段（`harness_type` / `gateway_ws_url` / `gateway_timeout`）由 hive.py 生成 `sandbox_task_configs` 时自动补全——`system.platform` 总是按沙箱类型取 windows/linux（`python` 缺省 3.12、`tools` 缺省空列表，存在则复用），`harness_type` 按平台选择注入，通信字段存在则复用、缺失补默认（`ws://127.0.0.1:18789/gateway` / 7200），不再要求 task.json 预先声明。原 T01.3 编号顺延为 T01.1。

**`create_params` 字段映射**（校验直接读 create_params 键名）：

| create_params 字段 | 说明 |
|---|---|
| `model_base_url` / `model_id` / `model_api_key` / `model_api_type` | 主 Agent 模型（R01.1 实打） |
| `harness_config_id` / `harness_config_version_id` | R03 版本比对用 |
| `skill_dir` / `agent_dir` / `user_config_dir` / `user_profile_dir` | 四条 OBS 路径（桶内相对路径） |
| `traj_save_path` | 轨迹保存路径（R04.1 前缀校验） |

### 2. 执行顺序

```text
① 前置：任务存在性        T00
② 材料包结构校验          T01 → T06
③ 运行配置校验            R01 → R06
④ 汇总裁决                任一 gate = fail → 拒绝启动
```

**全量扫描后统一汇总**，而不是遇错即停——一次把问题报全，避免反复提交（仅 T00.2 解析失败时不继续 T01–T06）。

### 3. 前置检验（任务存在性 T00）

**规则描述**

`task.json` 是整个批跑的入口描述文件，也是 T01–T06 所有校验的输入前提。若 configs 目录下没有 task.json、或抽样的首个 task.json 无法解析为合法 JSON，后续材料包校验无法开展，亦将造成实例启动后才暴露的无效排队与资源占用。因此前置设为独立门禁，遵循「先确认可读、再校验内容」的顺序。

**输入**：实例本地 configs 目录（`task_input_path`）。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T00.1 | configs 目录下存在 task.json | `{task_input_dir} 下未找到 task.json` | gate |
| T00.2 | 抽样的 task.json 可解析为合法 JSON（不过则 T01–T06 不再执行） | `{文件名}: {解析错误}` | gate |

### 4. 任务 TASK 校验（T01–T06）

#### 步骤 2 · T01 字段校验

**规则描述**

`task.json` 的顶层结构描述一次批跑的执行环境与输入容器，是 T02–T06 全部取值的基础。本步骤仅约束容器的存在性与类型，不涉及取值域。

1. `system`：声明执行系统环境（`platform` / `python` / `tools`）。**注意**：这些字段已不校验——hive.py 生成 `sandbox_task_configs` 时自动补全（platform 按沙箱类型，其余存在则复用、缺失补默认），task.json 不写也能跑。

   ```jsonc
   "system": { "platform": ["linux"], "python": "3.12", "tools": [] }
   ```

2. 顶层通信参数 `harness_type` / `gateway_ws_url` / `gateway_timeout`：同样不校验，hive.py 自动补全（port 注入优先，否则默认 `ws://127.0.0.1:18789/gateway` / 7200）。

3. 顶层输入容器：`input_dir`（对象，**允许缺失/为空**——任务不引用 agent/skill/环境包目录时可不配置，此时 T01.1 记 skip）、`agents`（数组，必填）、`queries`（数组，必填）——**这是 T01.1 校验的全部内容**。

**输入**：抽样的 `task.json`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T01.1 | `agents`、`queries` 是 list（必填）；`input_dir` 已配置时必须是 dict，缺失/为空记 skip | `类型错误: {bad_fields}` | gate |

#### 步骤 4 · T02 Agent 配置

**规则描述**

在 `agents` 中定义本次运行所需的角色。配置约定如下：

1. 每个 agent 支持 `name`、`config`、`skills`、`system_prompt` 四项字段。
2. `name` 全局唯一，供 `queries[].agent_name` 引用。
3. `config` 列出该 agent 使用的 `AGENT.md` 等文件；对应资源存于 `obs_bucket/{agent_dir}/`，并将 `agent_dir` 的末段填入 `input_dir.agent_dir`。
4. `skills` 列出该 agent 使用的技能名；对应资源存于 `obs_bucket/{skill_dir}/`，并将 `skill_dir` 的末段填入 `input_dir.skill_dir`。
5. `system_prompt` 为角色系统提示词，缺省 `null`。
6. 兼容旧格式，新版配置 `agents[].model` 字段应为空或缺失，模型统一由平台侧提供。

**输入**：`task.json`；`create_params`（`agent_dir` / `skill_dir`）；OBS 列举。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T02.1 | `agents[].config` 非空 → `input_dir.agent_dir` 为非空字符串 | `agents[{i}] 引用 md，agent_dir={val!r} 缺失` | gate |
| T02.2 | 引用的 md 文件在 OBS `{agent_dir}/` 下存在；`agent_dir` 未配置 → **skip**（不适用，T02.1 已管引用场景） | `md 不存在于 {agent_dir}: {missing}` | gate |
| T02.3 | `agents[].skills` 非空 → `input_dir.skill_dir` 为非空字符串 | `引用技能 {skills}，skill_dir={val!r}` | gate |
| T02.4 | 引用的技能在 OBS `{skill_dir}/` 下存在；`skill_dir` 为沙箱本地绝对路径（Linux `/` 或 Windows 盘符）时记 skip | `技能不存在于 {skill_dir}: {missing}` | gate |
| T02.5 | `agents[].name` 存在、非空且全局唯一 | `agent name 为空或重复` | gate |
| T02.6 | `agents[].model` 应为空或缺失 | `agents[{i}].model 应为空` | warn |

> OBS 列举的实现要点：`obsutil ls -limit=0` 全量列举（默认只列前 1000 个对象，超千文件的技能库会被截断、字母序靠后的目录误报不存在），路径末尾斜杠已归一（带尾 `/` 会导致解析锚点双斜杠、全部条目匹配不上）。

#### 步骤 5 · T03 queries 配置

**规则描述**

`queries` 定义本次批跑的执行序列，元素为一次完整对话任务，按数组顺序串行执行。

1. **单任务单 query**：三个字段构成最小可执行单元——`agent_name` 须在 `agents` 中注册声明；`session_name` 决定会话粒度，同名共用上下文，异名相互隔离；`text` 为用户侧原始指令。单 query 执行完即结束，不触发后续任务。
2. **多任务串行**：以数组形式拼接多条 query，通过 `agent_name` 与 `session_name` 的组合编排执行流。`session_name` 控制上下文隔离：取值相同的 query 共享同一会话上下文，用于模拟多轮交互；取值不同则各自开启独立会话。`agent_name` 控制执行主体：取值不同即在多个 agent 间串行调度。串行执行期间任一 query 结束或中断，后续 query 不再执行，整个批跑程序立即终止。

**输入**：`task.json`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T03.1 | `queries[].agent_name` ∈ `agents[].name` | `queries[{i}].agent_name 未声明` | gate |
| T03.2 | `agent_name` / `session_name` / `text` 三字段存在且非空 | `缺少 {fields}` | gate |

#### 步骤 6 · T04 Simulator 配置

**规则描述**

默认执行模式为单轮：agent 完成一次回复后任务终止。多轮模式通过引入用户模拟模型（`user_simulator`）实现——该模型依据 agent 的回复生成后续追问，并在判定任务完成时输出 `【Task_Done】`、判定失败时输出 `【Task_Failed】`。

启用开关为 `queries[].use_simulator`，缺省 `false`。置 `true` 时须同时满足以下两项顶层配置，缺一则多轮模式不生效（`use_simulator` 未配置或为 `false` 时整条规则 skip）：

1. `user_max_turn >= 1`：设置轮次上限，即模拟用户的最大追问次数；**字段缺失只记 warn（软失败，不阻断）**。
2. `simulator_config == "configs/user_proxy_model.json"`：路径固定，用于加载 `user_simulator` 的模型配置。

**输入**：`task.json`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T04.1 | 任一 `use_simulator=true` → 顶层 `user_max_turn` 为数值且 **>= 1** | `user_max_turn={val!r} 必须 >=1` | gate |
| T04.2 | `simulator_config == "configs/user_proxy_model.json"` | `simulator_config={val!r}` | gate |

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
- **`rubrics_ref`**：外部 JSON-Pointer 引用，形如 `<文件名>#/<指针>`，与 `rubrics` 二选一。引用文件存于 `obs_bucket/{user_profile_dir}/{input_dir.user_dir.path}/` 下，指针按 **JSON Pointer 语义逐段解引用**——段作用于字典时须是已存在的键、作用于数组时须是合法下标（如 `user_queries.json#/0/evaluate/0/custom_rubrics`，`user_queries.json` 是数组、首段 `0` 是下标），解引用后的内容须为合法 rubric 数组（结构同上），注入运行时。
- **`scoring_ref`**：评分块的 JSON-Pointer 引用，形如 `<文件名>#/<指针>`，可为空。解引用后得到 `scoring` 对象，包含：
  - `gate_zero`：布尔，任一 gate 项失败时总分是否归零；
  - `weights`：各评分维度的权重映射（如 `correctness: 0.6`、`provenance: 0.2`、`process: 0.2`）；
  - `bucket_map`：rubric id 到评分维度的分桶映射（如 `correctness: ["C_DEV_0001", ...]`）。
- **单文件约定**：`rubrics_ref` 与 `scoring_ref` 可同时指向同一文件——`simple_eval_rubrics.json` 内定义 `rubrics` 与 `scoring` 两个顶层键，分别以 `#/rubrics`、`#/scoring` 指针解引用。
- **`oracle_ref`**：Ground Truth 文件的相对路径，可为空。该文件承载 `oracle_cmp` / `program` 类 rubric 比对所需的真值数据，`gt_ref` 指向其中的具体字段；未配置 oracle 时应避免定义 `oracle_cmp` 类 rubric。

**输入**：`task.json`；`create_params`（`user_profile_dir`）；`rubrics_ref` / `scoring_ref` 引用的 OBS 文件。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T05.1 | `evaluate.agent_name` 出现在 `agents[].name` | `未声明: {names}` | gate |
| T05.2 | `agent_name` / `session_name` / `eval_step` / `to_simulator` 四字段存在且非空 | `evaluate 缺少 {fields}` | gate |
| T05.3 | `rubrics` 或 `rubrics_ref` 至少一个存在且值非空 | `evaluate[{i}] 缺少 rubrics` | gate |
| T05.4 | `rubrics_ref` 引用的文件存在于 `{user_profile_dir}/{user_dir.path}/` 下，且指针可逐段解引用（字典键/数组下标）；`user_dir.path` 未配置但有引用 → fail，无引用 → skip | `{ref} 解引用失败：{文件} 段 {seg!r} 处无对应键/下标` | gate |
| T05.5 | 同上，作用于 `scoring_ref` | 同上 | gate |

#### 步骤 8 · T06 user_dir 路径校验

**规则描述**

带用户侧数据输入的任务依赖三类外部资源：用户画像（为模拟用户提供稳定人设）、源文件（任务处理对象）、映射表（声明源文件在沙箱内的目标路径）。`user_dir` 即这三类资源的描述符。

1. `path`：资料根目录在桶内的相对位置，形如 `environments/task-00000`，首段为分类目录；与 `user_profile_dir` 共同决定实际 OBS 地址 `obs_bucket/{user_profile_dir}/{user_dir.path}/`。
2. `profile_file`：用户画像文件名，须存在于 `path` 下，且为合法 JSON。文件内容为模拟用户的结构化人设，按主题分块组织，常见块包括：
   - **基本信息**（对象）：姓名、性别、年龄、职业、所在地、家庭情况、收入水平等静态属性；
   - **生活喜好 / 学习工作喜好**（数组）：以第一人称描述的行为习惯与偏好，塑造回复的语气与选择倾向；
   - **常用电脑工具 / 常用网站**（数组）：用户熟悉的工具与信息渠道，影响其对 agent 产出形式的预期（如偏好 PPT、Excel）；
   - **理财情况**等业务领域块（对象/数组）：按任务领域定制，如金融类任务定义风险偏好、投资经验、理财目标。
3. `map_file`：映射文件名，须存在于 `path` 下，且为合法 JSON。文件内容为「源相对路径 → 沙箱目标路径」的键值对集合：key 是数据盘子目录下文件（或目录）相对于 `path` 的相对路径，value 是其在沙箱的目标位置，`~` 前缀由运行时解析为执行 agent 的 workspace 根目录。装配阶段逐条读取该映射，将数据盘文件复制到 agent workspace 的对应位置，使 agent 在任务开始时即可访问这些文件。
4. **依赖约束**：数据盘目录 = `{user_profile_dir}/{user_dir.path}/` 下与 `user_dir.path` 末段同名的子目录。有 `map_file` → 该目录必须存在；无 `map_file` 但目录存在 → 记 warn（软失败，提示配了数据盘却没映射）；`user_dir.path` 未配置（用户主动不引用环境包）→ T06.x 全 skip。

**输入**：`task.json`；`create_params`（`user_profile_dir`）；`profile_file` / `map_file` 引用的 OBS 文件。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| T06.1 | `user_dir.path` 首段（如 `environments`）存在于 `obs_bucket/{user_profile_dir}/` 下；`user_dir.path` 未配置记 skip | `OBS 上未找到首段目录 {first_segment_rel}` | gate |
| T06.2 | `profile_file` 配置时，对应文件存在且为合法 JSON | `{profile_file} 不存在 / 不是合法 JSON` | gate |
| T06.3 | `map_file` 配置时，对应文件存在且为合法 JSON | `{map_file} 不存在 / 不是合法 JSON` | gate |
| T06.4 | 有 `map_file` → 数据盘目录必须存在；无 `map_file` 但目录存在 → warn | `未找到数据盘目录 {stem}` / `存在数据盘目录但 map_file 为空` | gate |

> 到这里，一个完整合格的 `task.json` 才算定义完成。

### 5. 运行配置校验（R01–R06）

#### 步骤 9 · R01 模型校验

**规则描述**

运行期涉及三类模型角色：主 Agent、`user_simulator`、evaluator。模型层常见失效原因包括凭证过期、网关鉴权拒绝、模型标识错误、Base URL 路径缺失等，任一均会在首轮调用时报错。本步骤按「配置存在性 → 模型可用性 → 结构约束」依次校验；其中 `user_simulator` 与 evaluator 为按需触发，未启用对应能力时不要求可用。

1. **配置存在性**：若 `use_simulator=true`，则 `user_simulator` 须为 `user_proxy_model.json` 的一个 key；若 `queries[i].evaluate` 存在，则 `evaluate.agent_name` 亦须为 `user_proxy_model.json` 的一个 key。
2. **模型可用性**：对主 Agent、`user_simulator`、evaluator 各执行**实打探测**（复用平台「验证模型」的协议顺序/请求形态/脱敏/超时），**最多重试 3 次、1 次成功即通过**（探测报错在流式行只显示异常类型，全文进失败点表格）。
3. **结构约束**：`user_simulator` 条目不得出现 `provider` 字段；**evaluator 条目必须包含非空 `provider` 字段**（平台约定取值 `local-evaluator`）。

**输入**：`create_params`（模型四件套）；`user_proxy_model.json`；`task.json`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R01.1 | 主 Agent 模型（`model_base_url` / `model_id` / `model_api_key`，可选 `model_api_type`）实打连通 | `执行报错: {异常类型}（全文见表格）` | gate |
| R01.2 | `use_simulator=true` 时，`user_simulator` 在 `user_proxy_model.json` 中定义且实打连通 | `user_simulator 未定义 / 实打失败` | gate |
| R01.3 | 有 `evaluate` 块时，`evaluate.agent_name` 在 `user_proxy_model.json` 中定义且实打连通 | `evaluate.agent_name 未定义: {names} / 实打失败` | gate |
| R01.4 | `user_simulator` 条目不得含 `provider` 字段 | `user_simulator 含 provider={val!r}` | gate |
| R01.5 | evaluator 条目必须含非空 `provider`（平台约定 `local-evaluator`） | `evaluator 条目缺少非空 provider 字段: {names}` | gate |

#### 步骤 10 · R02 工具校验

**规则描述**

工具是 agent 在沙箱内执行任务所依赖的外部能力，凭证由平台经 `config.yaml` 的 `sandbox.env` 注入。本步骤同时校验凭证的存在性与可用性。

1. **serper 工具**：`SERPER_API_URL` 与 `SERPER_API_KEY` 均须定义且可连通（偶发超时/5xx 重试 3 次，4xx 凭证错误不重试直接报）。
2. **image-reading 工具**：仅 `IMAGE_READING=on` 时校验——`VL_API_URL`、`VL_API_KEY`、`VL_MODEL_ID` 均须定义且可连通（凭证缺失/探测失败的报错附「显式置 off」指引）；**显式 `off` 记 skip**（无 VL 可校验）；**未显式配置记 pass**（平台默认即 off，不校验 VL）。当前 `prestart_gate_checks.json` 中 R02.2 整点配置为 **skip**（不执行）。

**输入**：`config.yaml`（`sandbox.env`）。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R02.1 | `SERPER_API_URL` + `SERPER_API_KEY` 存在且实打连通（200） | `执行报错: {异常类型}（全文见表格）` | gate |
| R02.2 | 仅 `IMAGE_READING=on` 时校验 VL 三变量；显式 off=skip；未配置=pass；失败消息附置 off 指引 | `执行报错: {…}；本实例不使用图片理解时应显式置 IMAGE_READING=off` | **skip**（当前配置） |

#### 步骤 11 · R03 harness 版本

**规则描述**

harness 配置定义 agent 的运行时行为模板，涵盖工具集、系统提示、沙箱默认值等。平台随缺陷修复持续发布新版本；旧版本仍可运行，但可能包含未修复缺陷。

本规则为**提示类**而非阻断类（默认 warn）：版本差异不构成启动阻断条件。判定依据为 `create_params.harness_config_version_id` 与平台 DB 中该 harness（`harness_config_id`）最新已发布（`status='published'`）版本的一致性，推荐使用最新已发布版本。

**输入**：`create_params`；平台 DB（`harness_config_versions`）。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R03.1 | `harness_config_version_id` 等于该方案的最新已发布版本 | `当前版本 id={cur}，最新已发布 id={latest}` | warn |

#### 步骤 12 · R04 路径校验

**规则描述**

平台对路径字段统一执行前缀拼接，拼接形式为 `obs_bucket/` + 字段值。因此字段值须为桶内相对路径，不含协议头与桶名。

`skill_dir` 是唯一例外，支持两种形态：① 桶内对象；② 预置于沙箱镜像的本地目录。后者须填写沙箱内绝对路径（Linux `/...` 或 Windows 盘符 `C:\...`）。

**输入**：`create_params`。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R04.1 | `traj_save_path` / `skill_dir` / `user_config_dir` / `user_profile_dir` / `agent_dir` 的非空值不得携带 `obs://` 或桶前缀 | `{fields} 携带 obs:// 或桶前缀` | gate |
| R04.2 | `skill_dir` 若为绝对路径，必须是合法的 Linux `/...` 或 Windows 盘符路径 | `skill_dir={val!r} 既不是桶内相对路径，也不是合法绝对路径` | gate |

#### 步骤 13 · R05 高级配置(TTL)

**规则描述**

对于长程任务，须通过 TTL 设置控制任务执行的最长与最短周期：

- `max_ttl_second` / `max_ttl_seconds`（单次执行的最长存活时间）：要求均为正整数且 ≥ 1800s。
- `lease_ttl_seconds`（沙箱探活检测周期）：要求正整数且 ≥ 900s。

**输入**：`config.yaml`（`sandbox.x86_cpu / sandbox.windows`）。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R05.1 | `max_ttl_second` 与 `max_ttl_seconds` 均为正整数且 >= 1800 | `{fields} 必须为正整数且 >=1800` | gate |
| R05.2 | `lease_ttl_seconds` 为正整数且 >= 900 | `lease_ttl_seconds={val!r} 必须 >=900` | gate |

#### 步骤 14 · R06 沙箱校验(Windows)

**规则描述**

Windows 沙箱运行于虚拟机，资源开销显著高于 Linux 容器，平台对其规格设下限；同时须定义一组专用环境变量完成 agent 与 VM 的接入。两项均为启动的必要条件，缺一不可（未选 Windows 沙箱时整条规则 skip）。

1. **资源规格**：下限约束，允许高于下限。`resources.requests.cpu >= 16`、`resources.requests.memory >= 32Gi`；`resources.limits` 不得低于 `resources.requests`。
2. **环境变量**：仅校验键的存在性，不校验值内容。取值随平台发布迭代，不在用户配置范围内。
3. **自动选定项**：代码仓与镜像由平台依据 Windows 环境与 harness 配置自动选定，不在用户配置范围内。

**输入**：`config.yaml`（`sandbox_active_key` / `resources` / `env`）。

**具体校验点**

| 校验点 | 规则 | 失败消息 | 类型 |
|---|---|---|---|
| R06.1 | `requests.cpu >= 16`、`requests.memory >= 32Gi`；`limits` 不低于 `requests` | `windows 沙箱低于下限: {problems}` | gate |
| R06.2 | env 必含 `WIN11_LEGACY_API_SECRET` / `WIN11_GO_AGENT_VERSION` / `WIN11_GO_AGENT_BUILD_SHA` / `WIN11_GUEST_HTTP_PORTS` 四个变量名 | `windows 沙箱 env 缺少 {missing}` | gate |

### 6. 门禁类型与汇总裁决

#### 6.1 三态与总开关

校验点 type（`prestart_gate_checks.json`）只有三种取值：

| type | 语义 |
|---|---|
| `gate` | 门禁：校验不过（fail）**阻断启动** |
| `warn` | 校验：校验不过降级为 warn 仅提示，不阻断 |
| `skip` | 不执行校验过程，直接记 skip（非法值忽略、回落 gate） |

**GATE 总开关**（条目 `"GATE"`）优先级最高，仅入口判定一次：

- `gate` = 执行全部校验，任一 fail → 拒绝启动；
- `warn` = **仍逐个执行全部校验点并如实报错，但整体不阻断启动**（返回 passed=True，失败清单进 error_summary 与 main.log）；
- `skip` = 直接放行，不执行任何校验点。

配置文件缺失/损坏/解析不到条目时按 skip 处理，直接放行——门禁配置自身的问题不阻塞生产。

#### 6.2 放行条件

| 情况 | 结论 |
|---|---|
| 无 fail（或 GATE=warn） | ✅ 允许启动（warn 仅提示） |
| 任一 fail（经三态映射后仍为 fail 的） | ❌ 拒绝启动，必须修复后重跑 |
| skip | 不计失败（不适用 / 已设 skip） |

门禁失败不会自动重试；修正配置后由用户重新发起启动。需要临时放行某个校验点时，改其 type 即可，无需重启平台。
