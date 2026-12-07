---
name: submit-task
description: 通过平台对外 API（/openapi/v1/tasks，AK 鉴权）提交一个 Hive 任务。用户说「提交任务」「建个任务跑一下」「submit task」时使用。会先带用户查测试集/Harness 配置/沙箱配置等参数，再组装请求。不负责启动实例。
---

# 提交 Hive 任务

用平台对外 API 创建一个任务实例（等价于前端「新建任务」页），然后回报实例 id 与状态。

面向没建过任务的人：**不要**上来就让对方填参数。先按下面「第 2 步」把候选项查出来给他选，
他只需要认得出「我要跑哪个测试集、用哪个 Harness」，id 这类东西由你去查。

## 第 0 步：凭据

从环境变量读，**不要**写进任何文件、不要回显、不要记进 memory：

- `HIVE_API_BASE` — 平台地址，如 `http://115.120.48.151:8087/`
- `HIVE_API_KEY` — 对外 API Key，形如 `hk_...`

缺任一个就停下来，告诉用户：**登录平台 → 右上角用户名旁的「API Key」→ 生成**，
明文只显示一次，复制后设进环境变量。每人只有一把；重新生成会让旧的立刻失效。
不要改用用户名密码登录换 token —— 那条路无法单独吊销、权限过粗，正是这套 AK 要取代的。

AK 不要出现在命令行参数里（`ps` 对同机其他用户可见）。统一用 curl 配置文件从 stdin 读。
把它包一层便于复用：

```bash
hive() {  # 用法: hive <curl 参数...>
  printf 'header = "X-API-Key: %s"\n' "$HIVE_API_KEY" | curl -sS -K - "$@"
}
```

## 第 1 步：弄清他要跑什么

至少要问出两件事，其余都能给默认值：

1. **跑哪个测试集**（题目从哪来）
2. **用哪个 Harness + 哪个模型**

## 第 2 步：查候选项，给用户选

对外 API 只有「提交」和「查状态」两个接口，**查候选项要用登录态的 `/api/*`**。
所以这一步有两种做法，按现场情况选：

- 用户能打开平台页面 → 让他在页面上看（「测试集登记」「Harness 配置」「沙箱配置」几个菜单），
  把名字告诉你，你再问他对应的 id；
- 用户给了 JWT（`$HIVE_JWT`）→ 你直接查。下面的命令都属于这种情况：

```bash
auth() { curl -sS -H "Authorization: Bearer $HIVE_JWT" "$@"; }
```

### 2.1 测试集（决定题目和那几个 OBS 目录）

```bash
auth "$HIVE_API_BASE/api/registrations" | python3 -c '
import json,sys
for r in json.load(sys.stdin):
    print(r["id"], r["task_name"], r["data_total"], "条", r["task_path_obs"])'
```

选定一条登记后，把它的字段抄进请求体 —— 这是最容易漏的一步，
前端页面是自动带出来的，走 API 必须自己填：

| 登记字段 | → 请求体字段 | 说明 |
|---|---|---|
| `task_path_obs` | `user_config_dir` | **必填**，题目配置目录；没有它任务跑不起来 |
| `skill_dir_obs` | `skill_dir` | 可选 |
| `agent_dir_obs` | `agent_dir` | 可选 |
| `user_folder_obs` | `user_profile_dir` | 可选 |
| `default_skills` | `default_skills` | 可选，逗号分隔 |
| `data_total` | （参考）`total_num` | 留 0 = 跑全量；想小样本冒烟就填个小数字如 5 |

这些路径填的是**不带桶名**的相对路径（如 `task_data/260520/web_configs`）。
登记里存的若带 `obs://桶名/` 前缀，要去掉。

**例外：`skill_dir` 支持沙箱本地绝对路径**（如 `/home/ma-user/skills_library`，
Windows 沙箱用盘符开头如 `C:\skills_library`）。此时技能不从 OBS 下载，
hive 直接在沙箱内复制该路径下的技能；填了这种路径就**不要**剥首斜杠、
也不上传 OBS，原样填进请求体即可（其余四个路径字段仍必须是桶内相对路径）。

