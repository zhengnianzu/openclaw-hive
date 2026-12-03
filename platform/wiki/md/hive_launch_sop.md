---
title: Hive 启动检验清单
category: 平台使用
tags:
- 新手
is_pinned: false
sort_order: 100
author: admin
updated_by: admin
created_at: '2026-12-01T17:30:13.264941'
updated_at: '2026-12-01T17:30:44.177933'
---

# Hive 启动检验清单

> **适用范围**：OpenClaw Hive 平台在**启动实例之前**，对材料包（`task.json` 等）与运行配置（模型、工具、路径、TTL、沙箱）做的一轮门禁检查。
> **目标**：任何一条 gate 不通过就不允许启动，避免实例起来后才在沙箱里报错，浪费资源与排队时间。
> **依据**：`hive_launch_sop.md`（校验清单）。
> **输入数据源约定**：`task.json`、`user_proxy_model.json`、`config.yaml` 为材料包/平台中的物理文件；`agent_model_config` 与 `obs_path` 为**内存字典**，均从 `platform.db` 的 `task_instances.create_params`（JSON）读取（字段映射见 1.5）。

***

## 一、前置准备

### 1.1 确认四个输入源

| 输入                         | 来源                                                                 | 读取方式                                   | 是否抽样           |
| -------------------------- | ------------------------------------------------------------------ | -------------------------------------- | -------------- |
| `task.json`                | OBS：`obs://{bucket_name}/{用户Config目录}/`                            | `obsutil cat` + `json.loads`           | **抽样**（默认 1 个） |
| `agent_model_config`（内存字典） | SQLite：`platform.db` → 表 `task_instances` 字段 `create_params`（JSON） | `load_agent_model_config(instance_id)` | 全量             |
| `obs_path`（内存字典）           | 同上                                                                 | `load_obs_path(instance_id)`           | 全量             |
| `user_proxy_model.json`    | 平台固定文件 `configs/user_proxy_model.json`                             | 直接读文件                                  | 全量             |
| `config.yaml`              | 平台配置（含 `s3.bucket_name`、`sandbox.env`、`resources`）                 | 直接读文件                                  | 全量             |

样例见 `demo_files/`。

### 1.2 解析桶名

`obs_bucket` 统一写作 `obs://{bucket_name}/`，`bucket_name` 取自 `config.yaml` 的 `s3.bucket_name`。

### 1.3 确定抽样数量

| 项  | 取值                               |
| -- | -------------------------------- |
| 默认 | 前 **1** 个 `task.json`（同批由同一模板生成） |
| 全量 | `TASK_CONFIG_SAMPLE_SIZE=0`      |
| 指定 | `TASK_CONFIG_SAMPLE_SIZE=N`      |

抽样策略只作用于 `task.json`；其余三个文件每次都全量校验。

### 1.4 统一输出格式

每条结果固定为：

```json
{"id": "T02.1", "category": "Agent 配置(agents)", "status": "pass|warn|fail|skip", "detail": "..."}
```

`skip` 表示上游条件不成立（例如未启用 Windows 沙箱），不计入失败。

### 1.5 内存字典字段映射

两个内存字典均由 `platform.db` 的 `task_instances.create_params`（JSON 字符串）读取、按下表改名后返回。

**`agent_model_config`** —— 主 Agent 模型与 harness 信息：

| 字典字段                     | SQLite 字段路径                            | 说明                       |
| ------------------------ | -------------------------------------- | ------------------------ |
| `harness_type`           | `create_params.harness_type`           | 字符串                      |
| `base_url`               | `create_params.model_base_url`         | 字符串                      |
| `api_key`                | `create_params.model_api_key`          | 字符串                      |
| `model`                  | `create_params.model_id`               | 字符串                      |
| `harness_config_version` | `create_params.harness_config_version` | 「Harness 配置」所选版本，R03 判定用 |

**`obs_path`** —— OBS 路径（对应前端「OBS 配置」表单的落库值，均为桶内相对路径）：

