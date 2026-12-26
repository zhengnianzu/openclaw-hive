# 多步骤流水线（Pipeline）— 设计与实现文档

> 状态：**第一期已实现**（2026-12-25），支持 rollout → reformat，同沙箱复用，仅 Linux。
> 目标：把「一个实例 = 一个代码仓 + 一个入口脚本」拆成可配置的步骤。每一步可以单独选代码仓、声明复用还是新建沙箱、单独限流，步骤之间通过明确的文件接口交接。
> 使用说明（面向写步骤脚本和配模板的人）见 wiki 页面 [pipeline_steps.md](../wiki/md/pipeline_steps.md)。

## 背景

改造前，新建任务页的全部参数（`InstanceCreate`）在 `create_instance_impl` 里一次性展开成实例 config.yaml。hive.py 按样本执行：建沙箱 → `_execute_task()` → `_upload_traj_to_obs` → 关闭沙箱。

轨迹格式转换（reformat）耦合在 rollout 代码里：openclaw-task 的 `scripts/task_status.py:run_stats()` 末尾直接调用 `export_roller` 和 `export_panguml`。想单独重跑转换、换转换代码，或在转换后接别的处理，都只能改 rollout 代码本身。

## 已确认的设计决策

| 问题 | 决策 | 原因 |
|---|---|---|
| 样本怎么推进 | 按样本串行：一个样本走完整条链再算完成 | 和 hive 现有的 per-sample worker 模型一致，失败重跑粒度不变 |
| 执行放哪 | 留在 hive.py，平台只负责配置展开和校验 | hive 是独立进程，平台重启不影响；PR #64 把执行放进 uvicorn 进程，4 个 worker 都会恢复和派发，导致重复执行 |
| 代码 | 每一步可以单独选代码仓，缺省与第一步共用 | reformat 和 rollout 的发布节奏不同 |
| 沙箱参数 | 只有新建沙箱的步骤能覆盖，其余继承 | 复用的沙箱已经建好，改了也不会生效 |
| 配置载体 | 新增「流水线模板」实体，新建任务时选择 | 同一套步骤组合会被很多任务复用 |
| 限流 | 每一步可以单独设置 `max_concurrency` | 后续步骤可能调用有配额的服务 |
| 交接格式 | 自定义 `hive.step-input/v1` 和 `hive.step-result/v1` | 借鉴 PR #64 的 result.json 思路，但不兼容它的格式 |

PR #64（平台侧 chain_scheduler）做过评审，只借鉴了它的契约思路，没有复用代码。它的主要问题包括：
- 执行在 uvicorn 进程里，且 4 个 worker 没有 leader 选举；
- 每一步都新建沙箱；
- 产物经平台主机中转，单文件 32MB、200 个文件封顶；
- 下游只拿得到紧邻上游的文件；
- 与 hive.py 重复约 7000 行逻辑。

## 架构

```
新建任务页 (InstanceCreate)              流水线模板 (pipeline_templates 表)
  T/S/H/C 四组参数                         steps: [{id, type, overrides{code_repo_id, input_version, ...}, inputs, ...}]
  pipeline_template_id   ─────────────┐
  source_traj_path（restore 用）       │    代码管理 code_repo_inputs（input.yaml v1、v2…）
                                      ▼
            create_instance_impl（platform/api/routers/instances.py）
              1. 载入模板，validate_steps 再校验一次
              2. rollout 的 overrides 改写本次请求（model_id 等）
              3. 按原逻辑生成 config.yaml
              4. expand_pipeline → run_config.pipeline（补齐代码包、入口、input 版本快照、参数、输出端口）
              5. create_params 存展开后的快照
                                      │
                       启动前门禁 R07.1 / R07.2（prestart_gate.py）
                                      │
                                      ▼
            hive.py main(): parse_pipeline（utils/pipeline.py，与门禁同一套解析器）
              每个样本: _execute_pipeline
                step 0 rollout : 现有 _execute_task 全流程（只多注入环境变量）
                step 1 reformat: 停本地网关 → 解压本步代码 → 校验输入 → 写 input.json
                                 → 跑脚本 → 读 result.json → 判定
              结束: 一次 _upload_traj_to_obs（含 _steps/）→ 关沙箱
```

## 参数分层

新建任务页的参数按「作用对象」分为四组。分组定义在 `services/pipeline_templates.py` 的 `PARAM_GROUPS`。

| 组 | 字段 | 层级 | 模板能否覆盖 |
|---|---|---|---|
| T 任务与数据 | `name, task_name, start_index, total_num, traj_save_path, source_traj_path, skill_dir, default_skills, agent_dir, user_config_dir, user_profile_dir, copy_complete_from, queue_id, concurrent_num` | 实例共享 | 不能 |
| S 沙箱运行时 | `image_name, sandbox_config_id, max_ttl_second, api_wait_enabled, serper_*, image_reading, vl_*, extra_envs` | 步骤级 | 只有 `sandbox: new` 的步骤可以 |
| H Harness 与模型 | `harness_type, harness_config_*, model_*, suffix_api_keys, proxy_enable, invite_code, agents, user_proxy_*` | 步骤级 | 只有 rollout 可以 |
| C 代码与入口 | `code_repo_id, input_version, main_python_file, timeout, step_env` | 步骤级 | 每一步都可以（含第一步的 `code_repo_id`） |

