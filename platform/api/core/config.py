import os
import secrets
from pathlib import Path
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    PROJECT_NAME: str = "OpenClaw Hive Platform"
    SECRET_KEY: str = secrets.token_urlsafe(32)
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24
    ALGORITHM: str = "HS256"

    # config.py -> core -> api -> platform -> openclaw-hive
    HIVE_ROOT: str = str(Path(__file__).resolve().parent.parent.parent.parent)
    DB_PATH: str = ""
    ISSUE_DB_PATH: str = ""
    OBSUTIL_PATH: str = ""
    OBS_BUCKET: str = "obs://rl-agentdata"
    CONFIG_TEMPLATE: str = ""
    SETTINGS_DIR: str = ""
    # Harness 配置目录的全局根。每个方案的相对路径存在 harness_configs.harness_dir，
    # 实际路径 = HARNESS_DIR + 该相对路径。换机器/迁移目录只改这里。
    HARNESS_DIR: str = ""
    OUTPUT_CACHE: str = ""
    INSTANCE_DIR: str = ""
    # 文档中心：platform/wiki/ 下 md/*.md 存正文，index.db 存索引（整个目录可单独同步）
    WIKI_DIR: str = ""
    WIKI_DB_PATH: str = ""

    # 沙箱产物浏览（实例详情「工作区」tab）。
    # 文件由 offline/output_worker.py 全量预下载到 OUTPUT_CACHE/<batch>/<leaf>/，
    # 接口只读本地磁盘（零 obsutil 调用），所以这里没有单独的缓存根。
    # LibreOffice headless，用于 pptx/docx/xlsx → PDF 预览。缺省命令不存在时接口返回 503。
    SOFFICE_PATH: str = "soffice"

    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str = "admin123"

    # 用户自助注册（/api/auth/register）。默认关闭：平台内部使用，账号由管理员
    # 在「用户管理」里创建。设为 True 才重新开放登录页的「去注册」入口。
    ALLOW_REGISTRATION: bool = False

    # 对外 API（/openapi/v1）的鉴权 key，逗号分隔可配多个。
    # 留空 = 该接口整体不可用（返回 503），避免「没配 key 就等于无鉴权」。
    PUBLIC_API_KEYS: str = ""

    @property
    def public_api_keys(self) -> set[str]:
        return {k.strip() for k in self.PUBLIC_API_KEYS.split(",") if k.strip()}

    # 队列调度配置（已取消全局沙箱上限 MAX_TOTAL_SANDBOXES）
    ORPHAN_PREPARING_GRACE_SECONDS: int = 120

    # 全局并发上限：任何队列同时占用的任务数都不能超过它。
    # 队列实际并发 = min(QUEUE_MAX_CONCURRENT, 该队列的 max_concurrent)。
    # 默认 10；设为 1 则所有队列都只能跑 1 个（严格串行）。
    # 与 .env 里的同名键一致，改动需重启后端（进程启动时读取）。
    QUEUE_MAX_CONCURRENT: int = 10

    # preparing 状态超时（秒）：准备阶段会做 OBS 下载（单次最长 600s，可能两次）
    # 与打包（120s）。若协程异常消失（reload/事件循环错误），实例会永久卡在
    # preparing 占住队列槽位；后台 refresher 超过此阈值仍未拿到 pid 的实例判为
    # 卡住，标记 failed 并放行下一个任务。
    PREPARE_TIMEOUT_SECONDS: int = 1800

    # 空跑模式（调试队列用）：True 时用「sleep N 秒后写 complete.jsonl」的空跑进程
    # 替代真实 hive.py，准备阶段仍走真实流程，因此 pid/停止/完成检测/队列续跑
    # 全部走生产路径，只有任务执行本身是空的。
    MOCK_TASK_RUN: bool = False
    MOCK_TASK_SECONDS: int = 10

    # obsutil 凭据（Windows 辅助 tar 打包用）。utils/win_util.py 直接解析
    # .env 读取这三个键；这里必须声明，否则 pydantic-settings 的 extra=forbid
    # 会让带 IK/KK/EK 的 .env 在 import 阶段直接报错。
    IK: str = ""
    KK: str = ""
    EK: str = ""

    # 对话导出服务（模型配置面板「浏览/导出」对接，.env 配置）
    EXPORT_BASE: str = ""
    EXPORT_ACCESS_KEY: str = ""

    # Git 来源代码仓的拉取凭据（按主机隔离，绝不跨域名发送；不入库、不落 .git/config、
    # 不进命令行参数与日志、报错前先全量脱敏）。
    # - GITHUB_TOKEN：仅发往 GITHUB_HOSTS（默认 github.com 及其子域）；
    # - FORGEJO_TOKEN / FORGEJO_TOKEN_FILE：仅发往 FORGEJO_HOSTS（默认 git.example.com），
    #   支持可选 FORGEJO_USERNAME（留空按 Gitea/Forgejo 规范以 token 作为 Basic 用户名）；
    # - GIT_HOST_TOKENS：通用多主机映射（JSON 对象或分号/换行分隔的 host=token / host=user:token），
    #   优先级高于 FORGEJO_TOKEN / GITHUB_TOKEN。
    GITHUB_TOKEN: str = ""
    GITHUB_HOSTS: str = "github.com"
    FORGEJO_TOKEN: str = ""
    FORGEJO_TOKEN_FILE: str = ""
    FORGEJO_USERNAME: str = ""
    FORGEJO_HOSTS: str = "git.example.com"
    GIT_HOST_TOKENS: str = ""

    # SIT 认证 release-tag 准入正则白名单（分号或换行分隔，也支持 JSON 数组字符串；
    # 留空时使用 code_repo_sync.DEFAULT_RELEASE_TAG_PATTERNS）。
    RELEASE_TAG_PATTERNS: str = ""

    @property
    def release_tag_patterns(self) -> tuple[str, ...]:
        raw = (self.RELEASE_TAG_PATTERNS or "").strip()
        if not raw:
            return ()
        if raw.startswith("["):
            import json
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return tuple(str(p).strip() for p in parsed if str(p).strip())
            except ValueError:
                pass
        sep = "\n" if "\n" in raw else (";" if ";" in raw else ",")
        return tuple(p.strip() for p in raw.split(sep) if p.strip())

    # ===== 统一批跑入口与鉴权配置（HIVE 账号核心 V1） =====
    # 同源登录态 Cookie 名称（辅助 EventSource / iframe / 跨子页免二次登录，
    # Authorization: Bearer 头始终优先）。
    AUTH_COOKIE_NAME: str = "hive_access_token"
    # 统一入口反向代理下游地址（留空表示独立 HIVE 模式，不启用对应子模块代理）
    UNIFIED_QC_URL: str = ""
    UNIFIED_PIPELINE_URL: str = ""
    UNIFIED_QC_PREVIEW_URL: str = ""
    # 外围只读工具外链（留空则前端不显示或置灰）
    EXTERNAL_OBS_URL: str = ""
    EXTERNAL_CONFIG_URL: str = ""
    EXTERNAL_TRAJ_URL: str = ""

    class Config:
        env_file = ".env"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        platform_dir = os.path.join(self.HIVE_ROOT, "platform")
        if not self.DB_PATH:
            self.DB_PATH = os.path.join(platform_dir, "platform.db")
        if not self.CONFIG_TEMPLATE:
            self.CONFIG_TEMPLATE = os.path.join(platform_dir, "settings", "config.yaml")
        if not self.OBSUTIL_PATH:
            self.OBSUTIL_PATH = os.path.join(platform_dir, "obsutil", "obsutil")
        if not self.SETTINGS_DIR:
            self.SETTINGS_DIR = os.path.join(platform_dir, "settings")
        if not self.HARNESS_DIR:
            # 默认与 SETTINGS_DIR 同根：老方案的 harness_dir 形如 "harness/openclaw/harness-5"
            self.HARNESS_DIR = self.SETTINGS_DIR
        if not self.OUTPUT_CACHE:
            self.OUTPUT_CACHE = os.path.join(platform_dir, "output_cache")
        if not self.INSTANCE_DIR:
            self.INSTANCE_DIR = os.path.join(platform_dir, "instances")
        if not self.WIKI_DIR:
            self.WIKI_DIR = os.path.join(platform_dir, "wiki")
        if not self.WIKI_DB_PATH:
            self.WIKI_DB_PATH = os.path.join(self.WIKI_DIR, "index.db")


settings = Settings()

# 产物下载优先级：数值越大越先被 worker 领取。
# 0 = 后台自动发现入队（按 updated_at FIFO）。
# 100 = 用户显式请求（点「下载此任务」/「下载交付物」/打开工作区）。
# 放在这里而不是某个 router 里：artifacts.py 与 batch_output.py 两条入口
# 必须用同一个值，否则同一件事在两个界面上排到不同的队列位置。
ARTIFACT_PRIORITY_USER = 100