#### 自己上传材料包时：使用新的 OBS 版本目录

如果题目不是现成登记，而是本地 `task_configs/`、`test_profiles/`、`agents/` 和技能目录，
先确认已按任务生成规范制作材料，再上传。本技能不生成或修改 task.json。

**同一路径上的材料更新不保证被重新下载**：平台按 OBS 路径缓存材料。每次修改材料都上传到新的版本目录，例如 `<用户名>/<用例名>/vYYMMDDHHMM/`；不要删除旧目录，历史实例仍在引用它。

先验证 OBS 凭证与桶可访问；失败就停止，不上传、不创建：

```bash
obsutil ls -d obs://s3-asset-b-hd-cce-aifm-nlp-exp
```

OBS 的 AK/SK 由用户自己通过 `obsutil config` 配置，不写进脚本、请求体或回复。
然后逐个上传顶层目录，保留目录名：

```bash
obsutil cp task_configs  "obs://<bucket>/<版本前缀>/" -r -f
obsutil cp test_profiles "obs://<bucket>/<版本前缀>/" -r -f
# 仅上传 task.json 实际引用的技能和行为约束 md；无引用就不传。
obsutil cp "skills_library/<技能>" \
  "obs://<bucket>/<版本前缀>/<input_dir.skill_dir>/<技能>" -r -f
obsutil cp "agents/<文件.md>" \
  "obs://<bucket>/<版本前缀>/<input_dir.agent_dir>/" -f
```

上传后用 `obsutil ls -s` 核对各目录的文件数。请求体这样映射：

| 本地/任务材料 | 请求体字段 | 取值 |
|---|---|---|
| `task_configs/` | `user_config_dir` | `<版本前缀>/task_configs` |
| `test_profiles/` | `user_profile_dir` | `<版本前缀>/test_profiles` |
| 被引用技能 | `skill_dir` | `<版本前缀>/<input_dir.skill_dir>`；无引用留空 |
| 被引用行为约束 md | `agent_dir` | `<版本前缀>/<input_dir.agent_dir>`；无引用留空 |

`input_dir.skill_dir` / `input_dir.agent_dir` 是配置内的末级目录名；不要把它们和完整 OBS 前缀
混为一谈。`user_profile_dir` 是任务中 `user_dir.path` 的父级；画像、MAP、rubrics/scoring 引用
必须能在最终拼出的环境包中找到。所有请求体路径都不带 `obs://` 和桶名。

### 2.2 Harness 配置版本

`harness_config_version_id` 指向某个方案下**已发布**的版本，不是方案 id。

**取值优先级**（用户显式指定 > 平台默认方案）：

1. 用户给了 `harness_config_version_id` → 直接用，必须是已发布版本。
2. 用户给了 `harness_config_id` → 取该方案最新的已发布版本。
3. 都没给 → 取该 `harness_type` 下 `is_default=1` 的方案，再取该方案最新的已发布版本。

```bash
auth "$HIVE_API_BASE/api/harness-configs" | python3 -c '
import json,sys
for c in json.load(sys.stdin): print(c["id"], c["harness_type"], c["name"], "is_default=" + str(c.get("is_default")))'
# 再按方案 id 查它的版本
auth "$HIVE_API_BASE/api/harness-configs/<config_id>/versions" | python3 -c '
import json,sys
for v in json.load(sys.stdin): print(v["id"], v["version"], v.get("status"))'
```

取 `status` 为已发布的那个版本的 `id`。`harness_type` 要和方案一致（如 `openclaw`、`claude-code`、
`hermes`、`codex`、`opencode`、`pi`、`taichu`）。只传 `harness_config_id` 也行，
后端会取该方案最新的已发布版本。两个都不传时，按上面优先级 3 主动查 `is_default=1` 的方案。

### 2.3 沙箱配置与镜像