约束：
- 模板里不能保存任何明文密钥（`model_api_key, serper_api_key, vl_api_key, user_proxy_api_key`，以及 `agents[].api_key`），校验时直接拒绝；
- 交接文件里也不出现 key，key 仍由新建任务页和现有发 key 流程处理；
- `step_env` 是进程级环境变量，只注入这一步的脚本进程；S 组的 env 是沙箱级的，在建沙箱时注入。

### 步骤参数：代码管理里的 input.yaml 版本

步骤参数不在模板或新建任务页里手填，统一来自代码管理里每份代码的 input.yaml（2026-12-26 起）：

- **存储**：`code_repo_inputs` 表（`repo_id, version, content, note, created_by, created_at`，`UNIQUE(repo_id, version)`）。每次保存生成新版本 v1、v2…，已存版本不可修改。`code_repos.default_input_version` 指向默认版本；第一个版本自动成为默认。
- **迁移**：`init_db` 把旧 `code_repos.input_yaml` 列里非空的内容存成 v1 并设为默认（`migrate_code_repo_inputs`，幂等）。旧列保留，不再读写。
- **模板选版本**：每一步的 `overrides.input_version`（C 组，正整数，可空）。空 = 建实例时该代码仓的默认版本。代码仓按这一步实际用的代码取：自带的 `code_repo_id`；`same_as` 复用时取被复用那一步的代码仓；第一步取模板第一步的 `code_repo_id`，没有就取请求里的 `code_repo_id`（新建任务页 / harness 默认代码仓）。
- **建实例时快照**：`expand_pipeline` 把解析到的版本写进每步的 `extra_config: {repo_id, version, content}`（内容为空时不写），同时把内容解析成 `params`，按步骤类型的 `params_schema` 校验（已知键校验类型，未知键放行）。之后再改默认版本，已建实例不受影响。
- **交给脚本**：见下文「运行时接口」的 `HIVE_EXTRA_CONFIG`。
- 旧模板里存的 `params` 读出时丢弃，编辑页提示迁到 input 版本；请求里的 `step_params` 字段已删除（pydantic 忽略未知字段，老调用方不会报错，但参数不再生效）。

## 步骤类型

步骤类型定义写在 `services/pipeline_templates.py` 的 `STEP_TYPES` 里，通过 `GET /api/pipeline-templates/step-types` 下发给前端。

| 字段 | rollout | reformat |
|---|---|---|
| consumes | T、S、H、C | C |
| sandbox | 只能是 `new`，必须是第一步 | 只能是 `reuse`（`new` 放第二期） |
| harness_start | true | false |
| 缺省代码 | 模板第一步的代码仓，没选时用新建任务页 / harness 默认代码仓 | `same_as: rollout`，入口 `scripts/step_reformat.py` |
| inputs | 无 | `task_root`(dir)、`stats`(file, `traj_stats/v1`)、`proxy_logs`(dir, `llm_proxy_lite/v1`)，都是必需的，缺省连到 rollout 的同名输出 |
| outputs | `task_root`=`.`、`logs`、`stats`=`logs/traj_stats_result.json`、`proxy_logs`=`logs_proxy` | `roller`=`logs/roller`、`panguml`=`logs/panguml` |
| params | 无已知键 | `formats`：`roller`、`panguml` 的子集 |

reformat 带有 `replaces_inline_export` 标记：只要模板里有 reformat，展开时就给 rollout 加上 `step_env: {HIVE_SKIP_INLINE_EXPORT: "1"}`。openclaw-task 的 `run_stats` 看到这个变量就跳过内嵌导出（这个改动已合入 openclaw-task main，commit `2012ffb`）。rollout 用的代码仓如果没有这个改动，会照旧做一次内嵌导出，reformat 再覆盖一次，结果不受影响。

模板保存时的校验（`validate_steps`）：
- 最多 8 步，id 唯一且符合 `^[a-zA-Z][a-zA-Z0-9_-]{0,31}$`；
- 第一步必须是 rollout，rollout 只能出现在第一步；
- inputs 只能引用前面步骤的已声明输出，kind 必须一致，两边都声明了 format 时 format 也必须一致；
- 第一步不能设置 `max_concurrency`，它的并发就是实例的 `concurrent_num`；
- `on_reject` 只能是 `stop` 或 `continue`。

## 运行时接口

hive 和步骤脚本之间只通过两个文件交接，都放在沙箱内的 `{workspace}/_steps/{step_id}/attempt-001/`：

| 文件 | 谁写 | schema |
|---|---|---|
| `input.json` | hive | `hive.step-input/v1`：task 信息、step（id/type/attempt/params）、inputs（local_path、obs_uri、available_locally）、path_map、upstream（各步结论和 params） |
| `result.json` | 脚本 | `hive.step-result/v1`：decision、outputs、params、metrics、error |
| `step.log` | hive | 脚本的 stdout/stderr（rollout 以外的步骤） |

