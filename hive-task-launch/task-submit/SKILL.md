---
name: task-submit
description: 提交 Hive 批跑材料包并创建实例：OBS 材料目录版本化上传（平台按路径缓存，新数据须新目录、旧目录不删）、创建前确认（关键取值汇总 + 可调整参数提示）、取值继承（invite_code/base_url/agents 模型/evaluator provider）、实例命名规范、harness 默认镜像解析、回读核验。当用户要求「上传材料包 / 创建或提交 Hive 实例」时使用。
---

# Hive 批跑 · 二 task 提交

> 平台：`http://115.120.48.151:8087/`；OBS 桶：`obs://s3-asset-b-hd-cce-aifm-nlp-exp/`。
> 脚本只依赖本 skill 目录内文件 + 平台 HTTP API + obsutil，**不读平台本地数据库**。
> 数据根为本 skill 目录的**上级目录**（用例目录，含 `待处理任务.xlsx`、`测试数据.rar`、`skills_library/`（技能库，按引用上传、无需暂存）、`task_configs/`、`test_profiles/`）；脚本自动定位数据根，可在任意目录执行。
> 前置：材料包已由生成流程产出（`task_configs/` 内平铺 `task-*.json`，`test_profiles/{task}/` 内含画像/评分/数据盘）。本 skill 完成上传 → 创建实例 → 启动前的全部环节；启动前校验规则由平台内置门禁强制执行（见第 6 节）。

## 1. 提交流程与实例处置

```text
① 登录拿 token → ② 构造提交体（默认值继承）并打印提交体与关键取值汇总
→ ③ 创建前确认（y 创建 / 其他中止并提示可调整参数；--yes 跳过，非交互环境必须 --yes）
→ ④ 材料包上传 OBS → ⑤ POST /api/instances → ⑥ 创建后核验 → ⑦（另行）启动
```

**创建前确认**：POST 之前脚本返回关键取值汇总——操作者、实例名/task_name、harness 及配置方案名(编号)/版本号(编号)、主模型、user_simulator/evaluator 模型、base_url、invite_code（掩码）、image 来源、上传清单（本地文件数）、任务数/并发、traj_save_path、max_ttl、skill_dir——并附可调整参数提示（`--model-id` / `--agents-model-id` / `--harness-config-id` 等），便于用户在真正创建实例前调整修改。

**创建与启动分离**：`POST /api/instances` 只写配置文件并入库，秒级返回，不下载 OBS、不拉沙箱；启动（见第 6 节）才触发准备阶段（下载材料、装配数据盘、拉起沙箱）。

**实例处置约定：已创建的实例不删除**。提交后发现配置有误时，先 stop 再重建：

```bash
curl -s -X POST http://115.120.48.151:8087/api/instances/{id}/stop \
  -H "Authorization: Bearer ${TOKEN}"
# created 状态同样可 stop；实例记录保留，便于追溯历史配置；之后重新执行提交创建新实例
```

## 2. 登录

```bash
curl -s -X POST http://115.120.48.151:8087/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"<用户名>","password":"<密码>"}'
# → {"access_token":"...","role":"operator"}   # operator 及以上角色才能创建实例
```

## 3. 材料包上传 OBS（版本化）

**OBS 目录版本化（重要——平台缓存机制）**：平台对 configs 路径有缓存——**路径一致时不会下载更新后的数据**。因此：
- 每次构造新材料，必须上传到**新的版本目录**：脚本缺省 `{用户名}/{用例目录}/{vYYMMDDHHMM}`（`--data-version` 指定或复用，`--obs-prefix` 整体覆盖）；
- **不得删除旧版本目录**：历史实例可能仍引用旧路径，且保留可追溯；
- 材料未变、仅 stop 后重建实例时，用 `--skip-upload --data-version <已有版本>` 复用已上传目录（路径必须与原实例一致；缺省 `--skip-upload` 会被拒绝——不指定版本时新实例将指向空目录，启动时平台门禁会因「用户Config目录下没有任何 task.json」直接拒绝启动）。

上传前自动配置 OBS 并验证目标桶可访问（当前目录存在 `./obsutil/obsutil` 时优先使用，否则使用 PATH 中的 `obsutil`）；任一命令失败则停止提交：