| 字典字段                         | SQLite 字段路径                      | 对应表单项       | 样例值                                  |
| ---------------------------- | -------------------------------- | ----------- | ------------------------------------ |
| `skill_download_path`        | `create_params.skill_dir`        | 技能目录        | `zengxiang/test_cases/test_skills`   |
| `agents_download_path`       | `create_params.agent_dir`        | Agent目录     | `zengxiang/test_cases/test_agents`   |
| `user_config_download_path`  | `create_params.user_config_dir`  | 用户Config目录  | `zengxiang/test/261130`              |
| `user_profile_download_path` | `create_params.user_profile_dir` | 用户Profile目录 | `zengxiang/test_cases/test_profiles` |
| `traj_save_path`             | `create_params.traj_save_path`   | 轨迹保存路径      | `taichu_trajs/traj_admin2611261520`  |

读取实现：

```python
import json, sqlite3

def _load_create_params(instance_id: str, db_path: str) -> dict:
    row = sqlite3.connect(db_path).execute(
        "SELECT create_params FROM task_instances WHERE id = ?", (instance_id,)
    ).fetchone()
    if not row or not row[0]:
        raise ValueError(f"task_instances.create_params not found for id={instance_id}")
    return json.loads(row[0])


def load_agent_model_config(instance_id: str, db_path: str = "platform.db") -> dict:
    p = _load_create_params(instance_id, db_path)
    return {
        "harness_type":           p.get("harness_type", ""),
        "base_url":               p.get("model_base_url", ""),
        "api_key":                p.get("model_api_key", ""),
        "model":                  p.get("model_id", ""),
        "harness_config_version": p.get("harness_config_version", ""),
    }


def load_obs_path(instance_id: str, db_path: str = "platform.db") -> dict:
    p = _load_create_params(instance_id, db_path)
    return {
        "skill_download_path":       p.get("skill_dir", ""),
        "agents_download_path":      p.get("agent_dir", ""),
        "user_config_download_path": p.get("user_config_dir", ""),
        "user_profile_download_path": p.get("user_profile_dir", ""),
        "traj_save_path":            p.get("traj_save_path", ""),
    }
```

后续步骤的 `agent_model_config` 与 `obs_path` 均指上述字典。

***

## 二、执行顺序

```text
① 前置：任务存在性        T0
② 材料包结构校验          T01 → T06
③ 运行配置校验            R01 → R06
④ 汇总裁决                任一 gate = fail → 拒绝启动
```

建议**全量扫描后统一汇总**，而不是遇错即停——一次把问题报全，避免反复提交。

***

## 三、第一阶段：前置检验(任务存在性 T0)

### 步骤 1 · T0 任务存在性

**规则描述**

`task.json` 是整个批跑的入口描述文件，也是 T01–T06 所有校验的输入前提。若该文件在 OBS 上不存在或无法解析为合法 JSON，后续材料包校验无法开展，亦将造成实例启动后才暴露的无效排队与资源占用。因此前置设为独立门禁，遵循「先确认可读、再校验内容」的顺序。

**输入**：`obs_path`；`task.json`。

**具体校验点**

| 校验点  | 规则                                                        | 失败消息                     | 类型   |
| ---- | --------------------------------------------------------- | ------------------------ | ---- |
| T0.1 | 「用户Config目录」（`obs_path.user_config_download_path`）指向的目录为空 | `OBS 上未找到 {path}`        | gate |
| T0.2 | 该 `task.json` 可解析为 JSON                                   | `{path} 不是合法 JSON：{err}` | gate |

**不通过时**：直接停止，先修正 OBS 路径或文件内容，不要继续后续步骤。

***

## 四、第二阶段：任务 TASK 校验（T01–T06）