交接文件的路径通过环境变量 `HIVE_STEP_INPUT`、`HIVE_STEP_OUTPUT`、`HIVE_STEP_ID` 传给脚本。字段的完整说明见 wiki 页面。

**`HIVE_EXTRA_CONFIG`**：这一步选到了 input 版本（快照里有 `extra_config` 且内容非空）时，hive 把内容写到沙箱 `_steps/{step_id}/attempt-001/extra_config.yaml`，并把这个**文件路径**放进环境变量 `HIVE_EXTRA_CONFIG`，和 `HIVE_STEP_*` 一起注入（`_step_env_exports`；第一步 rollout 的 `harness_automation.py` 和后续步骤的脚本都能读到）。restore 不跑脚本，忽略。脚本自行解析这份 YAML。没有版本时不设这个变量。文件随 `_steps/` 上传 OBS，事后可核对用的是哪份配置。

不用命令行参数：不认识这个变量的脚本直接忽略，不会像 argparse 遇到未知参数那样退出。变量值放路径而不放内容，避免换行、引号转义和长度限制，配置内容也不会出现在进程列表里。

判定规则（`utils/pipeline.py:normalize_result`）：

| 情况 | 结论 | 错误码 |
|---|---|---|
| 没写 result.json，退出码为 0 | pass，outputs 用声明值 | — |
| 没写 result.json，退出码非 0 | error | S008 |
| result.json 不是合法 JSON，或 decision 取值非法 | error | P001（fail_fast） |
| 写了 pass，但退出码非 0 | error | S008 |
| 必需的输入路径不存在（运行脚本前用 `test -d/-f` 检查） | error，脚本不执行 | P002（task_side） |
| reject，且 `on_reject: stop` | 样本失败，后续步骤记为 skipped | P003（task_side） |
| reject，且 `on_reject: continue` | 继续执行下一步 | — |

## hive 侧实现（hive.py、utils/pipeline.py）

- `utils/pipeline.py` 只放纯函数，不碰沙箱和网络：
  - `parse_pipeline`：解析配置，没有流水线时返回空列表，hive 走原来的 `_execute_task`；
  - `build_step_input`、`resolve_output`、`normalize_result`：生成交接文件和判定结论；
  - `code_root_of`、`code_extract_dir`：计算每一步的代码目录。
  - 平台的门禁按文件路径加载同一个模块（`prestart_gate._load_hive_pipeline_module`），保证平台和 hive 用同一套规则。
- 第 0 步（rollout）原样调用 `_execute_task`，只多两样东西：
  - 用 `_step_env_prefix` 注入 `HIVE_STEP_*` 和 `step_env` 环境变量；
  - 用 `_main_script_timeout` 支持按步设置超时。
- 后续步骤的执行顺序：
  1. 进入第 1 步前，先执行 `_gen_proxy_summary`，再 SIGTERM 停掉本地网关 `llm_proxy_lite`，最多等 10 秒，之后 KILL。这样 `logs_proxy/traj/data` 能写完。
  2. 本步有自己的代码包时，解压到 `{workspace}/_code/{step_id}/`。平台所有代码包都叫 `openclaw-task.tar`，直接解压会覆盖 rollout 的代码。
  3. 检查每个输入路径是否存在，再写 input.json，然后跑脚本：
     `export ... && cd <code_root> && { python <入口> > step.log 2>&1; rc=$?; cat step.log; exit $rc; }`
  4. 读 result.json，规范化，解析 outputs 的本地路径和 OBS 地址，把带解析结果的 result.json 写回沙箱存档。相对路径一律以第一步的任务根目录（`{workspace}/openclaw-task`）为基准。本步即使有自己的代码包，`_code/{step_id}/` 也只用来 cd 和跑脚本，产物仍然写在任务根目录的 `logs/` 下。
- 按步限流：`run_tasks` 为每个设置了 `max_concurrency` 的步骤建一个 `asyncio.Semaphore`。
- 记录：每个样本每步向 `outputs/config/steps.jsonl` 追加一行（config_name、task_idx、step_id、decision、error_code、env_id、elapsed、finished_at）。某一步失败后，后续步骤各写一行 `skipped`。
- 收尾：整条链结束时调用一次现有的 `_upload_traj_to_obs`，上传列表里多加 `{workspace}/_steps`。
- 第一期限制：`parse_pipeline` 拒绝 windows 和 harmony 沙箱，也拒绝后续步骤 `sandbox: new`。

### 沙箱命令的注意事项

沙箱 exec 接口虽然传的是 `["/bin/bash", "-c", cmd]`，命令实际是由 `/bin/sh`（dash）执行的。试跑中遇到过两个坑，都已修复：

- 不能用 `set -o pipefail` 之类的 bash 语法，dash 会报 `Illegal option` 并返回 2。
- `pkill -f <模式>` 会匹配到执行它的 shell 自己的命令行，把自己杀掉（rc=143）。模式首字母要加方括号，例如 `[l]lm_proxy_lite/app.py`。

## 平台侧实现

