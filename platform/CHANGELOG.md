# HIVE Platform Changelog

All notable changes to the HIVE Platform (`modules/02-batch-run/openclaw-hive/platform`) are tracked in the structured single-source-of-truth registry at [`api/services/changelog.py`](./api/services/changelog.py) and served at runtime via `GET /api/changelog` / `GET /api/changelog/version` and the Web page `/#/changelog`.

> 版本号语义与 Team Hub（`packages/contracts/src/changelog.ts`）一致：应用版本为 SemVer `MAJOR.MINOR.PATCH`；Git 发布 Tag 仍为 `release-YYYYMMDD[-vN]`（标识代码快照，与应用版本是不同维度）。

## Release Process (How to Bump a Version)

1. 更新 [`api/services/changelog.py`](./api/services/changelog.py) 的 `CURRENT_APP_VERSION`（`MAJOR.MINOR.PATCH`）与 `CURRENT_RELEASE_DATE`（`YYYY-MM-DD`）。
2. 在 `APP_RELEASES` 头部（倒序，最新在前）插入新版本记录：`version` / `date` / `title` / `summary` / `entries[]`（`category` ∈ `feature` | `improvement` | `fix`，可带 `tickets`）。
3. 更新本 `CHANGELOG.md` 对应条目。
4. 本地校验：
   ```bash
   cd modules/02-batch-run/openclaw-hive/platform
   python3 test/test_team332_changelog.py -v
   ```
   注册表不变量（SemVer / 日期 / 倒序 / 当前版本等于首条 / 分类合法）由 `validate_registry()` 在单测中强制校验。

---

## v1.1.1 (2026-12-24)

- **Fix (`TEAM-340`)**: 新增统一适配层 `api/services/chain_harness_adapter.py` 并接入 `chain_hive_sandbox.py`，修复原生流式链缺失 `opencode` (`opencode.json`)、`codex` (`config.toml`)、`pi` (`models.json`) 注入的根因，并完整支持 `reference-hive:8087` 全部 13 个 Harness（含 `openclaw-tui`、`hermes`、`jiuwenswarm-dev`、`jiuwenswarm-xiaoyi`、`openjiuwen`、`grok`、`taichu` 及旧标识 `jiuwenswarm`）的配置加载、动态密钥/网关渲染、0600 沙箱落盘与网关生命周期管理。
- **Feature (`TEAM-340`)**: 补齐 `harness_configs.py` 对 `settings/*.example` 的默认方案自动初始化与缺失自愈，同步 `chain_contracts` / `config_template` / `chain_stage_glue` / 前端模板与流式链下拉项及 `qc_submit` 准入校验至全量 13 个 Harness，并在配置模板页切换 Harness 时自动同步或清理错配的 `harness_config_id`。

## v1.1.0 (2026-12-24)

- **Feature (`TEAM-333`)**: **同步上游 `zhengnianzu/openclaw-hive` (`znz/main@5015f04`)**：
  - **OpenAPI Key 体系**：新增 `openapi_keys` 表、顶栏头像下拉自助签发/吊销 API Key，以及 `POST /openapi/v1/tasks` 与候选只读查询接口。
  - **启动前门禁与沙箱增强**：接入 `prestart_gate`（`prestart_gate_checks.json` 维持 `GATE.type="warn"` 灰度，新增依赖 `prettytable>=3.10` / `wcwidth>=0.2.5`）、`taichu-harmony` 沙箱、`api_wait_enabled` 与环境变量配置区、`hive.py` 本地代理 tar 自动降级（主仓维持 `proxy_enable=False` 默认关闭）。
  - **看板、日志与问题单**：Dashboard 升级为服务端分页与 `/api/instances/summary`（无 `page` 参数维持全量列表兼容）；新增 `TaskStats`、`GatewayViewer` 与问题单/值班排班模块。
- **Fix (`TEAM-333`)**: 修复 `public_api` 直调 `list_queues`/`list_code_repos` 的 FastAPI `Query` 对象泄漏、`create_instance_impl` 共享技能回执作用域、`BatchCreate.vue` 复制循环语法，以及顶栏版本徽标与头像下拉窄屏共存布局。

## v1.0.0 (2026-12-24)

- **Feature (`TEAM-332`)**: **版本号系统与「版本更新日志」页面**：
  - 新增 `api/services/changelog.py`（`CURRENT_APP_VERSION` / `APP_RELEASES` 单一事实源）与 `api/routers/changelog.py`（`GET /api/changelog`、`GET /api/changelog/version`）。
  - 新增前端 `/#/changelog`「版本更新日志」页面：当前版本与发布日期、分类筛选、关键字搜索、版本时间线（含关联工单标签）。
  - 侧栏新增「版本更新日志」入口；顶栏展示当前版本徽标并可一键跳转；系统设置总览增加「版本更新日志」卡片；`/api/health` 返回 `app_version`。

## v0.9.0 (2026-12-23)

- **Feature (`TEAM-329`, `TEAM-286`, `TEAM-301`)**: 原生链式编排前端全面对齐任务管理（独立多 Tab 新建页、列表页、详情页），配置模板统一收口至 `config_templates`。
- **Improvement (`TEAM-307`)**: 最终归档异步化与实时进度条；JSONL 严格换行读写并转义 Unicode 行分隔符；修复 SFS Turbo 归档 EPERM 与队列并发泄漏。
- **Fix (`TEAM-312`, `TEAM-308`, `TEAM-331`)**: 修复原生流式链 Claude Code 端到端故障与多窗口内联质检保真；补齐 `task_submit_service` 对接原生流式链三处联调缺陷。

## v0.8.0 (2026-12-22)

- **Feature (`TEAM-255`, `TEAM-277`, `TEAM-279`)**: 原生链式编排 OBS 四路径扫描与 100,000 题规模；配置模板扩展为 5 类结构化配置；双 Git 源准入、纯规则脚本执行与 `chain_profiles` 模板库。
- **Feature (`TEAM-274`, `TEAM-278`, `TEAM-280`, `TEAM-295`, `TEAM-296`, `TEAM-298`)**: `hive_sandbox` 真实集群沙箱调度与 OBS 上传校验；接通 `inline_qc` 完整六步内联质检流水线；最终归档合并导出成品训练 `.jsonl` 与 `uuid_map` 共 7 份产物。
- **Improvement (`TEAM-287`, `TEAM-294`, `TEAM-284`, `TEAM-285`)**: `settings/key_gen.yaml` 动态 Key 申领（仅进程内存）；对齐生产超时与 >4h 脱离轮询实时日志。

## v0.7.0 (2026-12-17)

- **Feature (`TEAM-233`)**: HIVE 统一入口网关与账号核心 V1（`unified_gateway.py` 反向代理 `/qc-app/*`、`/pipeline-app/*`、`/qc-preview/*` 与无碰撞 API 透传；同源 Cookie 与登出；前端集成批跑录入审批、成果后质检与 PipelineSandbox 导航）。
- **Feature (`TEAM-247`, `TEAM-252`)**: 统一网关透传 `/api/v2/comments` 与提交模板/队列/管线相关 QC API。
