# -*- coding: utf-8 -*-
"""看板 /api/stats 的响应模型。"""
from typing import Optional

from pydantic import BaseModel


class StatsSummary(BaseModel):
    instances_total: int = 0
    active: int = 0
    running: int = 0
    preparing: int = 0
    queued: int = 0
    # 本次统计窗口内有资源占用的用户数（区别于全部的 created_by 去重）
    active_users: int = 0
    # 资源池总量（各池之和）；未配置时为 0，前端显示「未配置」
    total_cpu: float = 0.0
    total_memory_gb: float = 0.0
    # 沙箱并发上限（各池节点数 × 单机可用沙箱数之和）；老格式池不贡献，为 0
    max_sandboxes: float = 0.0
    used_cpu: float = 0.0
    used_cpu_limit: float = 0.0
    used_memory_gb: float = 0.0
    used_memory_gb_limit: float = 0.0
    queued_cpu: float = 0.0
    queued_memory_gb: float = 0.0
    pods: int = 0


class StatusCount(BaseModel):
    status: str
    label: str
    count: int


class HarnessCount(BaseModel):
    harness_type: str
    count: int
    cpu: float = 0.0
    memory_gb: float = 0.0
    pods: int = 0


class SandboxTypeCount(BaseModel):
    sandbox_type: str
    count: int
    cpu: float = 0.0
    memory_gb: float = 0.0
    pods: int = 0
    inferred_count: int = 0


class SandboxSpecCount(BaseModel):
    """按单沙箱规格（cpu_request × memory_request）分的一组。"""
    cpu_request: float = 0.0
    memory_request: float = 0.0
    label: str = ""          # "2 核 / 6 GiB"，后端拼好，前端直接用
    count: int = 0
    pods: int = 0
    cpu: float = 0.0
    memory_gb: float = 0.0


class OsUsage(BaseModel):
    instances: int = 0
    pods: int = 0
    cpu: float = 0.0
    memory_gb: float = 0.0


class OsComparison(BaseModel):
    linux: OsUsage = OsUsage()
    windows: OsUsage = OsUsage()
    harmony_pc_x86: OsUsage = OsUsage()


class UserUsage(BaseModel):
    user: str
    instances: int = 0
    running: int = 0
    preparing: int = 0
    queued: int = 0
    pods: int = 0
    cpu: float = 0.0
    memory_gb: float = 0.0
    linux_cpu: float = 0.0
    windows_cpu: float = 0.0
    linux_memory_gb: float = 0.0
    windows_memory_gb: float = 0.0
    harmony_pc_x86_cpu: float = 0.0
    harmony_pc_x86_memory_gb: float = 0.0


class PoolGroup(BaseModel):
    """资源池里的一个机器组（resource_pools.yaml 的 groups 项 + 派生量）。"""
    name: str = ""
    nodes: float = 0.0                    # 机器台数
    cpu_per_node: float = 0.0
    memory_gb_per_node: float = 0.0
    max_sandboxes_per_node: float = 0.0   # 声明上限
    usable_sandboxes_per_node: float = 0.0  # min(上限, 核数)，实际可开数
    total_cpu: float = 0.0
    total_memory_gb: float = 0.0
    max_sandboxes: float = 0.0


class PoolUsageItem(BaseModel):
    namespace: str
    total_cpu: float = 0.0
    total_memory_gb: float = 0.0
    # 沙箱并发上限；0 表示该池没按机器组配置（老格式），前端显示「—」
    max_sandboxes: float = 0.0
    # 机器总台数与各机器组明细；老格式池为 0 / 空列表
    frames: float = 0.0
    groups: list[PoolGroup] = []
    used_cpu: float = 0.0
    used_memory_gb: float = 0.0
    queued_cpu: float = 0.0
    queued_memory_gb: float = 0.0
    pods: int = 0
    instances: int = 0
    configured: bool = True


class ProxyUsageItem(BaseModel):
    role: str                   # 主Agent / 用户模拟 / Evaluator
    host: str                   # 归并后的 IP；无配置时为「未配置」
    proxy_name: str = ""        # proxy_name.json 命中值，未登记为空
    baseurl: str = ""           # 归一化后的 URL，便于界面对照
    instances: int = 0
    pods: int = 0               # 并发沙箱数（负载口径）
    cpu: float = 0.0
    memory_gb: float = 0.0