| 位置 | 内容 |
|---|---|
| [api/services/pipeline_templates.py](../api/services/pipeline_templates.py) | 参数分组、`STEP_TYPES`、`validate_steps`、`expand_pipeline`（解析 input 版本、写 `extra_config`）、`parse_input_yaml`、`summarize_steps_jsonl` |
| [api/models/pipeline_template.py](../api/models/pipeline_template.py) | `PipelineStep`（`params` 已废弃，读出时丢弃；`overrides_yaml` 是模板页「其它覆盖」） |
| [api/routers/pipeline_templates.py](../api/routers/pipeline_templates.py) | 模板 CRUD、步骤类型、实例按步汇总 |
| [api/core/database.py](../api/core/database.py) | `pipeline_templates` 表；`code_repo_inputs` 表；`code_repos.default_input_version` 列（`CODE_REPO_PARAM_COLUMNS`）；`migrate_code_repo_inputs` |
| [api/models/instance.py](../api/models/instance.py) | `InstanceCreate.pipeline_template_id`、`source_traj_path` |
| [api/models/batch_experiment.py](../api/models/batch_experiment.py) | `BatchCommonParams.pipeline_template_id`，整批共用，透传给每个子任务 |
| [api/models/code_repo.py](../api/models/code_repo.py)、[api/routers/code_repos.py](../api/routers/code_repos.py) | input.yaml 版本的增查、设默认、校验、版本对比；代码文件浏览（只读） |
| [api/routers/instances.py](../api/routers/instances.py) | 建实例时载入模板、改写请求、展开流水线、保存快照；`_prepare_instance` 同步后续步骤用到的代码仓 |
| [api/services/prestart_gate.py](../api/services/prestart_gate.py) | R07.1：用 hive 的解析器校验配置；R07.2：检查每一步的代码包存在 |
| [settings/prestart_gate_checks.json](../settings/prestart_gate_checks.json) | R07.1、R07.2 登记为 gate |

对外 API（`/openapi/v1/tasks`）直接接收 `InstanceCreate`，不需要额外改动就支持 `pipeline_template_id` 和 `source_traj_path`。

### 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/pipeline-templates/step-types` | 步骤类型定义 |
| GET | `/api/pipeline-templates` | 模板列表 |
| GET | `/api/pipeline-templates/{id}` | 模板详情 |
| POST | `/api/pipeline-templates` | 新建（operator），名称唯一，保存前校验 |
| PUT | `/api/pipeline-templates/{id}` | 修改描述、步骤、启用状态（operator） |
| DELETE | `/api/pipeline-templates/{id}` | 删除（operator）；已建实例有快照，不受影响 |
| GET | `/api/instances/{id}/steps` | 读实例的 steps.jsonl 并按步汇总。每个样本每步取最后一条记录，统计 pass/reject/error/skipped、通过率、错误码、平均耗时；`config` 给出每步的代码仓、入口和 input 版本（建实例时的快照） |
| GET | `/api/code-repos/{id}` | 单个代码仓（含 `default_input_version`、`input_version_count`） |
| GET | `/api/code-repos/{id}/inputs` | input.yaml 版本列表（倒序，不带内容） |
| GET | `/api/code-repos/{id}/inputs/{version}` | 某个版本的内容 |
| POST | `/api/code-repos/{id}/inputs` | 另存新版本（operator）：`{content, note, set_default}`，版本号 = max+1，YAML 不合法返回 400 |
| PATCH | `/api/code-repos/{id}` | `default_input_version` 设默认版本，版本必须存在 |
| POST | `/api/code-repos/{id}/inputs/validate` | 校验 YAML 语法，并按各步骤类型的 `params_schema` 检查识别到的参数；不落库 |
| GET | `/api/code-repos/{id}/inputs-diff?a=&b=` | 两个版本全文逐行对比 |
| GET | `/api/code-repos/{id}/files?path=`、`/file?path=` | 浏览平台上已下载的代码（git 仓是工作副本，obs 仓是内容目录）。只读，拒绝越界路径、指向外部的软链和 `.git`；单文件最多显示 512 KB，二进制不显示 |

### 快照与复制

`create_params` 保存 `pipeline`（展开结果，含每步 `extra_config` 版本快照）、`pipeline_template_name`、`pipeline_repo_ids`，以及请求里的 `pipeline_template_id`。之后修改或删除模板、改代码仓默认 input 版本，都不影响已建实例。复制实例时，前端会丢弃快照字段（以及旧实例的 `step_params`），按模板重新展开。

### 前端

