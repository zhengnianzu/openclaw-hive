from pydantic import BaseModel, computed_field, field_validator
from typing import Dict, Optional, List

from .code_repo import GitCodeSourceSpec


class AgentConfig(BaseModel):
    name: str
    model: str = ""
    provider: str = ""
    base_url: str = ""
    api_key: str = ""
    api: str = ""
    invite_code: str = ""

    # 批量实验专用：预申请好的 key，键是子任务序号 "c{cfg_no}"。
    # 单任务创建用不到（那里 api_key 就是最终值），由 batch_experiments 在展开
    # 子任务时按序号取出写进 api_key，并把这里清空 —— 不该带进 create_params。
    api_keys: Dict[str, str] = {}


class QueueInfo(BaseModel):
    """队列信息模型"""
    id: str
    name: str
    max_concurrent: int = 1    # 队列自己设置的实例槽位上限（1 = 串行）
    effective_concurrent: int = 1  # 实际生效实例槽位 = min(全局 QUEUE_MAX_CONCURRENT, max_concurrent)
    description: str = ""
    tail_skip_enabled: bool = False   # 长尾跳过：任务剩余量 <= 阈值时额外放行一个
    tail_skip_percent: int = 10       # 剩余任务数百分比阈值（1-50）
    # 专项软隔离队列扩展（TEAM-245 / 1.2 & A5）
    specialty: str = ""               # 主专项归属标识（如 finance / frontend / search / general）
    specialties: List[str] = []       # 全部专项归属标签列表（持久化在 specialties_json）
    max_concurrency: Optional[int] = None   # 软隔离逻辑并发配额上限（NULL 表示不额外限流）
    active_concurrency: int = 0       # 实时已占并发（preparing + running 实例 concurrent_num 累计）
    queued_concurrency: int = 0       # 实时排队并发（queued 实例 concurrent_num 累计）
    available_concurrency: Optional[int] = None  # 实时剩余可用并发配额（启用软隔离时有效）
    enabled: bool = True              # 启停状态（停用时不再放行新排队任务）
    paused: bool = False              # 暂停调度状态
    priority: int = 0                 # 推荐优先级（越大越优先）
    is_default_for_specialty: bool = False  # 是否为该专项默认队列
    created_by: Optional[str] = None
    created_at: str
    active_tasks: int = 0      # 派生字段：运行中的任务数
    queued_tasks: int = 0      # 派生字段：排队中的任务数
    startable_tasks: int = 0   # 派生字段：待启动/已停止、可被「启动队列」拉起的任务数
    failed_tasks_in_queue: int = 0  # 派生字段：准备/启动失败的任务数（需手动重试）
    task_count: int = 0        # 派生字段：该队列下的任务总数（用于判断能否删除）


class QueueCreate(BaseModel):
    """创建队列请求模型"""
    id: str                        # 队列ID，用户输入，必须唯一
    name: str = ""                 # 队列显示名称（留空时用 id 兜底）
    max_concurrent: Optional[int] = None   # 本队列的实例槽位上限（未传时：软隔离队列取全局上限，其余默认 1）
    description: str = ""
    tail_skip_enabled: bool = False
    tail_skip_percent: int = 10    # 剩余任务数 <= 该百分比时额外放行一个
    specialty: str = ""            # 主专项归属（金融/前端/搜索/通用等）
    domain: Optional[str] = None   # specialty 兼容别名
    specialties: Optional[List[str]] = None  # 多专项标签列表
    max_concurrency: Optional[int] = None    # 软隔离逻辑并发配额上限（>0 启用软隔离配额检查）
    enabled: bool = True
    priority: int = 0
    is_default_for_specialty: bool = False


class QueueUpdate(BaseModel):
    """更新队列请求模型（支持长尾跳过、描述、实例槽位及专项软隔离配额/启停配置）。"""
    name: Optional[str] = None
    max_concurrent: Optional[int] = None
    description: Optional[str] = None
    tail_skip_enabled: Optional[bool] = None
    tail_skip_percent: Optional[int] = None
    specialty: Optional[str] = None
    domain: Optional[str] = None
    specialties: Optional[List[str]] = None
    max_concurrency: Optional[int] = None    # 传 0 清除软隔离并发配额上限，正整数更新配额
    enabled: Optional[bool] = None
    paused: Optional[bool] = None
    priority: Optional[int] = None
    is_default_for_specialty: Optional[bool] = None