```bash
auth "$HIVE_API_BASE/api/sandbox-configs?enabled_only=true" | python3 -c '
import json,sys
for s in json.load(sys.stdin): print(s["id"], s["sandbox_type"], s["name"])'

auth "$HIVE_API_BASE/api/images?harness_type=openclaw" | python3 -c '
import json,sys
for i in json.load(sys.stdin): print(i.get("name"), i.get("address"), "defaults=" + ",".join(i.get("defaults") or []))'
```

**取值优先级**：

- `sandbox_config_id`：用户指定 > 模板默认。
- `image_name`：用户指定 > 该 `harness_type` 在 `image_harness_map` 里 `is_default=1` 的镜像。
  上面查询返回的 `defaults` 数组列出了该镜像作为哪些 harness 的默认。
  填**完整地址**（短名后端会尝试反查，但别指望）。该 harness 没设默认镜像时留空走模板。

**code_repo_id**：用户指定 > 按名字 `openclaw-task/main` 反查

```bash
auth "$HIVE_API_BASE/api/code-repos" | python3 -c '
import json,sys
for r in json.load(sys.stdin): print(r["id"], r["name"])'
# 取 name == "openclaw-task/main" 那行的 id 填进 code_repo_id
```

### 2.4 队列（可选）

```bash
auth "$HIVE_API_BASE/api/queues" | python3 -c '
import json,sys
for q in json.load(sys.stdin): print(q["id"], q["name"], q.get("max_concurrent"))'
```

填 `queue_id` 则任务排进该队列等调度；不填就只是建出来，要人工启动。

## 第 3 步：模型参数

四个字段一组，缺一不可（除非走 `invite_code`）：

| 字段 | 说明 |
|---|---|
| `model_base_url` | 网关地址，如 `http://192.168.30.95:8084`。后端按 harness 自动补/去 `/v1`，填裸地址即可 |
| `model_id` | 模型名 |
| `model_api_key` | 模型 key |
| `model_api_type` | `anthropic-messages` 或 `openai-completions`，照网关的协议填 |

两个容易踩的开关：

- `suffix_api_keys` 默认 `true`，会给模型 key 追加 `_<沙箱标识>` 后缀。
  **用第三方模型（非自建网关）必须显式设成 `false`**，否则 key 被改坏、全部请求 401。
- `invite_code`：填了它且 `model_api_key` 留空时，后端会在创建瞬间向上游网关**换一把模型 key**。
  这和本技能用的平台 AK 完全是两回事（一个是模型凭据，一个是提交凭据），别混。

### 3.1 模拟用户与独立 evaluator

先看任务 `queries[].use_simulator` 和 `queries[].evaluate`，不要一律追加这两个 agent。
请求体的 `agents[]` 只填实际启用的角色，并在创建前向用户确认各角色模型：

- `user_simulator`：`model`、`base_url`、`api`、`invite_code`；`provider` 留空。任务若引用
  `simulator_config`，还必须有对应运行时配置文件，不能只加 agent。
- `evaluator`：除上述模型字段外，还需要非空 `provider`（平台约定 `local-evaluator`），以及任务
  `evaluate` 块指向的评分材料。只声明 evaluator 而任务没有 `evaluate`，不会触发评估。


沙箱环境变量（如任务镜像所需的可选工具开关）按已选沙箱/Harness 配置的实际支持方式传入；
不要把密钥塞进 task.json 或本技能的提交示例。

其余常用项：`concurrent_num`（任务数量少于100=任务数量，大于100默认设置100）、`start_index`（默认 0）、
`max_ttl_second`（沙箱存活秒数，默认也是上限 36000；主程序超时 = 它 −600s，单条 query 超时 = −1200s）。

## 第 4 步：组装、确认并提交

### 4.1 实例名 `name`

取值优先级：

1. 用户通过 `--name` / 对话中显式给出 → 直接用。
2. 未给 → 按格式 `{业务类别}_{harness}_{task_name}_{YYMMDD}_{HHMM}` 自动拼接。

