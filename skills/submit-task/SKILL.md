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

- `HIVE_API_BASE` — 平台地址，如 `http://127.0.0.1:8087`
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

### 2.2 Harness 配置版本

`harness_config_version_id` 指向某个方案下**已发布**的版本，不是方案 id：

```bash
auth "$HIVE_API_BASE/api/harness-configs" | python3 -c '
import json,sys
for c in json.load(sys.stdin): print(c["id"], c["harness_type"], c["name"])'
# 再按方案 id 查它的版本
auth "$HIVE_API_BASE/api/harness-configs/<config_id>/versions" | python3 -c '
import json,sys
for v in json.load(sys.stdin): print(v["id"], v["version"], v.get("status"))'
```

取 `status` 为已发布的那个版本的 `id`。`harness_type` 要和方案一致（如 `openclaw`、`claude-code`、
`hermes`、`codex`、`opencode`、`pi`、`taichu`）。只传 `harness_config_id` 也行，
后端会取该方案最新的已发布版本。

### 2.3 沙箱配置与镜像

```bash
auth "$HIVE_API_BASE/api/sandbox-configs?enabled_only=true" | python3 -c '
import json,sys
for s in json.load(sys.stdin): print(s["id"], s["sandbox_type"], s["name"])'

auth "$HIVE_API_BASE/api/images?harness_type=openclaw" | python3 -c '
import json,sys
for i in json.load(sys.stdin): print(i.get("name"), i.get("address"))'
```

`sandbox_config_id` 不填会沿用模板默认；`image_name` 填**完整地址**（短名后端会尝试反查，
但别指望）。不确定就不填，让它走默认。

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

其余常用项：`concurrent_num`（默认 100）、`start_index`（默认 0）、
`max_ttl_second`（沙箱存活秒数，默认也是上限 36000；主程序超时 = 它 −600s，单条 query 超时 = −1200s）。

## 第 4 步：组装并提交

写进临时 JSON 文件再 `-d @file`，不要把含 key 的值拼进命令行：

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

hive -H 'Content-Type: application/json' \
  -X POST "$HIVE_API_BASE/openapi/v1/tasks" -d @/tmp/task.json
```

**必填只有三个**：`name`、`task_name`、`user_config_dir`。
`task_name` 会进实例 id 和 OBS 路径，用字母数字和连字符，别用中文和空格。

提交后清掉临时文件（里面有模型 key）：`rm -f /tmp/task.json`。

**缺了参数就问用户，不要替他猜。**尤其 `harness_config_version_id` 与 `sandbox_config_id` ——
填错会建出一个跑不起来的实例，而实例建完就占了编号，删不回。

## 第 5 步：回报

```bash
hive "$HIVE_API_BASE/openapi/v1/tasks/<instance_id>"
```

告诉用户：实例 id、`status`、total/completed/failed，以及 `created_by`
（会是 key 绑定的那个用户 —— 这正是用 AK 而不是共享密码的意义）。

常见错误码：

| 码 | 含义 | 怎么办 |
|---|---|---|
| 401 | 缺 `X-API-Key`，或 key 无效/已吊销/已过期 | 右上角重新生成一把；注意重新生成会吊销旧的 |
| 403 | 这把 key 没有 `task:create` / `task:read` | 自助签发的 key 两个权限都有，出现这个说明 key 来源不对 |
| 400 | 字段不合法，或引用的沙箱配置/队列不存在 | 回到第 2 步核对 id |
| 404 | 查询的 instance_id 不存在 | 核对提交响应里的 id |

## 边界

- **只创建，不启动。**新实例落在 `created` 状态，拉起由平台页面或队列调度做。
  对外 API 没有开启动/停止/删除接口，不要去找。
- 批量实验（多 Harness × 多模型的矩阵）不在对外 API 范围内，走前端「批量实验」页。
- 提交完就结束，不要自己循环轮询到完成，除非用户明确要求。