| 页面 | 改动 |
|---|---|
| [PipelineTemplates.vue](../frontend/src/views/PipelineTemplates.vue)（菜单「流水线管理」） | 流水线列表：按名称和状态筛选，发布、下线、删除。只有已发布的流水线会出现在新建任务页 |
| [PipelineEditor.vue](../frontend/src/views/PipelineEditor.vue)（`/pipeline-templates/new`、`/pipeline-templates/:id`） | 流水线编辑页，分三块：<br>上方流程图：输入样本 → 按沙箱分组的步骤 → 输出结果，点击节点切换阶段；<br>左侧阶段列表：添加模块、上移、下移、移除；<br>右侧阶段配置分四个页签：基础配置（阶段 ID、代码仓（第一步也可选）、input.yaml 版本下拉 + 只读预览、执行命令、运行环境）、输入参数（输入连线只列出类型匹配的上游输出）、执行策略（超时、限流、reject 后的处理）、资源与环境（环境变量，rollout 还有「覆盖新建任务页参数」）。<br>侧栏显示步骤接口（输入输出端口、交接文件）和配置预览。<br>保存草稿 = 停用状态保存，发布 = 启用。<br>调试运行、执行到当前阶段、继续沙箱调试三个按钮先占位（置灰），后续实现 |
| [CodeManagement.vue](../frontend/src/views/CodeManagement.vue) | 代码仓列表，新增「input」列（默认版本 / 版本数）；「打开」进入工作区。新建时可选填 input.yaml（存成 v1） |
| [CodeRepoWorkspace.vue](../frontend/src/views/CodeRepoWorkspace.vue)（`/code-repos/:id`） | 代码仓工作区，三栏：<br>左：代码仓信息（来源、分支、最新提交、版本、入口）、同名其他版本切换、文件目录；<br>中：文件内容（行号，YAML 高亮）；<br>右：Extra 配置 / input.yaml —— 配置预览、参数说明（顶层参数 + 各步骤识别的参数）、版本对比；基于某版本编辑后另存新版本、设为默认、校验配置 |
| [CreateInstance.vue](../frontend/src/views/CreateInstance.vue) | 「高级 → 代码仓」二选一：单个代码仓 / 流水线。流水线模式选模板，只读预览每步的代码仓、input 版本、沙箱新建 / 复用；「OBS配置 → 源轨迹保存路径」在流水线第一步为 restore 时必填 |
| [InstanceDetail.vue](../frontend/src/views/InstanceDetail.vue) + [PipelineSteps.vue](../frontend/src/components/PipelineSteps.vue) | 有流水线的实例多一个「流水线」页签：每步的代码仓 / 入口 / input 版本，以及漏斗和统计表 |

## OBS 布局

产物仍然放在原来的位置，现有的浅层分析、导出、沙箱交付物下载都不受影响：

```
{traj_save_path}/{config_stem}/
├── logs/              含 roller/、panguml/（reformat 产物）
├── logs_proxy/
├── ...                harness 会话等原有内容
└── _steps/
    ├── rollout/attempt-001/{input.json, result.json, extra_config.yaml?}
    └── reformat/attempt-001/{input.json, result.json, step.log, extra_config.yaml?}
```

## 测试与验证

- hive：`test/test_pipeline.py`，覆盖解析和拒绝、判定、输出解析、input.json 生成，以及 `_execute_pipeline` 的 pass、reject→P003、缺输入→P002、坏收据→P001、rollout 失败后 reformat 记为 skipped。
- 平台：`platform/test/test_pipeline_templates.py`（22 个用例），覆盖模板校验、展开结果能被 hive 解析、input 版本解析（指定 / 默认 / 无版本、same_as 取被复用仓）、旧 params 丢弃、建实例端到端（版本快照不随默认版本变化）、旧 input_yaml 迁移、代码浏览越界防护、校验与版本对比接口，以及停用模板被拒。
- hive：`test_extra_config_passed_to_scripts` 覆盖有内容时写 extra_config.yaml 并注入 `HIVE_EXTRA_CONFIG`，命令行不变；没有时不注入。
- 等价性：用一份真实 pi 轨迹在本地跑 step_reformat，`trace_ACTF.json` 和 `filter_stats.json` 与沙箱内嵌导出完全一致。其余文件只有会话源路径字段不同。
- 线上试跑（2026-12-25）：实例 `2612252046-admin2612252046-pipe-a3e5`，基于 4236 号实例（claude-code，Linux，1 个样本）复制，模板「rollout+reformat」，reformat 用代码仓 324（openclaw-task `reformat-main`，`2012ffb`）。
  - rollout pass，耗时 73 秒；reformat pass，耗时 1.2 秒。两步的 env_id 相同。
  - reformat 的三个输入都是 `available_locally=true`，`formats` 来自代码仓 input.yaml。
  - 产出 ACTF 1 条、SFT 0 条、分段 2 个、PanguML 文件 6 个，全部上传到 OBS。
  - 试跑暴露并已修复三个问题：沙箱 `/bin/sh` 不支持 `pipefail`；`pkill -f` 会杀掉执行它的 shell；自带代码包的步骤，输出 `local_path` 按本步代码目录拼接（应为任务根目录）。

## 已知问题

- **重跑时状态显示提前变成 finished**：重启有失败记录的实例时，平台用 `completed + failed >= total` 判终态，旧的 failed 记录会让状态在 hive 还在跑时就显示为 finished。这是平台原有的计数逻辑，与流水线无关。
- **`task_step_records` 表未做**：按步汇总直接读 steps.jsonl，没有入库。需要跨实例统计时再做 tracker 同步。

## restore：跳过 rollout，对已有轨迹重跑 reformat（2026-12-25）

原第二期「reformat 的 `sandbox: new` 模式」改用 restore 实现：新增第一步类型 `restore`（`first_only`，sandbox `new`，`harness_start: false`，consumes T/S/C，outputs 与 rollout 相同），模板为 `restore → reformat`。