### 步骤 2 · T01 字段校验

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
   "gateway_timeout": 7200
   ```

3. 顶层输入容器：`input_dir`（对象）、`agents`（数组）、`queries`（数组）。

**输入**：`task.json`。

**具体校验点**

| 校验点   | 规则                                                           | 失败消息                            | 类型   |
| ----- | ------------------------------------------------------------ | ------------------------------- | ---- |
| T01.1 | `system` 是 dict 且含 `platform` 字段                             | `{src} system 必须是对象且含 platform` | gate |
| T01.2 | 顶层 `harness_type` / `gateway_ws_url` / `gateway_timeout` 均存在 | `{src} 缺少 {field}`              | gate |
| T01.3 | `input_dir` 是 dict；`agents`、`queries` 是 list                 | `{src} {field} 必须是 {type}`      | gate |

### 步骤 4 · T02 Agent 配置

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

| 校验点   | 规则                                                                 | 失败消息                                                                      | 类型          |
| ----- | ------------------------------------------------------------------ | ------------------------------------------------------------------------- | ----------- |
| T02.1 | `agents[].config` 非空 → `input_dir.agent_dir` 为非空字符串                | `{src} agents[{i}] 引用 md，但 agent_dir={val!r} 缺失`                          | gate        |
| T02.2 | `agents[].config` 列举的md文件在 `obs_path.agents_download_path/` 下存在    | `{src} agents[{i}] 引用 md，但 {file} 不存在于 obs_path.agents_download_path/`    | gate        |
| T02.3 | `agents[].skills` 非空 → `input_dir.skill_dir` 为非空字符串                | `{src} agents[{i}] 引用 skill，但 skill_dir={val!r} 缺失`                       | gate        |
| T02.4 | `agents[].skills` 列举的skill文件夹在 `obs_path.skill_download_path/` 下存在 | `{src} agents[{i}] 引用 skill，但 {skill} 不存在于 obs_path.skill_download_path/` | gate        |
| T02.5 | `agents[].name` 存在、非空且全局唯一                                         | `{src} agents[{i}].name={val!r} 为空，或与其他 agent 重复`                         | gate        |
| T02.6 | `agents[].model` 必须缺失或为空                                           | `{src} agents[{i}].model={val!r} 应为空`                                     | **warning** |

### 步骤 5 · T03 queries 配置

**规则描述**

`queries` 定义本次批跑的执行序列，元素为一次完整对话任务，按数组顺序串行执行。

1. **单任务单 query**：三个字段构成最小可执行单元——`agent_name` 须在 `agents` 中注册声明；`session_name` 决定会话粒度，同名共用上下文，异名相互隔离；`text` 为用户侧原始指令。单 query 执行完即结束，不触发后续任务。
2. **多任务串行**：以数组形式拼接多条 query，通过 `agent_name` 与 `session_name` 的组合编排执行流。`session_name` 控制上下文隔离：取值相同的 query 共享同一会话上下文，用于模拟多轮交互；取值不同则各自开启独立会话。`agent_name` 控制执行主体：取值不同即在多个 agent 间串行调度。串行执行期间任一 query 结束或中断，后续 query 不再执行，整个批跑程序立即终止。

**输入**：`task.json`。

**具体校验点**

| 校验点   | 规则                                                           | 失败消息                                                  | 类型   |
| ----- | ------------------------------------------------------------ | ----------------------------------------------------- | ---- |
| T03.1 | `queries[].agent_name` ∈ `agents[].name`                     | `{src} queries[{i}].agent_name={val!r} 未在 agents 中声明` | gate |
| T03.2 | `queries[].agent_name` / `session_name` / `text` 三个字段必须存在且非空 | `{src} queries[{i}] 缺少 {field} 或值为空`                  | gate |

### 步骤 6 · T04 Simulator 配置

**规则描述**

默认执行模式为单轮：agent 完成一次回复后任务终止。多轮模式通过引入用户模拟模型（`user_simulator`）实现——该模型依据 agent 的回复生成后续追问，并在判定任务完成时输出 `【Task_Done】`、判定失败时输出 `【Task_Failed】`。

启用开关为 `queries[].use_simulator`，缺省 `false`。置 `true` 时须同时满足以下两项顶层配置，缺一则多轮模式不生效（`use_simulator` 未配置或为 `false` 时整条规则 skip，相关字段不参与校验）：

1. `user_max_turn > 1`：设置轮次上限，即模拟用户的最大追问次数。
2. `simulator_config == "configs/user_proxy_model.json"`：路径固定，用于加载 `user_simulator` 的模型配置。

**输入**：`task.json`。

**具体校验点**

| 校验点   | 规则                                                         | 失败消息                                                                  | 类型   |
| ----- | ---------------------------------------------------------- | --------------------------------------------------------------------- | ---- |
| T04.1 | 任一 `queries[].use_simulator=true` → 顶层 `user_max_turn > 1` | `{src} 启用 simulator，user_max_turn={val} 必须 >1`                        | gate |
| T04.2 | `simulator_config == "configs/user_proxy_model.json"`      | `{src} simulator_config={val!r}，固定路径应为 configs/user_proxy_model.json` | gate |

### 步骤 7 · T05 Evaluator 检测

**规则描述**

`evaluator` 是独立的评估 agent，在任务执行过程中读取原始指令、最近若干轮对话、工具调用记录与工作区文件，按 rubric 逐项打分，并可将评估结论回灌至 `user_simulator` 以引导后续追问。evaluator 仅负责评估与建议，不参与任务终止判定。

若需在 query 执行过程中加入 evaluator，须在 `queries[i]` 中定义 `evaluate` 对象（`evaluate` 缺失时整条规则 skip）。各字段独立约定如下：

* **`agent_name`**：指定评估 agent，须在 `agents` 中声明定义。
* **`session_name`**：评估会话标识，用于区分评估轨迹与执行轨迹。
* **`eval_step`**：评估频率，每 N 轮对话触发一次评估，仅投喂最近 N 轮窗口。
* **`to_simulator`**：布尔开关，决定评估结论是否回灌至 `user_simulator` 以引导后续追问。
* **`rubrics`**：内联评分项数组，与 `rubrics_ref` 二选一。每条 rubric 为一个对象，包含以下字段：
  * `id`：rubric 唯一标识（如 `C_DEV_0001`、`G1`），供 `scoring.bucket_map` 引用；
  * `when`：触发时机，取值 `gate` / `per_turn` / `final`，仅 `gate` 参与一票否决，其余均为参与加权的评分项；
  * `evaluator`：判定方式，取值 `llm_judge`（模型判定）/ `oracle_cmp`（与 ground-truth 精确比对）/ `program`（程序化判定）；
  * `text`：rubric 自然语言描述，说明判什么；
  * `formula`（可选）：半形式化判据（伪代码 DSL，非可执行代码），供 evaluator 依据语义精确比对；
  * `gt_ref`（可选）：oracle 中对应 ground-truth 字段的引用路径，供 `oracle_cmp` 比对。
* **`rubrics_ref`**：外部 JSON-Pointer 引用，形如 `<文件名>#/<指针>`，与 `rubrics` 二选一。引用文件存于 `obs_bucket/{user_profile_download_path}/{input_dir.user_dir.path}/` 下，指针所指向的内容须为合法 rubric 数组（结构同上），解引用后注入运行时。
* **`scoring_ref`**：评分块的 JSON-Pointer 引用，形如 `<文件名>#/<指针>`，可为空。解引用后得到 `scoring` 对象，包含：
  * `gate_zero`：布尔，任一 gate 项失败时总分是否归零；
  * `weights`：各评分维度的权重映射（如 `correctness: 0.6`、`provenance: 0.2`、`process: 0.2`）；
  * `bucket_map`：rubric id 到评分维度的分桶映射（如 `correctness: ["C_DEV_0001", ...]`）。