```bash
./obsutil/obsutil config -i=HPUAEGWMKUI3IZO3HKL0 -k=kuKJHgufvXcXNw7AFgRBFVsKsMCGD0pPFMSB12Tt -e=http://obs.cn-east-4.myhuaweicloud.com
./obsutil/obsutil ls -d obs://s3-asset-b-hd-cce-aifm-nlp-exp/
```

按**顶层条目**逐个 `cp`（obsutil 保留源目录名，远端层级与配置里的相对路径一致）：

```bash
obsutil cp task_configs  obs://s3-asset-b-hd-cce-aifm-nlp-exp/<桶内前缀> -r -f
obsutil cp test_profiles obs://s3-asset-b-hd-cce-aifm-nlp-exp/<桶内前缀> -r -f
obsutil cp skills_library/<技能> obs://s3-asset-b-hd-cce-aifm-nlp-exp/<桶内前缀>/<skill_dir>/<技能> -r -f   # 按 task.json 引用逐个上传（脚本自动探测，无本地暂存）
obsutil cp agents/<md>      obs://s3-asset-b-hd-cce-aifm-nlp-exp/<桶内前缀>/<agent_dir>/  -f   # 行为约束 md：按 task.json 引用逐个上传
```

- 上传后核对远端文件数与本地一致（`obsutil ls -s <前缀>/task_configs/` 的 `File number:`；`test_profiles/`、`<skill_dir>`、`<agent_dir>` 同理）。
- **路径规则**：提交体里的 OBS 路径一律为桶内相对路径，不带 `obs://` 与桶名（携带桶前缀会被启动前门禁的路径校验拒绝）；`user_profile_dir` 必须是 `user_dir.path` 的**父级**——平台按 `user_profile_dir + '/' + user_dir.path` 拼出环境包绝对路径（`agents[].md`、评分材料引用 `rubrics_ref`/`scoring_ref` 同理，均相对该环境包目录解引用）。

## 4. 提交体字段与默认值

**优先级总纲：用户主动提供 > 该用户最近一次创建的实例 > 默认值。**
「最近一次创建的实例」取 `GET /api/instances` 中该用户 `created_at` 最新的一条（不区分 harness、不区分状态），模型等字段经 `GET /api/instances/{id}/create-params` 读取。

| 字段 | 取值规则 |
|---|---|
| `name` | 实例名称：用户（`--name`）> `{业务类别}_{harness}_{任务名}_{YYMMDD}_{HHMM}`。业务类别经 `--category` 提供（`生学\|办公行业\|PPT\|小艺claw\|记忆\|多模态\|管线测试`，未提供 `--name` 时必填，缺失时显式提示可选项）；任务名段 `--task-label`（默认用例目录名）；时间取**创建时刻**，每次失败 stop 后重建自动刷新 |
| `invite_code` | 用户提供 > 最近实例；**无默认值**——两者都没有时中止，逐项显式提示需提供的参数 |
| `model_base_url` | 同上；**无默认值**——用户不提供且无最近实例时中止 |
| `model_id` | 用户提供 > 最近实例 |
| `agents[].model`（user_simulator / evaluator） | 用户（`--agents-model-id`）> 最近实例 user_simulator 的模型 > 最近实例主模型 > 主模型兜底；user_simulator/evaluator 的模型可与主模型不同 |
| `agents[].provider`（evaluator） | **启用 evaluator 时必填，无默认值**：用户（`--evaluator-provider`）> 最近实例 evaluator 的 provider；两者皆无时中止并**显式提示**（平台约定取值 `local-evaluator`）。user_simulator 的 provider 保持空——运行时的用户模拟配置（`user_proxy_model.json`）中 user_simulator 条目**不允许出现 `provider` 字段**，携带即被启动前门禁拒绝 |
| `skill_dir` | task.json 引用技能（`input_dir.skill_dir` / `agents[].skills` 非空，脚本自动探测）→ `{桶内前缀}/{input_dir.skill_dir}`；被引用技能从技能库 `skills_library/` 逐个上传到该 OBS 目录（无本地暂存；技能库中缺失被引用技能时中止并显式提示）；未引用留空 |
| `agent_dir` | task.json 引用行为约束 md（`input_dir.agent_dir` / `agents[].config` 非空，脚本自动探测）→ `{桶内前缀}/{input_dir.agent_dir}`；被引用 md 从数据根 `agents/` 目录逐个上传（源目录缺失被引用文件时中止并显式提示）；未引用留空 |
| `image_name` | 用户主动提供 > **harness 默认镜像**：`GET /api/images`，取 `defaults` 字段含该 harness 的镜像的 `address`（平台已实现该标记，如 `openclaw-tui → openclaw:26.10.6-20261102`）；**不继承最近实例**——上一实例的镜像可能不匹配本批 harness；未标记默认时不传，由平台处理 |
| `harness_config_id` / `harness_config_version_id` | 用户指定 > **默认方案的最新已发布版本**：`GET /api/harness-configs` 取 `is_default=1` 且 harness 匹配的方案，再 `GET /api/harness-configs/{id}/versions` 取 `status=published` 的最大版本 id |
| `code_repo_id` | 用户指定 > openclaw-task/main（259） |
| `model_api_key` | 留空 + 填了 `invite_code` → 创建时平台自动申请（key 名 `{username}_{task_name}`）；`agents[].invite_code` 同理，为每个 agent（user_simulator / evaluator）各申请一把 |
| `queue_id` | `null`（不继承模板队列，避免进别人的队列） |
| `concurrent_num` | = 本批 `task.json` 数量（每任务一个沙箱；可按资源下调） |
| `traj_save_path` | `{harness}_trajs/{标识}`，**无尾斜杠** |
| `max_ttl_second` | 36000 |
| `suffix_api_keys` / `proxy_enable` | 最近实例 > `true` |