- 源目录：新建任务页「OBS配置 → 源轨迹保存路径」（`InstanceCreate.source_traj_path`，T 组，可选），展开时作为 restore 的 `params.source_traj_path`，覆盖 input.yaml 里的同名键。去掉桶前缀后存进快照；与本实例 `traj_save_path` 相同时拒绝。没选模板或第一步不是 restore 却填了这个字段，返回 400。样本仍按「用户Config目录」枚举，每个样本读 `{source_traj_path}/{config_stem}/`。
- 下载：`utils/pipeline.py:restore_plan` 是 `_upload_traj_to_obs` 的逆映射。`logs/`、`logs_proxy/` 回到任务根目录，各 agent workspace 和 `_FW.upload_paths` 回到原路径（hermes 带 `profiles/<agent>/` 一层）。路径与原沙箱一致，所以不需要 `path_map`。
- `hive.py:_execute_restore`：解压代码 → 逐项 `obsutil cp -r -f -flat` → 删掉旧的 `logs/roller`、`logs/panguml` → 检查 stats。obsutil 下载不存在的前缀时返回 0 并留下空目录，所以非 0 退出码记 P004（retry），stats 缺失记 P002。
- restore 时 `main()` 强制 `proxy_enable=False`；上传时仍把下载回来的 `logs_proxy` 带到新目录。
- 平台：`validate_steps` 里 reformat 的缺省输入 `rollout.*` 改连到第一步；编辑页第 0 步可以选择类型。
- 本地验证：按 `restore_plan` 从 `traj_admin2612252046-pipe/task-qa-cc-shelf/` 下载后跑 step_reformat（openclaw-task main `2012ffb`），结论为 pass，ACTF 2 条、分段 2 个、PanguML 文件 6 个。原试跑只有 ACTF 1 条：这个样本 rollout 跑过两次（`logs/trajectories/` 下有 20261225T204707 和 20261225T205242），上传不清理目标目录，OBS 上积累了两次的会话（20423613、533fbc7f）。原沙箱里只有最后一次的会话，restore 会把两次都下载回来，export_roller 按首条用户输入匹配，两条都会导出。
- 已知限制：源样本在同一个轨迹目录里重跑过时，restore 会带回旧会话，产出的 ACTF 会多于原来。需要严格对齐时，先清理源目录里的旧会话，或者只用没有重跑过的实例作为源。

## 多节点流水线任务（2026-12-26）

多个智能体节点串成一条流水线，每个节点有自己的 harness / 模型 / key 和 OBS 结果路径，例如：

```
数据集 → node1（claude-code，新建沙箱，结果 test1）→ reformat（reuse，test1）
       → node2（codex，新建沙箱，先导入 node1 的结果，结果 test2）→ reformat2（reuse，test2）
```

### 模型

- **阶段 = 沙箱组 = 一个普通实例。** 模板里每个 `sandbox: new` 的步骤开一个新阶段，后面的 reuse 步骤跟着它。每个阶段实例就是一个单实例流水线，进度、日志、浅层分析、导出、重启都沿用实例原有功能。
- 新表 `pipeline_runs`（流水线任务）：`id, name, template_id, template_name, params_json, status, current_stage, error, created_by, created_at, updated_at`。`task_instances` 加 `pipeline_run_id`、`pipeline_stage`（0 起）。
- `params_json = {base: 启动页公共参数, nodes: {节点id: 按节点填的值}, stages: [{head, step_ids, steps, imports, request}]}`，`request` 是该阶段解析好的 InstanceCreate，含 key；读接口用 `mask_create_params` 打码。
- run 状态：`pending`（建 / 续跑中）、`running`、`completed`（每阶段样本全部通过）、`finished`（跑完但有失败样本，可续跑）、`failed`、`stopped`。

### 模板（services/pipeline_templates.py）

- rollout（编辑页叫「智能体节点」）不再限定第一步，第一步之后出现即开新阶段；restore 仍只能是第一步。最多 4 个阶段。
- 每一步的 overrides 都可以带 `config_template_id`：智能体节点引用智能体模板，reuse 步骤引用同类型的算子模板（见下文「配置模板」）。合并顺序：启动页任务级参数 < 配置模板 < 节点覆盖项 < 启动页按节点改的值。
- 非第一阶段的智能体节点有 `imports: [上游节点id]`，缺省为上一阶段；`[]` 表示不导入。只能引用前面阶段的智能体节点。
- reuse 步骤的缺省输入和 `same_as` 连本阶段的第一个节点；显式引用其它阶段的步骤会被拒绝（不同阶段是不同沙箱）。
- `split_stages(steps)` 按 `sandbox: new` 切段，每段单独 `expand_pipeline`。`expand_pipeline` 新增 `imports=[{name, obs_root}]`（写到第一步）和 `resume_steps`；传入多阶段 steps 时报错。
- 单实例入口（`POST /api/instances` 带 `pipeline_template_id`）遇到多阶段模板返回 400，单阶段模板行为不变（也会展开第一步的 `config_template_id`）。

### 配置模板（api/services/config_template_params.py、routers/config_templates.py）

新建任务页的四个页签（OBS配置、Harness配置、用户模拟配置、高级配置）都可以存进配置模板，流水线节点直接选模板。