* **`oracle_ref`**：Ground Truth 文件的相对路径，可为空。该文件承载 `oracle_cmp` / `program` 类 rubric 比对所需的真值数据，`gt_ref` 指向其中的具体字段；未配置 oracle 时应避免定义 `oracle_cmp` 类 rubric。

**输入**：`task.json`；`obs_path`（`user_profile_download_path`）；`rubrics_ref` / `scoring_ref` 引用的 OBS 文件。

**具体校验点**

| 校验点   | 规则                                                                                              | 失败消息                                                     | 类型   |
| ----- | ----------------------------------------------------------------------------------------------- | -------------------------------------------------------- | ---- |
| T05.1 | `evaluate.agent_name` 出现在 `agents[].name`                                                       | `{src} evaluate.agent_name={val!r} 未在 agents 中声明`        | gate |
| T05.2 | `agent_name` / `session_name` / `eval_step` / `to_simulator` 四个字段必须存在且非空                        | `{src} evaluate 缺少必需字段 {field}`                          | gate |
| T05.3 | `rubrics` 或 `rubrics_ref` 至少一个存在且值非空                                                            | `{src} evaluate 缺少 rubrics / rubrics_ref`                | gate |
| T05.4 | `rubrics_ref` 引用的文件存在于 `{bucket}/{user_profile_download_path}/{user_dir.path}/`，且顶层包含 `rubrics` | `{src} rubrics_ref 引用的 {path} 在 OBS 上不存在，或缺失 rubrics 字段` | gate |
| T05.5 | `scoring_ref` 引用的文件存在于 `{bucket}/{user_profile_download_path}/{user_dir.path}/`，且顶层包含 `scoring` | `{src} scoring_ref 引用的 {path} 在 OBS 上不存在，或缺失 scoring 字段` | gate |