业务类别从 `--category` / 用户对话取，枚举建议：生学、办公行业、PPT、小艺claw、记忆、多模态；
用户未提供时回退为 `管线测试`。接受任意字符串，不强制枚举。

```bash
# 示例：category=PPT harness=openclaw task_name=pb_000020_q1 在 2026-12-07 14:35 拼接
name="PPT_openclaw_pb_000020_q1_$(date +%y%m%d_%H%M)"
# => PPT_openclaw_pb_000020_q1_261207_1435
```

### 4.2 组装请求体

写进临时 JSON 文件再 `-d @file`，不要把含 key 的值拼进命令行。以下仅演示字段形态，
不要把示例中的 ID、地址或模型名直接用于生产：

```bash
cat > /tmp/task.json <<'EOF'
{
  "name": "web 冒烟-1202",
  "task_name": "web-smoke-1202",
  "harness_type": "openclaw",
  "harness_config_version_id": 12,
  "sandbox_config_id": 3,
  "user_config_dir": "task_data/260520/web_configs",
  "total_num": 5,
  "concurrent_num": 20,
  "model_base_url": "http://192.168.30.95:8084",
  "model_id": "your-model",
  "model_api_key": "sk-...",
  "model_api_type": "anthropic-messages",
  "suffix_api_keys": false
}
EOF

# POST 之前把脱敏摘要交给用户确认：实例名、测试集/版本前缀、harness 及已发布版本、
# 沙箱/镜像来源、主模型与各 agent 模型、任务数/并发/TTL、五条 OBS 路径、队列/是否启动。
# 没有得到明确确认就停止；非交互环境不能把超时当成 yes。
hive -H 'Content-Type: application/json' \
  -X POST "$HIVE_API_BASE/openapi/v1/tasks" -d @/tmp/task.json
```

**必填只有三个**：`name`、`task_name`、`user_config_dir`。
`task_name` 会进实例 id 和 OBS 路径，用字母数字和连字符，别用中文和空格。

提交后清掉临时文件（里面有模型 key）：`rm -f /tmp/task.json`。

**缺了参数就问用户，不要替他猜。** 

## 第 5 步：回报

```bash
hive "$HIVE_API_BASE/openapi/v1/tasks/<instance_id>"
```

告诉用户：实例 id、`status`、total/completed/failed，以及 `created_by`
（会是 key 绑定的那个用户 —— 这正是用 AK 而不是共享密码的意义）。

状态查询只返回进度，**不是配置回读**，也不会返回模型密钥。要核验实际注入的五条 OBS 路径、
Harness 配置和模型/agent 配置，需要用户额外提供登录态，用 `/api/instances/{id}/create-params`
和实例配置文件核对；回显敏感字段时必须脱敏。AK 没有启动权限：需要立即运行时，提交前说明由
队列调度，或请有权限的用户在页面启动。

创建后发现参数错了：保留实例作追溯，请有权限的用户先停止，再修正后创建新实例；不要试图
覆盖正在使用的 OBS 材料目录。创建时的 harness 模板残留路径若在启动准备阶段被平台自动重写，
不要手工改运行目录；是否残留以当次回读为准。

常见错误码：

| 码 | 含义 | 怎么办 |
|---|---|---|
| 401 | 缺 `X-API-Key`，或 key 无效/已吊销/已过期 | 右上角重新生成一把；注意重新生成会吊销旧的 |
| 403 | 这把 key 没有 `task:create` / `task:read` | 自助签发的 key 两个权限都有，出现这个说明 key 来源不对 |
| 400 | 字段不合法，或引用的沙箱配置/队列不存在 | 回到第 2 步核对 id |
| 404 | 查询的 instance_id 不存在 | 核对提交响应里的 id |

## 边界

- **只创建，不启动。** 新实例落在 `created` 状态，拉起由平台页面或队列调度做。
  对外 API 没有开启动/停止/删除接口，不要去找。
- 批量实验（多 Harness × 多模型的矩阵）不在对外 API 范围内，走前端「批量实验」页。
- 提交完就结束，不要自己循环轮询到完成，除非用户明确要求。