class TrendPoint(BaseModel):
    ts: str
    used_cpu: float = 0.0
    used_memory_gb: float = 0.0
    running: int = 0
    pods: int = 0
    linux_cpu: float = 0.0
    windows_cpu: float = 0.0
    linux_memory_gb: float = 0.0
    windows_memory_gb: float = 0.0
    harmony_pc_x86_cpu: float = 0.0
    harmony_pc_x86_memory_gb: float = 0.0
    linux_pods: int = 0
    windows_pods: int = 0
    harmony_pc_x86_cpu: float = 0.0
    harmony_pc_x86_memory_gb: float = 0.0
    harmony_pc_x86_pods: int = 0


class Trend(BaseModel):
    # 目前只有按启停时间估算一种来源，保留字段便于以后接真实采样
    source: str = "estimated"
    bucket_seconds: int = 300
    truncated: bool = False     # 实例数过多时只重建最近 N 条，曲线可能偏低
    points: list[TrendPoint] = []


class StatsResponse(BaseModel):
    generated_at: str
    range_hours: int
    summary: StatsSummary
    status_distribution: list[StatusCount] = []
    harness_distribution: list[HarnessCount] = []
    sandbox_type_distribution: list[SandboxTypeCount] = []
    # 按单沙箱规格（cpu_request × memory_request）的分布，按沙箱数降序
    spec_distribution: list[SandboxSpecCount] = []
    os_resource_comparison: OsComparison = OsComparison()
    user_leaderboard: list[UserUsage] = []
    pool_usage: list[PoolUsageItem] = []
    # 模型请求打到哪台代理（按角色拆：主Agent / 用户模拟 / Evaluator）
    proxy_usage: list[ProxyUsageItem] = []
    trend: Trend = Trend()


# ---------------------------------------------------------------------------
# 任务统计（GET /api/stats/tasks）
# 口径与年度报告一致：成功 = status='任务成功'；有效口径额外剔除「快速失败」。
# ---------------------------------------------------------------------------

class TaskDailyStat(BaseModel):
    date: str
    tasks: int = 0
    ok: int = 0
    ok_rate: Optional[float] = None      # 全量成功率（%）
    eff_rate: Optional[float] = None     # 有效口径成功率（%），剔除快速失败
    env: int = 0                         # 执行前失败（沙箱/网关/下载/配置）
    zerotool: int = 0                    # 零工具调用失败
    fastfail: int = 0                    # env + zerotool
    graded: int = 0                      # 已分级轨迹（L0~L3）
    high: int = 0                        # L2+L3 高质量轨迹
    l3: int = 0                          # L3 完全完成


class TaskStatsSummary(BaseModel):
    tasks: int = 0
    ok: int = 0
    ok_rate: Optional[float] = None
    eff_rate: Optional[float] = None
    env: int = 0
    zerotool: int = 0
    fastfail: int = 0
    fastfail_pct: Optional[float] = None
    graded: int = 0
    high: int = 0
    l3: int = 0
    active_owners: int = 0               # 有任务执行的负责人数
    prev_ok_rate: Optional[float] = None # 单日视图：前一天的全程成功率
    ok_rate_delta: Optional[float] = None # 单日视图：较昨日（百分点）


class TaskHourlyStat(BaseModel):
    """单日视图的小时桶。"""
    hour: int = 0                        # 0-23
    label: str = ""                      # "00:00"
    tasks: int = 0
    ok: int = 0
    ok_rate: Optional[float] = None
    eff_rate: Optional[float] = None
    env: int = 0
    zerotool: int = 0
    fastfail: int = 0
    graded: int = 0
    high: int = 0
    l3: int = 0


class TaskFailureStat(BaseModel):
    """失败原因分布（按错误码聚合）。"""
    code: str = ""
    desc: str = ""
    count: int = 0
    pct: Optional[float] = None          # 占失败任务的百分比


class TaskOwnerStat(BaseModel):
    """负责人维度聚合（负责人任务统计 / 贡献排行）。"""
    owner: str = ""
    tasks: int = 0
    ok: int = 0
    ok_rate: Optional[float] = None
    high: int = 0
    l3: int = 0


class TaskStatsOptions(BaseModel):
    """筛选下拉选项。"""
    owners: list[str] = []
    harnesses: list[str] = []
    models: list[str] = []


class TaskStatsResponse(BaseModel):
    start: str
    end: str
    generated_at: str
    min_instance_tasks: int = 10
    granularity: str = "day"             # day | hour
    daily: list[TaskDailyStat] = []
    hourly: list[TaskHourlyStat] = []
    failures: list[TaskFailureStat] = []
    owners: list[TaskOwnerStat] = []
    summary: TaskStatsSummary = TaskStatsSummary()