### 步骤 8 · T06 user_dir 路径校验

**规则描述**

带用户侧数据输入的任务依赖三类外部资源：用户画像（为模拟用户提供稳定人设）、源文件（任务处理对象）、映射表（声明源文件在沙箱内的目标路径）。`user_dir` 即这三类资源的描述符。

1. `path`：资料根目录在桶内的相对位置，形如 `environments/task-00000`，首段为分类目录；与 `user_profile_download_path` 共同决定实际 OBS 地址 `obs_bucket/{user_profile_download_path}/{user_dir.path}/`。
2. `profile_file`：用户画像文件名，须存在于 `path` 下，且为合法 JSON。文件内容为模拟用户的结构化人设，按主题分块组织，常见块包括：
   * **基本信息**（对象）：姓名、性别、年龄、职业、所在地、家庭情况、收入水平等静态属性；
   * **生活喜好 / 学习工作喜好**（数组）：以第一人称描述的行为习惯与偏好，塑造回复的语气与选择倾向；
   * **常用电脑工具 / 常用网站**（数组）：用户熟悉的工具与信息渠道，影响其对 agent 产出形式的预期（如偏好 PPT、Excel）；
   * **理财情况**等业务领域块（对象/数组）：按任务领域定制，如金融类任务定义风险偏好、投资经验、理财目标。
3. `map_file`：映射文件名，须存在于 `path` 下，且为合法 JSON。文件内容为「源相对路径 → 沙箱目标路径」的键值对集合：key 是数据盘子目录下文件（或目录）相对于 `path` 的相对路径，value 是其在沙箱的目标位置，`~` 前缀由运行时解析为执行 agent 的 workspace 根目录。装配阶段逐条读取该映射，将数据盘文件复制到 agent workspace 的对应位置，使 agent 在任务开始时即可访问这些文件。
4. **依赖约束**：`path` 下的同名子目录承载数据盘文件；若该子目录不存在，视为任务无数据盘输入，此时 `map_file` 须为空。

**输入**：`task.json`；`obs_path`（`user_profile_download_path`）；`profile_file` / `map_file` 引用的 OBS 文件。

**具体校验点**

| 校验点   | 规则                                                                                              | 失败消息                                                                     | 类型   |
| ----- | ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------ | ---- |
| T06.1 | `input_dir.user_dir.path` 的首段（如 `environments`）存在于 `obs_bucket/{user_profile_download_path}/` 下 | `user_profile_download_path={cur!r} 的子目录中未找到 user_dir.path 的首段 {head!r}` | gate |
| T06.2 | `profile_file` 配置时，`{profile_obs}/{profile_file}` 存在且可解析为 JSON                                  | `{path} 不存在或不是合法 JSON`                                                   | gate |
| T06.3 | `map_file` 配置时，对应文件可解析为 JSON                                                                    | `{path} 不是合法 JSON`                                                       | gate |
| T06.4 | 若 `{profile_obs}/{profile_obs.stem}` 目录不存在，则 `map_file` 必须为空                                    | `未找到源文档目录 {dir}，但 map_file={val!r} 非空`                                   | gate |

> 到这里，一个完整合格的 `task.json` 才算定义完成。

***

## 五、第三阶段：运行配置校验（R01–R06）

### 步骤 9 · R01 模型校验

**规则描述**

运行期涉及三类模型角色：主 Agent、`user_simulator`、evaluator。模型层常见失效原因包括凭证过期、网关鉴权拒绝、模型标识错误、Base URL 路径缺失等，任一均会在首轮调用时报错。本步骤按「配置存在性 → 模型可用性 → 结构约束」依次校验；其中 `user_simulator` 与 evaluator 为按需触发，未启用对应能力时不要求可用。