class QueueRecommendResponse(BaseModel):
    """按专项推荐队列响应"""
    specialty: str = ""
    required_concurrency: int = 1
    fallback_used: bool = False
    reason: str = ""
    recommended: Optional[QueueInfo] = None
    candidates: List[QueueInfo] = []


class QueueTaskItem(BaseModel):
    """队列详情中的任务行（对应设计图「队列详情」表格）"""
    id: str
    name: str
    status: str
    queue_position: int = 0
    queue_priority: int = 0            # 插队优先级：>0 表示已插队，越大越靠前
    is_jumped: bool = False            # 派生：queue_priority > 0（前端画「插队」角标）
    position_label: str = ""           # 如 "1 (等待中)" / "-"
    created_at: str
    estimated_start_at: Optional[str] = None   # 预计开始时间
    # 队列管理页右侧任务列表（设计稿 queue2.png）用到的展示字段
    created_by: Optional[str] = None            # 负责人
    started_at: Optional[str] = None            # 开始时间
    stopped_at: Optional[str] = None            # 结束时间（终态才有）
    duration_seconds: Optional[float] = None    # 运行时长（秒），未开始/运行中为 None
    completed_tasks: int = 0                    # 成功数
    failed_tasks: int = 0                       # 失败数
    total_tasks: int = 0                        # 任务总数


class EnvVar(BaseModel):
    """自定义环境变量（创建页「环境变量配置」区）。同名覆盖 config.yaml 里 env 的值，不存在则追加。"""
    name: str = ""
    value: str = ""


class InstanceCreate(BaseModel):
    name: str
    task_name: str
    skill_dir: str = ""
    default_skills: str = ""
    agent_dir: str = ""
    user_config_dir: str = ""
    user_profile_dir: str = ""
    concurrent_num: int = 100
    image_name: Optional[str] = None
    traj_save_path: Optional[str] = None
    start_index: int = 0
    total_num: int = 0
    # 沙箱最大存活时间（秒），三层超时的唯一入口：主程序超时 = 该值 − 600s，
    # 单条 queries[].timeout = 该值 − 1200s（见 instances._apply_timeout_settings）。
    max_ttl_second: int = 36000

    # openclaw.json 可配置项
    model_api_key: str = ""
    model_base_url: str = ""
    model_id: str = ""
    model_api_type: str = ""          # anthropic-messages 或 openai-completions
    suffix_api_keys: bool = True      # true: 模型 key 追加 _<沙箱标识>（默认开启；用第三方模型时须手动关闭）
    proxy_enable: bool = False        # true: 沙箱内启动 llm_proxy_lite 本地代理（主仓默认关闭，需手动开启）
    # 模型 API 轮询恢复：统一注入所有 Harness 的沙箱 env（API_WAIT_ENABLED=true/false）。
    api_wait_enabled: bool = True

    # user_proxy_model.json 可配置项（兼容旧字段，映射到 user_simulator）
    user_proxy_model_name: str = ""
    user_proxy_api_key: str = ""
    user_proxy_base_url: str = ""

    # 新 agent 配置列表
    agents: List[AgentConfig] = []

    harness_type: str = "openclaw"

    code_repo_id: Optional[int] = None

    # 双 Git 代码源（TEAM-246）：可选独立指定批跑与 Verifier 代码源（支持同仓不同子目录或独立 Repo URL，
    # 含 release-tag 准入校验与独立挂载目录）；留空时完全沿用旧 code_repo_id 单源行为。
    batch_code_source: Optional[GitCodeSourceSpec] = None
    verifier_code_source: Optional[GitCodeSourceSpec] = None
    verifier_code_repo_id: Optional[int] = None

    invite_code: str = ""

    # 配置方案（harness_configs.id）。新客户端应改用下面的版本 id；
    # 仅传方案时后端取该方案最新的已发布版本（兼容旧客户端）。
    harness_config_id: Optional[int] = None

    # 沙箱内 LLM mock（可选）。mock_llm_dir 非空 = 启用：hive.py 会把该 OBS 目录下载到
    # 沙箱的 <workspace>/llm-mock-server 并在起 gateway / 主脚本前启动 mock_llm_server.mjs。
    mock_llm_dir: str = ""
    mock_llm_script_dir: str = ""       # 沙箱内 --script-dir；留空 = <下载目录>/scripts
    mock_llm_port: int = 18555

    # 方案下的具体版本（harness_config_versions.id）。必须是已发布状态。
    harness_config_version_id: Optional[int] = None

    # 沙箱配置（settings/sandbox/ 下的派生文件），不选则沿用模板默认
    sandbox_config_id: Optional[int] = None

    # ---- 环境变量配置（创建页「环境变量配置」区，见 instances._apply_tool_env）----
    # 语义统一为：空 = 不干预（沿用 harness 模板/沙箱配置合并出的 env 原值）；
    # 填了 = 覆盖最终 config.yaml 里生效沙箱 env 的同名变量（不存在则追加）。
    # serper 工具：两个凭据字段独立可选。
    serper_api_url: str = ""
    serper_api_key: str = ""
    # image-reading 工具：默认关闭（不干预 harness 模板自己的 IMAGE_READING 值）；
    # 开启 = 注入 IMAGE_READING=on 并覆盖 VL_* 三件套（三个字段必填）。
    image_reading: bool = False
    vl_api_url: str = ""
    vl_api_key: str = ""
    vl_model_id: str = ""
    # 自定义环境变量：同名覆盖、不存在追加（与上面共用同一注入路径）。
    extra_envs: List[EnvVar] = []

    # 重跑失败场景: 传入源实例 id,创建后把源实例 complete.jsonl 搬到新实例 output,
    copy_complete_from: Optional[str] = None

    # 队列支持
    queue_id: Optional[str] = None