- **共享、不存 Key**：所有人可见、可选，创建者和管理员可以修改 / 删除（其他人 403）。`is_default` 仍按创建者算，`?default=true` 只取自己的默认模板。保存时剥掉 `model_api_key`、`serper_api_key`、`vl_api_key`、`user_proxy_api_key`、`agents[].api_key`，名字带 KEY / TOKEN / SECRET / PASSWORD 的 extra_envs 只留名字、清空值。Key 在启动流水线任务时按节点填写。
- **invite_code 打码显示、按原文使用**：invite_code 能拿去申请 key，配置模板的读接口、启动页 preview、实例详情的 create-params、流水线任务详情都按 `mask_secret` 打码（顶层和 agents[] 里的都算）。建实例时后端按模板 id 读原文。编辑或复制时，原样提交回来的掩码按原模板换回原文（复制带 `copy_from`），启动页节点弹窗提交的掩码由 `plan_stages` 按模板换回。对不上原值的掩码返回 400。
- **两类**（`config_templates.kind`），内容存 `params_json`：
  - 智能体模板 `agent`：InstanceCreate 字段的子集。顶部 harness_type / harness_config_id / harness_config_version_id；OBS 的 skill_dir、default_skills、agent_dir、user_config_dir、user_profile_dir；Harness 的模型、代理、VL 等；agents；高级的 max_ttl_second、sandbox_config_id、image_name、code_repo_id、input_version、extra_envs。都可以不填。任务级参数（名称、任务标识、样本范围、并发、队列、结果路径、源轨迹路径）不进模板。`input_version` 展开成步骤覆盖项。
  - 算子模板 `operator`：`step_type`（目前只有 reformat）、code_repo_id、input_version、main_python_file、timeout、step_env、on_reject，以及 `rules`。
- **规则** `rules`：步骤类型 `params_schema` 里的 enum 数组 / boolean 属性就是规则，前端据此生成勾选框（reformat 是 `formats` ⊂ {roller, panguml}）。按 schema 校验，展开时覆盖 input.yaml 解析出的同名参数。加新规则只需在 `STEP_TYPES[*].params_schema` 里登记。
- **展开**：`resolve_step_templates(conn, steps)` 把模板合并进每步（模板 < 节点）。智能体节点的请求字段放在 `step["template_request"]`，reuse 步骤的字段合并进 overrides；节点 on_reject 为空时取模板值，都没有时为 stop。类型不匹配（智能体节点引用算子模板、reformat 引用别的 step_type）返回 400。单实例入口和 `POST /api/pipeline-runs` 都先调它，`expand_pipeline` 保持纯函数。
- **数据集是任务级的**：启动页没填 user_config_dir 时取第一个节点模板里的值，后续阶段模板里的值忽略（下游样本要和上游同名）。
- **启动时按节点修改**：`nodes` 的键可以是任意步骤 id。智能体节点可改智能体模板的全部字段（数据集除外）以及结果路径和 Key；reuse 步骤可改 code_repo_id、input_version、main_python_file、timeout、step_env、rules、on_reject，写进该阶段 steps 的副本。空值等于沿用模板值。
- `GET /api/pipeline-runs/preview?template_id=`：启动页用，返回各阶段的步骤 id 和合并模板后的步骤（带 `template_request`、`config_template_name`），作为节点弹窗的预填值。
- **迁移**：init_db 时如果 `config_templates` 没有 `params_json` 列，先 `CREATE TABLE config_templates_bak_20261226 AS SELECT * FROM config_templates` 备份，再加 `kind`、`params_json` 两列，用旧列生成 params_json 并去掉 agents 里的 key。旧列保留，保存时同步写入。老客户端只传旧字段也能用。

### hive（hive.py、utils/pipeline.py）

- **导入上游**：`StepConfig.imports`，只允许在启动 harness 的第一步。`_execute_task` 上传配置后执行 `mkdir -p {workspace}/_upstream/{name} && obsutil cp {obs_root}/{config_stem}/ ... -r -f -flat`，非 0 退出码记 P004，目录为空记 P002。input.json 的 `inputs[name]` 为 `kind: dir`（`local_path`、`obs_uri`），环境变量 `HIVE_UPSTREAM_DIR` 指向第一个导入的目录。放在独立目录、不还原到原路径，因为上下游 harness 不同。
- **样本白名单**：`{task_output_path}/include.jsonl` 存在时，`run_tasks` 只跑名单里的 config（`_apply_include_list`）。
- **步骤级续跑**（`pipeline.resume_steps: true`，平台只给阶段实例打开）：上传成功后往 steps.jsonl 追加 `step_id: "_upload"`。启动时 `compute_resume_points` 对未完成样本算起点：每步取最新记录，起点 = 第一个不是 pass 的步骤，且要求 `_upload` 记录在前面步骤最后一次 pass 之后；起点为 0 时从头跑。续跑时新建沙箱、解压代码，用 `_execute_restore(source_root=本阶段 traj_save_path)` 把本样本自己的轨迹下载回来，从起点执行，attempt = 原最大值 + 1。`summarize_steps_jsonl` 跳过 `_` 开头的标记。