其余固定项：`user_config_dir` / `user_profile_dir` 指向第 3 节上传的两个目录；task.json 未引用技能与 `AGENT.md` 时 `skill_dir` / `agent_dir` 留空；`start_index=0`、`total_num=0`（全量）；`sandbox_config_id=0`。

## 5. 提交体模板

```jsonc
{
  "name": "<业务类别>_<harness>_<任务名>_<YYMMDD>_<HHMM>",  // 见第 4 节 name 行
  "task_name": "<短标识>",                 // ≤30 字符、无空格与斜杠，进实例 ID 与沙箱前缀
  "skill_dir": "<桶内前缀>/<input_dir.skill_dir>",  // task.json 引用技能时填，否则 ""
  "default_skills": "",
  "agent_dir": "<桶内前缀>/<input_dir.agent_dir>",  // task.json 引用 agent md 时填，否则 ""
  "user_config_dir": "<桶内前缀>/task_configs",
  "user_profile_dir": "<桶内前缀>/test_profiles",
  "concurrent_num": <任务数>,
  "image_name": "<镜像 address>",       // 用户 > harness 默认镜像（defaults 标记）；无来源不传
  "traj_save_path": "<harness>_trajs/<标识>",
  "start_index": 0, "total_num": 0, "max_ttl_second": 36000,
  "model_api_key": "",
  "model_base_url": "<base_url>",           // 必有来源：用户提供或最近实例
  "model_id": "<model_id>",
  "model_api_type": "openai-completions",
  "suffix_api_keys": true, "proxy_enable": true,
  "user_proxy_model_name": "", "user_proxy_api_key": "", "user_proxy_base_url": "",
  "agents": [
    {
      "name": "user_simulator",              // 模拟用户模型：依据 agent 回复生成追问
      "model": "<agents_model>",           // 取值优先级见第 4 节，可与主模型不同
      "provider": "",                      // 必须为空：运行时该条目不允许 provider 字段
      "base_url": "<base_url>",
      "api_key": "",                       // 留空，平台按 invite_code 自动申请
      "api": "openai-completions",
      "invite_code": "<invite_code>"       // 必有来源：用户提供或最近实例
    },
    {                                      // queries[].evaluate 存在时追加（脚本自动探测）
      "name": "evaluator",                 // 评估模型：按评分项逐项打分
      "model": "<agents_model>",
      "provider": "local-evaluator",       // 必填：缺失时启动前门禁拒绝；--evaluator-provider 提供
      "base_url": "<base_url>",
      "api_key": "",
      "api": "openai-completions",
      "invite_code": "<invite_code>"
    }
  ],
  "harness_type": "<harness>",
  "code_repo_id": 259,
  "invite_code": "<invite_code>",
  "harness_config_id": <默认方案 id>,
  "harness_config_version_id": <默认方案最新已发布版本 id>,
  "sandbox_config_id": 0,
  "copy_complete_from": null,
  "queue_id": null
}
```

## 6. 创建后核验与启动