1. **配置存在性**：若 `use_simulator=true`，则 `user_simulator` 须为 `user_proxy_model.json` 的一个 key；若 `queries[i].evaluate` 存在，则 `evaluate.agent_name` 亦须为 `user_proxy_model.json` 的一个 key。
2. **模型可用性**：对主 Agent、`user_simulator`、evaluator 各执行一次**探测命令**，验证是否可用。
3. **结构约束**：`user_simulator` 条目不得出现 `provider` 字段。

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

| 校验点   | 规则                                                                                         | 失败消息                                                                   | 类型   |
| ----- | ------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------- | ---- |
| R01.1 | 主 Agent 读 `agent_model_config` 的 `base_url` / `api_key` / `model`（可选 `api`），实打一次返回 200     | `主 Agent 模型探测失败：{url} HTTP {code} / {err}`                             | gate |
| R01.2 | `use_simulator=true` 时，`user_simulator` 是 `user_proxy_model.json` 的 key，且实打一次返回 200        | `user_simulator 未在 user_proxy_model.json 中定义，或探测失败：{err}`              | gate |
| R01.3 | `queries[].evaluate` 存在时，`evaluate.agent_name` 是 `user_proxy_model.json` 的 key，且实打一次返回 200 | `evaluate.agent_name={val!r} 未在 user_proxy_model.json 中定义，或探测失败：{err}` | gate |
| R01.4 | `user_simulator` 条目不能出现 `provider` 字段                                                      | `user_simulator 不应包含 provider 字段（实际 {val!r}）`                          | gate |

### 步骤 10 · R02 工具校验

**规则描述**

工具是 agent 在沙箱内执行任务所依赖的外部能力，凭证由平台经 `config.yaml` 的 `sandbox.env` 注入。本步骤同时校验凭证的存在性与可用性。

1. **serper 工具**：`SERPER_API_URL` 与 `SERPER_API_KEY` 均须定义且可连通。
2. **image-reading 工具**：`IMAGE_READING=on` 时，`VL_API_URL`、`VL_API_KEY`、`VL_MODEL_ID` 均须定义且可连通；不使用时应显式置 `off`。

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

| 校验点   | 规则                                                                                  | 失败消息                                       | 类型   |
| ----- | ----------------------------------------------------------------------------------- | ------------------------------------------ | ---- |
| R02.1 | `SERPER_API_URL` + `SERPER_API_KEY` 存在且可连通（200）                                     | `serper 不可用：{url} HTTP {code} / {err}`     | gate |
| R02.2 | `IMAGE_READING=on` 时，`VL_API_URL` + `VL_API_KEY` + `VL_MODEL_ID` 存在且可连通；不用建议置 `off` | `IMAGE_READING=on 但 VL 变量缺失或不连通：{missing}` | gate |

### 步骤 11 · R03 harness 版本

**规则描述**

harness 配置定义 agent 的运行时行为模板，涵盖工具集、系统提示、沙箱默认值等。平台随缺陷修复持续发布新版本；旧版本仍可运行，但可能包含未修复缺陷。

本规则为**提示类**而非阻断类：版本差异不构成启动阻断条件。判定依据为前端「Harness 配置」所选版本与平台该 harness 最新已发布版本的一致性，推荐使用最新已发布版本。

**输入**：`agent_model_config`（`harness_config_version`）

**具体校验点**

| 校验点   | 规则                                                              | 失败消息                                     | 类型          |
| ----- | --------------------------------------------------------------- | ---------------------------------------- | ----------- |
| R03.1 | `agent_model_config.harness_config_version`等于该 harness 的最新已发布版本 | `当前 harness 版本 {cur}，最新版本 {latest}，建议升级` | **warning** |

### 步骤 12 · R04 路径校验

**规则描述**

平台对路径字段统一执行前缀拼接，拼接形式为 `obs_bucket/` + 字段值。因此字段值须为桶内相对路径，不含协议头与桶名。

`skill_download_path` 是唯一例外，支持两种形态：① 桶内对象；② 预置于沙箱镜像的本地目录。后者须填写沙箱内绝对路径（Linux `/...` 或 Windows 盘符 `C:\...`）。

