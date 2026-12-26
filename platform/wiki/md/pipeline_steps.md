---
title: 流水线步骤接口说明
category: 平台使用
tags:
- 流水线
- 步骤
- reformat
summary: 用流水线模板把一个任务拆成 rollout、reformat 等步骤：参数怎么分层、步骤之间交接什么文件、结论怎么判定、产物放在哪。
is_pinned: false
sort_order: 130
author: admin
created_at: '2026-12-25T12:00:00'
updated_at: '2026-12-25T23:00:00'
---

# 流水线步骤接口说明

> 本页面向写步骤脚本、配流水线模板的人。只想用流水线建任务，看 [流水线使用说明](#/wiki/pipeline-usage)。

不选流水线模板时，一个实例只跑一个入口脚本，行为和以前完全一样。选了模板后，每个样本在同一个沙箱里按步骤依次执行。第一期只有两种步骤：

| 步骤类型 | 作用 | 沙箱 | 入口 |
|---|---|---|---|
| `rollout` | 跑 harness，产出轨迹和日志 | 只能是 `new`，必须是第一步 | 代码仓的 `harness_automation.py`，与现在一致 |
| `reformat` | 把 rollout 的会话和网关记录导出成 Roller / PanguML 格式 | `reuse`（沿用 rollout 的沙箱） | 缺省 `scripts/step_reformat.py`，代码与 rollout 共用 |

第一期限制：
- 只支持 Linux 沙箱，Windows 和鸿蒙沙箱会被启动前门禁 R07.1 拒绝；
- 后续步骤不能新建沙箱。

## 一、参数分层

新建任务页的参数分为四组。模板里每一步只能覆盖它用到的组。

| 组 | 内容 | 能否在模板里覆盖 |
|---|---|---|
| T 任务与数据 | 测试集、样本范围、OBS 保存路径、技能/画像目录、队列、样本并发 | 不能，始终取新建任务页 |
| S 沙箱运行时 | 镜像、沙箱配置、TTL、搜索/看图服务、额外环境变量 | 只有 `sandbox: new` 的步骤可以 |
| H Harness 与模型 | harness 配置、模型地址和 ID、agents、用户模拟器 | 只有 rollout 可以 |
| C 代码与入口 | 代码仓、input.yaml 版本、入口脚本、超时、`step_env` | 每一步都可以（第一步也能选代码仓） |

模板里不能填任何 API key。key 仍由新建任务页和现有发 key 流程处理，交接文件里也不会出现 key。

### 步骤参数：input.yaml 版本

步骤参数不在模板里手填，来自 **代码管理** 里每份代码的 input.yaml：

- 在代码管理打开一个代码仓，右侧「Extra 配置 / input.yaml」可以查看、校验、对比版本。编辑后保存成新版本（v1、v2…），已存的版本不能改；可以把任意版本设为默认。
- 模板里每一步选「代码仓 + input 版本」。版本留空 = 建实例时该代码仓的默认版本。`same_as` 复用代码的步骤（如 reformat 缺省与 rollout 共用），版本从被复用的代码仓里选。
- 建实例时版本号和内容会快照下来，之后改默认版本不影响已建实例。
- 内容按两种方式交给脚本：
  - 解析成 `input.json` 的 `step.params`（平台按步骤类型校验已知键，例如 reformat 的 `formats`）；
  - 原文写到 `_steps/{step_id}/attempt-001/extra_config.yaml`，文件路径放在环境变量 `HIVE_EXTRA_CONFIG` 里，脚本自行解析。

### 规则：在算子模板里勾选

步骤类型 `params_schema` 里的勾选类参数（枚举数组、开关）叫 **规则**，例如 reformat 的导出格式 `formats`。规则可以在三个地方设置，后面的覆盖前面的：

1. 「配置模板」里的算子模板（类型选「算子模板」，在「规则」页签勾选）；
2. 流水线编辑页 reformat 节点上的「规则」勾选；
3. 启动流水线任务时点 reformat 节点，在弹窗里修改（只对本次任务生效）。

设置了的规则覆盖 input.yaml 里的同名参数，脚本照常从 `input.json` 的 `step.params` 读取，不需要改动。都没设置时按 input.yaml，再没有就用脚本的缺省值。

模板里有 reformat 时，平台自动给 rollout 加上 `step_env: {HIVE_SKIP_INLINE_EXPORT: "1"}`。代码仓的 `run_stats` 看到这个变量就跳过内嵌的 Roller / PanguML 导出，改由 reformat 步骤来做，避免重复导出。

## 二、步骤脚本的接口

hive 和步骤脚本之间只通过两个文件交接，都放在沙箱内：

```
{workspace}/_steps/{step_id}/attempt-001/
├── input.json     hive 写，脚本读
├── result.json    脚本写，hive 读
├── step.log       脚本的 stdout/stderr（rollout 以外的步骤）
└── extra_config.yaml   选了 input 版本时才有，内容就是那个版本的 input.yaml
```

脚本通过环境变量拿到交接文件和配置文件的路径：

| 环境变量 | 含义 |
|---|---|
| `HIVE_STEP_ID` | 当前步骤 id |
| `HIVE_STEP_INPUT` | input.json 的绝对路径 |
| `HIVE_STEP_OUTPUT` | result.json 应写到的绝对路径 |
| `HIVE_EXTRA_CONFIG` | 本步 input.yaml 版本写成的文件 `extra_config.yaml` 的路径；没选版本时不设置 |
| `HIVE_UPSTREAM_DIR` | 多节点流水线任务里，非第一阶段的智能体节点导入的第一个上游结果目录（`_upstream/<节点ID>/`）；没有导入时不设置 |

模板里配的 `step_env` 也以环境变量注入，只对这一步的脚本进程生效。

**环境变量 `HIVE_EXTRA_CONFIG`**：这一步选到了 input 版本时，hive 设置 `HIVE_EXTRA_CONFIG=<extra_config.yaml 的路径>`，rollout 的 `harness_automation.py` 和后续步骤的脚本都能读到；没选版本时不设。命令行不加任何参数，不读这个变量的老脚本不受影响：

```python
import os, yaml
path = os.environ.get("HIVE_EXTRA_CONFIG")
extra = yaml.safe_load(open(path, encoding="utf-8")) if path else {}
```

### input.json（`hive.step-input/v1`）

```json
{
  "schema": "hive.step-input/v1",
  "task": {
    "config_name": "task-261204-t02.json",
    "task_idx": 3,
    "harness": "pi",
    "data_config": "/home/ma-user/workspace/config/task-261204-t02.json",
    "traj_obs_root": "s3-asset-b-hd-cce-aifm-nlp-exp/pi_trajs/traj_admin2612251726/task-261204-t02/"
  },
  "step": {"id": "reformat", "type": "reformat", "attempt": 1,
           "params": {"formats": ["roller", "panguml"]}},
  "inputs": {
    "task_root":  {"from": "rollout.task_root",  "kind": "dir",
                   "local_path": "/home/ma-user/workspace/openclaw-task",
                   "obs_uri": "s3-asset-.../task-261204-t02/", "available_locally": true},
    "stats":      {"from": "rollout.stats", "kind": "file",
                   "local_path": "/home/ma-user/workspace/openclaw-task/logs/traj_stats_result.json",
                   "obs_uri": "s3-asset-.../task-261204-t02/logs/traj_stats_result.json",
                   "available_locally": true},
    "proxy_logs": {"from": "rollout.proxy_logs", "kind": "dir",
                   "local_path": "/home/ma-user/workspace/openclaw-task/logs_proxy",
                   "obs_uri": "s3-asset-.../task-261204-t02/logs_proxy/", "available_locally": true}
  },
  "path_map": {},
  "upstream": {"rollout": {"decision": "pass", "params": {}}}
}
```

- `inputs`：模板里连好的上游输出，`local_path` 是沙箱内可直接使用的路径。同沙箱时 `available_locally` 恒为 true，脚本直接读本地文件，不需要从 OBS 下载。
- `obs_uri`：这份产物最终会上传到的 OBS 位置，供记录和追溯使用。只有 `logs/`、`logs_proxy/` 下的产物和代码根目录本身才有这个字段。
- `path_map`：第一期恒为空。第二期新沙箱模式下，它记录原沙箱路径到新路径的前缀映射。
- `upstream`：已执行步骤的结论和它们交给下游的 `params`。

hive 在运行脚本前会检查每个输入路径是否存在。缺失时，本步判为 error（错误码 P002），脚本不会被执行。

### result.json（`hive.step-result/v1`）

```json
{
  "schema": "hive.step-result/v1",
  "step": "reformat",
  "attempt": 1,
  "decision": "pass",
  "outputs": {"roller": {"path": "logs/roller"}, "panguml": {"path": "logs/panguml"}},
  "params": {"sft_count": 1},
  "metrics": {"actf": 1, "sft": 0, "segments": 0, "panguml_files": 6},
  "error": null
}
```

| 字段 | 说明 |
|---|---|
| `decision` | 只能是 `pass`（通过）、`reject`（产物不合格）或 `error`（执行失败） |
| `outputs` | 可省略。省略时使用步骤类型定义里声明的路径。相对路径以代码根目录为基准 |
| `params` | 交给下游步骤的结构化参数，会出现在下游 input.json 的 `upstream` 里 |
| `metrics` | 本步统计，只用于展示 |
| `error` | 失败原因，`decision` 不是 pass 时填写 |

hive 的判定规则：

| 情况 | 结论 |
|---|---|
| 没写 result.json，退出码为 0 | pass，outputs 用声明值 |
| 没写 result.json，退出码非 0 | error（S008） |
| result.json 不是合法 JSON，或 decision 取值非法 | error（P001，立即停止，不重试） |
| 写了 pass，但退出码非 0 | 按 error 处理 |
| reject，且模板 `on_reject: stop`（缺省） | 样本失败（P003），后续步骤标为 skipped |
| reject，且 `on_reject: continue` | 继续执行下一步 |

## 三、reformat 步骤

reformat 需要三个输入，在模板里缺省都连到 rollout：

| 输入 | 来自 | 内容 |
|---|---|---|
| `task_root` | `rollout.task_root` | 代码根目录，含 `logs/` |
| `stats` | `rollout.stats` | `logs/traj_stats_result.json`，其中有主会话路径 |
| `proxy_logs` | `rollout.proxy_logs` | 本地网关记录，`logs_proxy/traj/data/*.jsonl` |

参数 `formats` 从 `roller`、`panguml` 中选择，缺省两者都导出。导出 `panguml` 依赖 roller 的产物，所以选了 panguml 时也会自动导出 roller。

进入 reformat 前，hive 会先生成网关汇总，再停掉本地网关 `llm_proxy_lite`，保证 `logs_proxy/traj/data` 已经写完。

结论判定：
- 至少产出 1 条 `trace_ACTF.json` 时为 pass；
- 有会话但全部转换失败为 reject；
- harness 不在支持导出的列表里，也是 reject；
- 脚本抛出异常为 error。

产物写在 `logs/roller/` 和 `logs/panguml/`，和以前内嵌导出时的位置相同，所以下游的浅层分析和导出功能不受影响。

### 跳过 rollout：用已有轨迹重跑 reformat（restore）

已经跑完 rollout 的实例，想换 reformat 代码或参数重新导出时，不需要重跑 agent。第一步换成 `restore`：

1. 流水线管理里新建模板，第 0 步的「步骤类型」选「导入已有轨迹（OBS）」，第 1 步加 reformat，然后发布。reformat 的输入缺省连到 `restore.*`。
2. 复制源实例，在新建任务页：
   - 「高级 → 代码仓」切到「流水线」，选这个模板（reformat 用哪份代码、哪个 input 版本在模板里配置）；
   - 「OBS配置 → 轨迹保存路径」填一个**新目录**；
   - 「OBS配置 → 源轨迹保存路径」填源实例的轨迹保存路径（可选字段，只在第一步为 restore 时使用）；
   - 「用户Config目录」保持和源实例相同。

   没选 restore 流水线却填了源轨迹保存路径时，建实例会报错。

每个样本的执行过程：
- 新建沙箱，解压代码；
- 从 `{源轨迹保存路径}/{config 文件名}/` 下载 `logs/`、`logs_proxy/`、各 agent workspace 和 harness 会话目录，放回原来的沙箱路径，所以 stats 里记录的会话路径直接可用；
- 删掉下载下来的旧 `logs/roller`、`logs/panguml`，再交给 reformat；
- 产物和下载的轨迹一起上传到新的轨迹保存路径，源目录不改动。

这一步不启动 harness，也不开本地网关，所以模型和 API key 都用不到。源轨迹保存路径不能和本实例的轨迹保存路径相同，否则建实例时报错。源目录下没有某个样本的 `logs/traj_stats_result.json` 时，这个样本记为 P002。

注意：轨迹上传不清理目标目录。源样本如果在同一个轨迹保存路径下重跑过，OBS 上会留着旧的会话文件，restore 会一起下载回来，reformat 产出的 ACTF 会比原来多。

### 多节点流水线任务：读取上游节点的结果

在「新建任务 → 流水线任务」里启动的模板，每个智能体节点是一个阶段（一个实例），各有自己的 harness 和结果路径。下游节点只跑上游通过的样本；配置了「导入上游结果」时，执行前 hive 把上游节点该样本的结果目录（`{上游结果路径}/{config 名}/`）下载到沙箱的 `_upstream/<节点ID>/`：

- input.json 的 `inputs.<节点ID>` 是 `kind: dir`，带 `local_path` 和 `obs_uri`；
- 第一个导入的目录同时放在环境变量 `HIVE_UPSTREAM_DIR`。

```python
import json, os
inp = json.load(open(os.environ["HIVE_STEP_INPUT"]))
up = inp["inputs"].get("node1", {}).get("local_path") or os.environ.get("HIVE_UPSTREAM_DIR")
```

下载为空记 P002，下载命令失败记 P004。失败后在流水线任务详情页点「续跑」：已全部通过的阶段跳过；样本内已通过并已上传的步骤也跳过，hive 先把该样本自己的轨迹下载回沙箱，再从失败的那一步接着跑。

## 四、产物在哪

整条步骤链结束后，hive 按原来的方式上传一次轨迹：

```
{traj_save_path}/{config_stem}/
├── logs/              包括 roller/、panguml/
├── logs_proxy/
├── ...                其它原有内容
└── _steps/
    ├── rollout/attempt-001/{input.json, result.json, extra_config.yaml?}
    └── reformat/attempt-001/{input.json, result.json, step.log, extra_config.yaml?}
```

实例输出目录下的 `steps.jsonl` 每个样本每步写一行，字段包括 `config_name`、`task_idx`、`step_id`、`decision`、`error_code`、`env_id`、`elapsed`。前序步骤失败时，后续步骤写一行 `skipped`。

实例详情的按步汇总接口 `GET /api/instances/{id}/steps` 读取这个文件。每个样本每步取最后一条记录，统计 pass / reject / error / skipped 数、通过率、错误码分布和平均耗时。

## 五、写一个新的步骤脚本

1. 读 `HIVE_STEP_INPUT` 指向的 input.json，从 `inputs.<名>.local_path` 取输入。
2. 把产物写在代码根目录的 `logs/` 下，这样会随轨迹一起上传。
3. 先写临时文件，再改名为 `HIVE_STEP_OUTPUT`，保证 hive 读到的是完整文件。
4. 退出码和 decision 要一致：pass 时退出码为 0。
5. 需要的配置项写在代码仓的 input.yaml 版本里，脚本从 `HIVE_EXTRA_CONFIG` 指向的文件读取（变量不存在时用缺省值）。

可参考 openclaw-task 仓库的 `scripts/step_reformat.py`。新增步骤类型时，还需要在平台 `api/services/pipeline_templates.py` 的 `STEP_TYPES` 里登记它的 inputs、outputs 和 params_schema。

## 六、相关错误码

| 码 | 含义 | 处理 |
|---|---|---|
| P001 | result.json 不合法 | 立即停止（fail_fast），属于脚本 bug |
| P002 | 必需的输入不存在 | 记为样本失败，通常是上游没有产出 |
| P003 | 步骤判为 reject | 记为样本失败 |
| P004 | restore 从 OBS 下载源轨迹失败 | 最多重试 3 次 |
