# -*- coding: utf-8 -*-
"""HIVE 平台版本号与版本更新日志（Changelog）的单一事实源。

语义与 Team Hub 的 `packages/contracts/src/changelog.ts` 对齐：
- 应用版本使用 SemVer（`MAJOR.MINOR.PATCH`），`CURRENT_APP_VERSION` 是当前版本；
- `CURRENT_RELEASE_DATE` 是当前版本的发布日期（`YYYY-MM-DD`）；
- `APP_RELEASES` 按版本倒序（最新在前），每条记录含版本号、日期、标题、摘要与
  结构化变更条目 `entries[]`（`category` ∈ `feature` / `improvement` / `fix`，可带
  `tickets` 关联工单号）；
- 发布清单同步维护在 `platform/CHANGELOG.md`；发版改版本号三步：改
  `CURRENT_APP_VERSION` + `CURRENT_RELEASE_DATE` → 在 `APP_RELEASES` 头部插入新记录
  → 更新 `CHANGELOG.md`。

注意：HIVE 的 Git 发布 Tag 仍是 `release-YYYYMMDD[-vN]`（见仓顶 `.team-hub/workflow.yaml`），
与这里的应用 SemVer 是两个维度：Tag 标识代码快照，SemVer 标识平台能力版本。

对外只读接口：``GET /api/changelog``（完整版本信息）与 ``GET /api/changelog/version``
（仅当前版本号与发布日期），见 ``api/routers/changelog.py``。
"""
from __future__ import annotations

import re
from typing import Any

CURRENT_APP_VERSION = "1.1.1"
CURRENT_RELEASE_DATE = "2026-12-24"