**输入**：`task.json`、`obs_path`。

**具体校验点**

| 校验点   | 规则                                                                                                                                                                      | 失败消息                                                                | 类型   |
| ----- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------- | ---- |
| R04.1 | 下列字段的非空值不得携带 `obs://` / `bucket_name` 前缀：`traj_save_path` / `skill_download_path` / `user_config_download_path` / `user_profile_download_path` / `agents_download_path` | `{field}={val!r} 不得携带 obs:// 或 bucket 前缀，应为桶内相对路径`                  | gate |
| R04.2 | `skill_download_path` 若为绝对路径，必须是合法的 Linux `/...` 或 Windows 盘符路径（`C:\...`）                                                                                               | `skill_download_path={val!r} 既不是桶内相对路径，也不是合法的 Linux / Windows 绝对路径` | gate |

### 步骤 13 · R05 高级配置(TTL)

**规则描述**

对于长程任务，须通过 TTL 设置控制任务执行的最长与最短周期：

* `lease_ttl_seconds`（沙箱探活检测周期）：要求 ≥ 900s。
* `max_ttl_seconds` / `max_ttl_second`（单次执行的最长存活时间）：要求 ≥ 1800s。

**输入**：`config.yaml (sandbox.x86_cpu / sandbox.windows)`。

**具体校验点**

| 校验点   | 规则                                                 | 失败消息                                    | 类型   |
| ----- | -------------------------------------------------- | --------------------------------------- | ---- |
| R05.1 | `max_ttl_second` 与 `max_ttl_seconds` 均为正整数且 ≥ 1800 | `{field}={val} 必须是正整数且 >=1800`          | gate |
| R05.2 | `lease_ttl_seconds`（沙箱探活周期）为正整数且 ≥ 900             | `lease_ttl_seconds={val} 必须是正整数且 >=900` | gate |

### 步骤 14 · R06 沙箱校验(Windows)

**规则描述**

Windows 沙箱运行于虚拟机，资源开销显著高于 Linux 容器，平台对其规格设下限；同时须定义一组专用环境变量完成 agent 与 VM 的接入。两项均为启动的必要条件，缺一不可（未选 Windows 沙箱时整条规则 skip）。

1. **资源规格**：下限约束，允许高于下限。`resources.requests.cpu >= 16`、`resources.requests.memory >= 32Gi`；`resources.limits` 不得低于 `resources.requests`。
2. **环境变量**：仅校验键的存在性，不校验值内容。取值随平台发布迭代，不在用户配置范围内。
3. **自动选定项**：代码仓与镜像由平台依据 Windows 环境与 harness 配置自动选定，不在用户配置范围内。

**输入**：`config.yaml`（`sandbox_type` / `resources` / `env`）。

**具体校验点**

| 校验点   | 规则                                                                                                                                   | 失败消息                                                           | 类型   |
| ----- | ------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------- | ---- |
| R06.1 | `resources.requests.cpu >= 16`、`requests.memory >= 32Gi`；`resources.limits` 不得低于 `requests`                                          | `windows 沙箱 {field}={actual!r} 低于下限 {expected!r}`              | gate |
| R06.2 | `env` 必须包含以下 4 个**变量名**：`WIN11_LEGACY_API_SECRET` / `WIN11_GO_AGENT_VERSION` / `WIN11_GO_AGENT_BUILD_SHA` / `WIN11_GUEST_HTTP_PORTS` | `windows 沙箱 env 缺少变量 {missing}；请确认【高级配置】-【沙箱配置】开启了 windows 沙箱` | gate |

***

## 六、汇总裁决

### 6.1 放行条件

| 条件                | 结论                       |
| ----------------- | ------------------------ |
| 所有 gate = pass    | ✅ 允许启动                   |
| 有 gate = fail     | ❌ 拒绝启动，必须修复后重跑           |
| 无 fail，但有 warning | ✅ 允许启动，报告中列出 warning 供参考 |
| 有 `skip`          | 不计失败；需在报告中注明跳过原因         |

### 6.2 跨多文件合并

抽样多个 `task.json` 时，每条规则按最严结果合并：

```text
任一文件 fail → 该规则 fail
否则有 warn   → 该规则 warn
否则          → pass
```