### 平台编排（services/pipeline_runs.py + routers/pipeline_runs.py）

- `POST /api/pipeline-runs {template_id, base, nodes}`：`plan_stages` 解析每阶段的 InstanceCreate 并提前校验，结果路径缺省 `{harness 前缀}/traj_{task_name}_{节点id}`，各阶段不能相同。下游阶段 `start_index=0, total_num=0`，`source_traj_path` 只给第一阶段。只创建并启动第 1 阶段（`create_instance_impl(..., pipeline_stage=...)` + `start_instance`，队列逻辑不变）。
- 推进：`background_cache_refresher`（只在 leader worker 跑）每轮调 `pipeline_runs.tick()`，看 running 的 run 的当前阶段实例：
  - 还在 created / queued / preparing / running，或已判 completed / finished 但进程没退出 → 等；
  - completed / finished：最后一阶段 → run 置 completed / finished；没有通过的样本 → failed；否则 `UPDATE ... SET current_stage=k+1 WHERE current_stage=k AND status='running'` 抢占，建阶段 k+1：`include.jsonl` = 阶段 k 的 complete.jsonl，imports 的 `obs_root` = 上游实例 config.yaml 的 `s3.bucket_name`（hive 上传用的桶）+ `traj_save_path`；
  - failed / stopped → run 置 failed / stopped，记原因。
- `POST /{id}/resume`：从第一个「没建实例 / 不是 completed / 通过数 < 样本数」的阶段重启（已有实例就重启同一个实例，跳过 complete.jsonl 里的样本）。重启前清空该实例的 failed.jsonl，避免状态同步拿旧失败数把正在跑的实例判成 finished。下游阶段在上游重跑后重新生成 include.jsonl 再重启。
- `POST /{id}/stop`：run 先置 stopped，再停当前阶段实例。`GET /api/pipeline-runs`、`GET /{id}`：每阶段的实例、状态、通过 / 失败 / 样本数、结果路径，详情带打码后的参数。
- 阶段实例的 total_tasks：`_prepare_instance` 发现 include.jsonl 时取「名单 ∩ 输入目录」的数量。

### 前端

- `components/ParamTabs.vue`：四个页签的参数表单，`mode=agent` 显示顶部 harness 方案和四个页签，`mode=operator` 显示「高级配置」和「规则」。配置模板弹窗和启动页节点弹窗共用。
- 配置模板页（`views/ConfigTemplates.vue`）：类型、创建者两列，「全部 / 我创建的」「智能体 / 算子」筛选；别人的模板只读，可「复制为我的模板」。
- 流水线编辑页：「添加模块」里有「智能体节点（新建沙箱，开始新阶段）」。智能体节点选智能体模板并显示摘要，另有导入上游结果；reformat 选算子模板，规则勾选缺省取模板值，改了就作为节点覆盖项。代码仓、input 版本、入口文件收进「节点覆盖（可选）」折叠区。reject 策略缺省「跟随算子模板」。流程图按阶段标「阶段 1 / 阶段 2」。
- 新建任务页顶部切换「普通任务 | 流水线任务」。流水线任务模式下只填任务级参数（名称、任务标识、并发、数据集、样本范围、队列，第一步是 restore 时加源轨迹路径），四个页签不显示。`components/CreatePipelineRun.vue` 用 preview 接口画出每个阶段的全部步骤，点任一节点弹出 ParamTabs，预填模板值；保存只记下与模板不同的字段（节点标「已修改」），可「恢复模板值」。智能体节点必须填 Key、结果路径不能重复，否则节点标红、不能提交。
- 「流水线任务」菜单：列表 `PipelineRuns.vue`、详情 `PipelineRunDetail.vue`（阶段图、样本漏斗、各阶段参数、续跑 / 停止 / 复制）。任务列表里阶段实例显示「流水线 #id · 阶段 k」标签，模板列表有「启动」按钮。

### 测试

- `test/test_pipeline.py`（hive）：imports 解析与下载、`compute_resume_points`、续跑走还原分支、include.jsonl。
- `platform/test/test_pipeline_templates.py`：拆阶段、本阶段缺省连线、imports 缺省与校验、配置模板字段、`_upload` 不计入汇总。
- `platform/test/test_config_templates.py`：共享可见、非创建者不能改、智能体模板拒绝任务级字段、算子模板校验、老客户端兼容、迁移生成 params_json 且有备份表、Key 不落库。
- `platform/test/test_pipeline_runs.py`：reuse 步骤的启动时修改写进阶段 steps、数据集只取任务级；合并优先级、结果路径缺省与去重、推进（两个调用方拿同一份旧快照只建一个阶段实例）、include.jsonl 与 imports 写进 config.yaml、阶段失败后续跑跳过已通过阶段、没有通过样本时 run 失败、停止、脱敏。

## 第二期

- eval 等新步骤类型：有了具体任务定义后，在 `STEP_TYPES` 里登记。
- Windows 和鸿蒙沙箱支持。
- 编辑页的调试：起一个沙箱跑单个样本，可以执行到当前阶段、复用沙箱继续调试，并实时查看每步日志和产物。编辑页已经留出按钮和「调试会话」页签。