SEMVER_PATTERN = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
CHANGELOG_CATEGORIES = ("feature", "improvement", "fix")
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 倒序（最新在前）。每条 entry 的 category 必须落在 CHANGELOG_CATEGORIES 内。
APP_RELEASES: list[dict[str, Any]] = [
    {
        "version": "1.1.1",
        "date": "2026-12-24",
        "title": "修复原生流式链 PI / Codex / OpenCode 支持并全量对齐 8087 全部 13 个 Harness",
        "summary": (
            "修复 HIVE 原生流式链引擎（chain_hive_sandbox.py）缺失 opencode.json / config.toml / "
            "models.json 注入导致 OpenCode / Codex / Pi 失败的问题，并全量同步参考环境 reference-hive:8087 "
            "支持的全部 13 个 Harness（含 openclaw-tui / hermes / jiuwenswarm-dev / jiuwenswarm-xiaoyi / "
            "openjiuwen / grok / taichu 等），打通配置模板、默认方案 .example 兜底初始化、动态密钥注入、"
            "沙箱配置落盘、阶段产物流转与 QC 需求提交全链路。"
        ),
        "entries": [
            {
                "category": "fix",
                "title": "原生流式链全量 Harness 配置渲染、动态密钥注入与沙箱 0600 落盘",
                "description": (
                    "新增统一适配层 chain_harness_adapter.py 并接入 chain_hive_sandbox.py："
                    "完整支持 opencode (~/.config/opencode/opencode.json + per-agent prompt)、"
                    "codex (~/.codex/config.toml)、pi (~/.pi/agent/models.json)、"
                    "openclaw-tui (~/.openclaw/openclaw.json 无网关直出)、hermes (~/.hermes/config.yaml)、"
                    "openjiuwen (~/.openjiuwen/openjiuwen.json)、grok (~/.grok/config.toml)、"
                    "jiuwenswarm-dev/xiaoyi (~/.jiuwenswarm/config/config.yaml + 网关启停) 与 "
                    "taichu (~/taichu/configs/.taichu.json + .taichu.<agent>.json)。"
                ),
                "tickets": ["TEAM-340"],
            },
            {
                "category": "feature",
                "title": "8087 全量 13 个 Harness 契约、默认方案兜底与 QC 提交准入同步",
                "description": (
                    "补齐 harness_configs.py 对 settings/*.example 的自动初始化与缺失自愈，"
                    "同步 chain_contracts / config_template / chain_stage_glue / 前端选项表及 "
                    "qc_submit/checks.py 的全量 13 个 Harness 白名单与配置文件映射，"
                    "并在配置模板页切换 Harness 时自动匹配或清理跨 Harness 方案绑定。"
                ),
                "tickets": ["TEAM-340"],
            },
        ],
    },
    {
        "version": "1.1.0",
        "date": "2026-12-24",
        "title": "同步上游 znz/main@5015f04：OpenAPI Key、启动前门禁、服务端分页、问题单与沙箱增强",
        "summary": (
            "按方案 A 同步上游 zhengnianzu/openclaw-hive (znz/main@5015f04) 增量能力至主仓 develop："
            "新增 OpenAPI Key 自助签发与 /openapi/v1/tasks 提交体系、启动前门禁 prestart_gate（warn 灰度）、"
            "任务列表服务端分页与资源看板任务统计、本地网关日志可视化、问题单与值班排班、taichu-harmony "
            "沙箱与环境变量配置（api_wait_enabled/serper/image-reading/extra_envs），并保持主仓 "
            "proxy_enable=False、双 Git 源、原生链式编排与版本号页面完整兼容。"
        ),
        "entries": [
            {
                "category": "feature",
                "title": "OpenAPI Key 体系与任务提交接口",
                "description": (
                    "新增 openapi_keys 表、顶栏头像下拉自助签发/吊销 API Key 弹窗，以及 "
                    "POST /openapi/v1/tasks 与候选资源只读查询接口（补齐 queues/code-repos 显式参数透传）。"
                ),
                "tickets": ["TEAM-333"],
            },
            {
                "category": "feature",
                "title": "启动前门禁 prestart_gate（warn 灰度）与沙箱增强",
                "description": (
                    "接入启动前门禁（prestart_gate_checks.json 维持 GATE.type=warn 灰度）与离线校验脚本；"
                    "新增 taichu-harmony 沙箱、API_WAIT_ENABLED 轮询恢复开关、serper/VL/自定义环境变量注入与 "
                    "hive.py 本地代理 tar 自动降级能力（主仓 proxy_enable 维持默认关闭）。"
                ),
                "tickets": ["TEAM-333"],
            },
            {
                "category": "feature",
                "title": "首页服务端分页、任务统计、网关可视化与问题单/值班模块",
                "description": (
                    "Dashboard 升级为服务端分页与 /api/instances/summary（无 page 参数保持全量 list 向下兼容）；"
                    "新增 TaskStats 任务统计、GatewayViewer 网关日志可视化、问题单跟踪与值班排班页面。"
                ),
                "tickets": ["TEAM-333"],
            },
            {
                "category": "fix",
                "title": "跨仓契约兼容与前端布局修正",
                "description": (
                    "修复 public_api 直调 list_queues/list_code_repos 触发 FastAPI Query 对象泄漏、"
                    "create_instance_impl 共享技能回执作用域、BatchCreate 复制参数遍历语法，以及顶栏版本徽标与头像下拉窄屏布局。"
                ),
                "tickets": ["TEAM-333"],
            },
        ],
    },
    {
        "version": "1.0.0",
        "date": "2026-12-24",
        "title": "版本号系统与「版本更新日志」页面上线",
        "summary": (
            "引入与 Team Hub 同口径的 SemVer 版本号与结构化 Changelog 注册表（单一事实源 "
            "api/services/changelog.py + CHANGELOG.md），新增 /api/changelog 只读接口与 "
            "HIVE 前端「版本更新日志」页面：展示当前版本号、发布日期与各版本分类变更清单，"
            "侧栏与顶栏各提供当前版本入口。"
        ),
        "entries": [
            {
                "category": "feature",
                "title": "版本号系统与版本更新日志页面",
                "description": (
                    "新增 platform/api/services/changelog.py（CURRENT_APP_VERSION / "
                    "APP_RELEASES 单一事实源）与 platform/api/routers/changelog.py"
                    "（GET /api/changelog、GET /api/changelog/version）；前端新增 "
                    "/#/changelog 页面（当前版本、分类筛选、搜索、版本时间线）与侧栏入口。"
                ),
                "tickets": ["TEAM-332"],
            },
            {
                "category": "improvement",
                "title": "当前版本展示与系统设置总览入口",
                "description": (
                    "顶栏展示当前版本徽标并可一键跳转更新日志；系统设置总览增加"
                    "「版本更新日志」卡片；同步维护平台 CHANGELOG.md。"
                ),
                "tickets": ["TEAM-332"],
            },
        ],
    },
    {
        "version": "0.9.0",
        "date": "2026-12-23",
        "title": "1219 原生链式编排合入主线，前端对齐任务管理与归档异步化",
        "summary": (
            "develop-1219 全量合入 develop（release-20261223 / -v2 / -v3）：原生链式编排前端"
            "全面对齐任务管理，SFS Turbo 归档、队列并发治理与最终归档异步进度条落地，"
            "并修复 Claude Code 端到端链路与 task_submit_service 三处联调缺陷。"
        ),
        "entries": [
            {
                "category": "feature",
                "title": "原生链式编排前端全面对齐任务管理",
                "description": (
                    "独立多 Tab 新建页、对齐 Dashboard 的列表页与多 Tab 详情页；"
                    "配置模板统一收口至 config_templates 并落地极简新建表单。"
                ),
                "tickets": ["TEAM-329", "TEAM-286", "TEAM-301"],
            },
            {
                "category": "improvement",
                "title": "最终归档异步化、实时进度条与 JSONL 安全读写",
                "description": (
                    "最终归档默认异步触发并展示实时进度；JSONL 读写改用严格换行并转义 "
                    "Unicode 行分隔符；修复 SFS Turbo 归档 EPERM 与队列并发泄漏。"
                ),
                "tickets": ["TEAM-307"],
            },
            {
                "category": "fix",
                "title": "原生流式链端到端链路与联调缺陷修复",
                "description": (
                    "修复 Claude Code 原生流式链端到端故障与多窗口内联质检保真；"
                    "补齐 task_submit_service 对接原生流式链三处联调缺陷。"
                ),
                "tickets": ["TEAM-312", "TEAM-308", "TEAM-331"],
            },
        ],
    },
    {
        "version": "0.8.0",
        "date": "2026-12-22",
        "title": "原生链式编排全链路落地（沙箱、内联质检与归档）",
        "summary": (
            "HIVE 原生链式编排补齐真实集群沙箱调度、OBS 四路径扫描、六步内联质检流水线、"
            "动态 Key 申领与最终归档 7 份产物，并完成 OpenClaw 质检管线适配。"
        ),
        "entries": [
            {
                "category": "feature",
                "title": "原生链式编排：OBS 四路径、配置模板 5 类与模板库",
                "description": (
                    "支持 OBS 四路径扫描与 100,000 题规模；扩展配置模板为 5 类结构化配置；"
                    "新增双 Git 源准入、纯规则脚本执行与 chain_profiles 模板库。"
                ),
                "tickets": ["TEAM-255", "TEAM-277", "TEAM-279"],
            },
            {
                "category": "feature",
                "title": "hive_sandbox 集群调度、六步内联质检与最终归档",
                "description": (
                    "打通真实集群沙箱调度与 OBS 上传校验；接通 inline_qc 完整六步质检流水线"
                    "（PGML2 归一化、规则、模型质检、Step Mask、格式过滤）；最终归档合并导出"
                    "成品训练 .jsonl 与 uuid_map 共 7 份产物。"
                ),
                "tickets": ["TEAM-274", "TEAM-278", "TEAM-280", "TEAM-295", "TEAM-296", "TEAM-298"],
            },
            {
                "category": "improvement",
                "title": "动态 Key 申领与 >4h 长题脱离轮询",
                "description": (
                    "按批次角色通过 settings/key_gen.yaml 动态申领模型 Key（仅存进程内存）；"
                    "对齐生产超时与脱离轮询实时日志，解除 1800s 硬超时误重试。"
                ),
                "tickets": ["TEAM-287", "TEAM-294", "TEAM-284", "TEAM-285"],
            },
        ],
    },
    {
        "version": "0.7.0",
        "date": "2026-12-17",
        "title": "HIVE 统一入口与账号核心 V1 上线",
        "summary": (
            "落地统一批跑入口与单一身份源：HIVE 账号核心 + /qc-app、/pipeline-app 反向代理网关，"
            "统一 HIVE JWT/Cookie 登录态，初步集成批跑录入审批、成果后质检与 PipelineSandbox 导航。"
        ),
        "entries": [
            {
                "category": "feature",
                "title": "统一入口网关与账号核心 V1",
                "description": (
                    "新增 unified_gateway.py 反向代理与无碰撞 API 透传；补齐同源 cookie、"
                    "登出与角色变更缓存失效；前端集成批跑录入审批、成果后质检与 PipelineSandbox 导航。"
                ),
                "tickets": ["TEAM-233"],
            },
            {
                "category": "feature",
                "title": "跨节点评论 V2 与提交模板 API 透传",
                "description": "统一网关透传 /api/v2/comments 与提交模板 / 队列 / 管线相关 QC API。",
                "tickets": ["TEAM-247", "TEAM-252"],
            },
        ],
    },
]