class InstanceInfo(BaseModel):
    id: str
    name: str
    config_path: str
    status: str
    pid: Optional[int] = None
    created_by: Optional[str] = None
    created_at: str
    started_at: Optional[str] = None
    stopped_at: Optional[str] = None
    total_tasks: int = 0
    completed_tasks: int = 0
    failed_tasks: int = 0
    # 成功轨迹数：task_traj_records 里 task_done=1 的行数。
    # completed_tasks 是 complete.jsonl 的行数（流水线没抛异常就算成功），
    # 这个是 assistant 自己打的【Task_Done】标记，代表任务真的做完了。
    # 两个口径在生产上差得很远，首页并列展示。
    done_trajs: int = 0
    # DONE 数：worker 直接扫本地 task-N.log 得到的【Task_Done】数（task_records.task_done）。
    # 与 done_trajs 并列：后者依赖 OBS 的 tsr，补全快路径不拉该字段导致部分实例恒为 0；
    # 这个是本地日志口径，最接近真相。实例若还没被扫过，后端回退填 done_trajs 的值。
    done_tasks: int = 0
    concurrent_num: int = 100
    harness_type: str = "openclaw"
    # 展示序号：按创建时间升序分配的持久编号（最早=1，最新最大），创建后永不变。
    # 删除实例会留空洞 —— 这是「稳定」的代价，详见 database.INSTANCE_EXTRA_COLUMNS。
    # 必须容忍 NULL：DB 里该列可为空（迁移刚加完列、回填还没跑完的窗口期），
    # 而调用方是 InstanceInfo(**row) 直接塞 DB 行，声明成 int 会整个接口 500。
    # 用 0 表示「还没编号」，前端显示 '—'。
    seq: Optional[int] = 0

    @field_validator("seq", mode="before")
    @classmethod
    def _seq_default(cls, v):
        return 0 if v is None else v
    # 镜像：create_params.image_name 存的是完整地址，这里拆成筛选值 + 展示名。
    # 首页「镜像」下拉按 image_address 筛（唯一稳定），显示 image_name（注册短名；
    # 未注册的镜像回退地址末段）。沙箱 OS 不在这里，用已有的 sandbox_type。
    image_address: str = ""
    image_name: str = ""
    suffix_api_keys: bool = False       # 创建时是否开启 key 沙箱后缀（列表标识用）
    output_status: Optional[str] = None  # NULL=未做浅层/未输出, done=浅层完成可直接用
    # 准备/拉起进程失败的原因（status='failed' 时展示给用户）。
    # 用户点「启动」重试时会清空。
    error_summary: Optional[str] = None
    queue_id: Optional[str] = None      # 所属队列ID
    queue_position: int = 0              # 在队列中的位置（入队序号，只增不减，会有空洞）
    # 重跑来源：本实例是「重跑失败」新建出来的，指向源实例 id；普通实例为 None。
    # 前端据此给「已被重跑替代」的源实例打标签，避免用户看到汇总变少时困惑。
    copied_from: Optional[str] = None
    # 插队优先级：>0 表示已插队。前端算「队列位置」名次时必须按
    # (queue_priority DESC, queue_position ASC) 排，否则插队任务的名次会反过来。
    queue_priority: int = 0
    # 单沙箱资源（从 config_snapshot 解析；内存单位 GiB）。前端用
    # concurrent_num × 这些值算首页看板的核数/内存占用。
    cpu_request: float = 0.0
    cpu_limit: float = 0.0
    memory_request: float = 0.0
    memory_limit: float = 0.0
    sandbox_namespace: str = ""         # 资源池标识（= sandbox_namespace）
    # 沙箱 OS：'linux' | 'windows'。快照里没有识别依据时按 linux 兜底，
    # inferred=True 表示这是推断值（历史 env_make 形态 / 快照缺失）。
    sandbox_type: str = "linux"
    sandbox_type_inferred: bool = False

    # 派生字段：是否已插队。**必须用 computed_field 从 queue_priority 推导**，
    # 不能写成 `is_jumped: bool = False` —— 那样它只是个默认值，调用方（list_instances
    # / get_instance）都是 `InstanceInfo(**row)` 直接用 DB 行构造，DB 里没有这一列，
    # 于是它永远是 False，前端点完插队永远看不到「取消插队」。
    @computed_field
    @property
    def is_jumped(self) -> bool:
        return (self.queue_priority or 0) > 0


