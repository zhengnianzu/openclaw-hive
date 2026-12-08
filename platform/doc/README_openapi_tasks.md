# 对外任务提交 API（AK 鉴权）

外部系统 / CI 脚本提交任务的标准入口。接口挂在 `/openapi/v1` 下，用 **入库的 API Key**
（`X-API-Key` 头）鉴权，不涉及用户登录态。

## 为什么不用「用户名密码换 token」

那条路能跑通（`POST /api/auth/login` 拿 JWT 再调 `POST /api/instances`），但不适合长期用：

1. 密码是人的主凭据，进了脚本就无法单独吊销——作废只能改密码，会同时打断本人所有会话。
2. 改密码**不会**让已签发的 token 失效（JWT 只装 `sub`+`exp`，无 jti），泄漏的 token 最长可用 24h 且无法主动吊销。
3. 权限过粗：拿到的是完整身份，页面能做什么它就能做什么（删除实例、改全局配置）；admin 的密码还能建号、改角色、重置他人密码。
4. 无法归因：`created_by` 只记人名，分不清是本人点的还是哪个脚本提交的。

AK 解决的正是这四条：绑定用户、带 scope、可单独吊销与过期、每次调用可追溯到具体哪把 key。

## 两套 AK，别混用

| | `PUBLIC_API_KEYS`（.env 固定串） | `openapi_keys` 表 |
|---|---|---|
| 用于 | `/openapi/v1/task-output-path`、`/list_key_tasks`（只读查询） | `/openapi/v1/tasks`（提交、查状态）及候选查询 |
| 存储 | .env 明文，逗号分隔多个 | 库里只存 sha256，明文签发时返回一次 |
| 主体 | 无 | 绑定 `owner_username` |
| 吊销 | 改 .env + 重启，影响全部调用方 | 单把置 `is_active=0`，立即生效 |

老调用方的固定 AK 行为完全不变，也开不了下面这些接口。

另注：`POST /api/generate-api-key` 是向上游网关申请**模型** key 的旧入口，与平台鉴权无关，别按名字认亲。

## 拿到自己的 key（自助，每人一把）

界面入口：登录平台 → **右上角用户名旁的「API Key」** → 生成。
明文只显示一次，复制后设进脚本的环境变量；管理员不代发。

对应接口（都是登录态，不需要 admin）：

```bash
curl -sS -X POST "$BASE/api/openapi-keys/me" -H "Authorization: Bearer $JWT"
```

- `GET /api/openapi-keys/me` 查看自己那把的元信息（没有则 `{"exists": false}`），拿不回明文。
- `POST /api/openapi-keys/me` 生成；已有有效的则**吊旧发新**，响应带 `replaced: true`，
  用旧 key 的脚本会立刻开始收 401。
- `DELETE /api/openapi-keys/me` 吊销自己那把。

自助签发的 scope 固定为 `task:create,task:read`（SELF_SCOPES）、不设过期。
「每人只有一把有效 key」由局部唯一索引 `idx_openapi_keys_owner_active`（`WHERE is_active = 1`）
在库层兜底，并发点两次「重新生成」会得到 409 而不是两把并存；已吊销的行保留做审计。
启动、停止、删除不对外开放，仍由页面 operator 操作。

管理员另有 `GET /api/openapi-keys`（只读全量，含已吊销的），用于排查「这个实例是谁的 key 建的」。

## 提交任务

```
POST /openapi/v1/tasks        scope: task:create
```

请求体就是 `InstanceCreate`（`api/models/instance.py`），与前端「新建任务」完全一致。
必填 `name`、`task_name`；常用 `harness_config_version_id`、`sandbox_config_id`、`model_*`、
`concurrent_num`、`total_num`、`max_ttl_second`。

```bash
printf 'header = "X-API-Key: %s"\n' "$HIVE_API_KEY" | curl -sS -K - \
  -H 'Content-Type: application/json' \
  -X POST "$BASE/openapi/v1/tasks" -d @task.json
```

（用 `-K -` 从 stdin 读 header，而不是把 key 写进命令行——`ps` 对同机其他用户可见。）

`created_by` 取 key 绑定的 `owner_username`，**请求体里的任何身份字段都不被信任**；
同时后端会记一行日志：实例 id + owner + key 名 + 前缀。

**只创建，不启动。**实例落在 `created` 状态，拉起仍由平台页面或队列做。

## 候选查询（提交前选参数）

```
GET /openapi/v1/registrations                       scope: task:read
GET /openapi/v1/harness-configs[?harness_type=]
GET /openapi/v1/harness-configs/{config_id}/versions
GET /openapi/v1/sandbox-configs[?sandbox_type=&enabled_only=]
GET /openapi/v1/images[?harness_type=&os=]
GET /openapi/v1/code-repos[?tag=&version=]
GET /openapi/v1/queues
```

逐个镜像登录态 `/api/*` 的只读列表，实现直接复用对应路由函数，可见口径与 owner 登录时
一致：`registrations` 的 `api_key`、`sandbox-configs` 的 `controlplane_api_key` 等敏感字段
仍按 owner 的角色脱敏（`_mask_api_key` / `_can_see_secrets`），AK 这条路不做任何放宽。

## 查询状态 / 任务列表

```
GET /openapi/v1/tasks                 scope: task:read   —— 自己（key 绑定用户）创建的全部任务，倒序
GET /openapi/v1/tasks/{instance_id}   scope: task:read   —— 单个任务进度
```

返回 `status` / `total_tasks` / `completed_tasks` / `failed_tasks` / `error_summary` /
`created_by` / 时间戳。不回 `config_snapshot` 与 `create_params`——那两列里有模型 key 原文。

## 错误码

| 码 | 含义 |
|---|---|
| 401 | 缺 `X-API-Key`；或 key 无效 / 已吊销 / 已过期（统一文案，不区分，避免被用来探测 key 是否存在） |
| 403 | 这把 key 没有所需 scope |
| 400 | 请求体不合法，或引用的沙箱配置 / 队列不存在 |
| 404 | 查询的 instance_id 不存在 |

## 不开放的操作

启动、停止、删除、批量实验都不在对外 API 内。破坏性操作仍只在前端 operator 手里——
一把泄漏的 key 最多灌任务，停不掉别人正在跑的东西。

## 测试

```bash
cd platform && python -m unittest discover -s test -p 'test_openapi_keys.py' -v
cd platform && python -m unittest discover -s test -p 'test_openapi_task_ops.py' -v
```