def format_version_tag(version: str) -> str:
    """与 Team Hub `formatVersionTag` 同语义：补 `v` 前缀，空值回退 `v0.0.0`。"""
    trimmed = (version or "").strip()
    if not trimmed:
        return "v0.0.0"
    if trimmed[:1].lower() == "v":
        return f"v{trimmed[1:]}"
    return f"v{trimmed}"


def _parse_semver(raw: str) -> tuple[int, int, int] | None:
    cleaned = (raw or "").strip()
    if cleaned[:1].lower() == "v":
        cleaned = cleaned[1:]
    cleaned = re.split(r"[+-]", cleaned, maxsplit=1)[0]
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)$", cleaned)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def compare_semver(a: str, b: str) -> int | None:
    """比较两个 SemVer：a<b 返回 -1，相等 0，a>b 返回 1；任一无法解析返回 None。"""
    pa, pb = _parse_semver(a), _parse_semver(b)
    if pa is None or pb is None:
        return None
    for xa, xb in zip(pa, pb):
        if xa != xb:
            return -1 if xa < xb else 1
    return 0


def validate_registry() -> list[str]:
    """校验注册表不变量，返回问题列表（空列表 = 通过）。供单测与发版前自检使用。"""
    errors: list[str] = []
    if not SEMVER_PATTERN.match(CURRENT_APP_VERSION):
        errors.append(f"CURRENT_APP_VERSION 不是合法 SemVer: {CURRENT_APP_VERSION!r}")
    if not _DATE_PATTERN.match(CURRENT_RELEASE_DATE):
        errors.append(f"CURRENT_RELEASE_DATE 不是 YYYY-MM-DD: {CURRENT_RELEASE_DATE!r}")
    if not APP_RELEASES:
        errors.append("APP_RELEASES 为空")
        return errors

    seen_versions: set[str] = set()
    prev_version: str | None = None
    for idx, release in enumerate(APP_RELEASES):
        version = str(release.get("version", ""))
        if not SEMVER_PATTERN.match(version):
            errors.append(f"releases[{idx}].version 不是合法 SemVer: {version!r}")
        if version in seen_versions:
            errors.append(f"releases[{idx}].version 重复: {version}")
        seen_versions.add(version)
        if not _DATE_PATTERN.match(str(release.get("date", ""))):
            errors.append(f"releases[{idx}].date 不是 YYYY-MM-DD: {release.get('date')!r}")
        for field in ("title", "summary"):
            if not str(release.get(field, "")).strip():
                errors.append(f"releases[{idx}].{field} 不能为空")
        entries = release.get("entries") or []
        if not isinstance(entries, list) or not entries:
            errors.append(f"releases[{idx}].entries 必须是非空列表")
        else:
            for eidx, entry in enumerate(entries):
                category = entry.get("category")
                if category not in CHANGELOG_CATEGORIES:
                    errors.append(
                        f"releases[{idx}].entries[{eidx}].category 非法: {category!r}"
                    )
                if not str(entry.get("title", "")).strip():
                    errors.append(f"releases[{idx}].entries[{eidx}].title 不能为空")
                tickets = entry.get("tickets")
                if tickets is not None and not isinstance(tickets, list):
                    errors.append(f"releases[{idx}].entries[{eidx}].tickets 必须是列表")
        if prev_version is not None:
            cmp_result = compare_semver(prev_version, version)
            if cmp_result is not None and cmp_result < 0:
                errors.append(
                    f"releases[{idx-1}]={prev_version} 应新于 releases[{idx}]={version}（须倒序）"
                )
        prev_version = version

    first = APP_RELEASES[0]
    if first.get("version") != CURRENT_APP_VERSION:
        errors.append(
            f"APP_RELEASES[0].version={first.get('version')!r} 应等于 CURRENT_APP_VERSION="
            f"{CURRENT_APP_VERSION!r}"
        )
    if first.get("date") != CURRENT_RELEASE_DATE:
        errors.append(
            f"APP_RELEASES[0].date={first.get('date')!r} 应等于 CURRENT_RELEASE_DATE="
            f"{CURRENT_RELEASE_DATE!r}"
        )
    return errors


def get_version_info() -> dict[str, Any]:
    """对外 API 载荷：当前版本 + 倒序版本变更清单（与 Team Hub VersionInfoResponse 同形）。"""
    return {
        "version": CURRENT_APP_VERSION,
        "version_tag": format_version_tag(CURRENT_APP_VERSION),
        "released_at": CURRENT_RELEASE_DATE,
        "categories": list(CHANGELOG_CATEGORIES),
        "releases": [dict(release) for release in APP_RELEASES],
    }


def get_current_version() -> dict[str, str]:
    """轻量当前版本信息（供顶栏徽标 / 探活脚本使用）。"""
    return {
        "version": CURRENT_APP_VERSION,
        "version_tag": format_version_tag(CURRENT_APP_VERSION),
        "released_at": CURRENT_RELEASE_DATE,
    }