class OverviewBatchRequest(BaseModel):
    """首页批量概览请求：一次拿回所有 running/preparing 实例的概览字段。"""
    ids: List[str] = []


class InstanceOverview(BaseModel):
    total: int
    completed: int
    failed: int
    running: int
    pending: int
    success_rate: float
    # 成功轨迹数（task_done=1）。与 completed 是两个口径：completed 只看流水线是否
    # 抛异常，done_trajs 是 assistant 自己打的完成标记。前者含「跑完但没做完」的任务。
    done_trajs: int = 0
    # 本地日志口径的 DONE（task_records.task_done=1），见 InstanceInfo.done_tasks
    done_tasks: int = 0
    error_breakdown: dict = {}
    error_tree: list = []
    elapsed_seconds: Optional[float] = None
    avg_task_seconds: Optional[float] = None
    estimated_remaining_seconds: Optional[float] = None
    estimated_finish_time: Optional[str] = None


class ObsItem(BaseModel):
    name: str
    path: str
    is_dir: bool
    size: Optional[str] = None
    last_modified: Optional[str] = None


class ObsListResponse(BaseModel):
    path: str
    items: List[ObsItem]


# ---- 批量申请 API Key（批量实验的「按 Harness 各要一把」）----

class BulkKeyRequest(BaseModel):
    """一次向上游申请多把 key。

    批量实验里每个子任务都要一把独立 key：建实验时临时申请的形态会被上游
    限流成「一个都没拿到」（429），所以改成创建前先显式申请好、逐把填进表单。
    """
    invite_code: str
    # 每把 key 的名字。上游对名字长度有限制，调用方传短名；超长由后端截断。
    names: List[str] = []
    # 申请服务按 base_url 匹配 key_gen.yaml 的规则，同一批应属同一端点。
    base_url: Optional[str] = None
    # 两次申请之间的间隔（秒）。上游按 key 名/时间窗限流，连着打必 429。
    interval_seconds: float = 0.5


class BulkKeyItem(BaseModel):
    name: str
    api_key: str = ""
    error: str = ""


class BulkKeyResponse(BaseModel):
    items: List[BulkKeyItem] = []