用 `GET /api/instances/{id}/create-params` 回读核对：

| 核对点 | 期望 |
|---|---|
| OBS 五路径（skill/agent/user_config/user_profile/traj） | 与提交体一致、无桶名前缀（`skill_dir` 与 `agent_dir` 均核对） |
| 模型注入（`openclaw.json` 等 harness 配置文件） | `base_url`（平台统一补 `/v1`）、模型 id 正确 |
| `user_proxy_model.json` 的 `user_simulator` | 带新申请的 key、**无 `provider` 字段**（运行时强制：该条目不允许 provider） |
| `user_proxy_model.json` 的 `evaluator` | 带新申请的 key、**含非空 `provider` 字段**（运行时强制，如 `local-evaluator`） |

已知无害项：创建时实例 `config.yaml` 的 `task.task_input_path` 是 harness 模板残留值（指向历史实例目录），启动准备阶段会自动重写，无需手工处理。

**启动前门禁**：`POST /api/instances/{id}/start` 触发准备阶段（下载 `user_config_dir` 下全部 `*.json`，每文件一个任务，按 `start_index`/`total_num` 切片、`concurrent_num` 并发；装配数据盘；拉起沙箱），**拉起沙箱之前平台会强制执行启动前门禁**——材料包结构（任务存在性 / 顶层字段 / agent 声明与技能 / queries / 评分引用 / user_dir 画像与数据盘）与运行配置（三类模型实打可达性 / 工具凭证连通性 / harness 版本 / 路径形态 / TTL / Windows 沙箱规格）逐点校验，任一 gate 失败即置 `failed`、停止启动，校验点详情写入实例 `main.log`。提交后可先手工预检（见第 7 节末）。

```bash
curl -s -X POST http://115.120.48.151:8087/api/instances/{id}/start \
  -H "Authorization: Bearer ${TOKEN}"
```

## 7. 脚本用法

```bash
python3 -I scripts/submit_instance.py --user <用户名> --password <密码> \
  [--harness openclaw|openclaw-tui|taichu] \
  [--dry-run]          # 只登录+解析取值+打印提交体，不上传不创建不确认
  [--yes]              # 跳过创建前确认（非交互环境必须，否则中止）
  [--skip-upload]      # 材料已在 OBS 时跳过上传（须配合 --data-version / --obs-prefix）
  [--start]            # 创建成功后立即启动
  [--skill-library <技能库目录>]            # 默认 {数据根}/skills_library，按引用上传
  [--agent-dir <agent md 源目录>]           # 默认 {数据根}/agents，按引用上传
  [--data-version <版本目录名>]            # OBS 版本目录（平台按路径缓存，见第 3 节）
  # 逐项覆盖：--category --task-label --model-id --agents-model-id
  #           --evaluator-provider --base-url --image --invite-code --code-repo-id
  #           --harness-config-id --harness-config-version-id --concurrent
  #           --traj --name --task-name --obs-prefix --bucket --platform
```

**必填项显式提示**：`invite_code` / `base_url` / `evaluator provider`（启用 evaluator 时）均无默认值——用户未提供且无可继承的最近实例时，脚本在创建前**逐项列出「缺什么、用哪个参数提供」**后中止；平台约定的 evaluator provider 取值为 `local-evaluator`。同理：实例名称的业务类别（`--category`）与被引用技能在技能库中的存在性也会在创建前显式校验。

脚本自动完成第 1–6 节全流程：登录 → 构造提交体并打印 → **创建前确认**（y 创建 / 其他中止；`--yes` 跳过，非交互环境必须 `--yes`）→ obsutil 上传并核对（**上传到新的版本目录**；技能按 task.json 引用从技能库逐个上传；平台按 OBS 路径缓存，同路径更新不会生效，旧版本目录不删除）→ 按第 4 节优先级构造取值（无来源必填项直接报错并逐项提示；`image_name` 取 harness 默认镜像、不继承最近实例）→ 创建实例 → 回读核验。默认材料目录 `{用户名}/{本目录名}/{vYYMMDDHHMM}`。

提交前预检：`python3 -I task-validate/scripts/validate_tasks.py`（本地材料包口径）；提交后对实例的手工校验：`python3 -I task-validate/scripts/prestart_gate.py --instance-id <实例ID> --db-path <openclaw-hive>/platform/platform.db`（与启动强制门禁同一套代码）。
