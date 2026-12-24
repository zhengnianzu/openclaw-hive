from typing import Any, Optional

from pydantic import BaseModel


SEVERITIES = ("P0", "P1", "P2")
CATEGORIES = ("缺陷", "配置", "环境", "数据", "需求", "其他")
ROOT_CAUSE_CATEGORIES = ("代码缺陷", "配置错误", "环境/依赖", "数据问题", "流程/人为", "外部依赖", "未查明")

STATUS_LABELS = {
    "open": "待受理",
    "triaged": "已定性",
    "in_progress": "处理中",
    "resolved": "待验证",
    "verified": "已解决",
    "closed": "已关闭",
    "rejected": "不予处理",
    "duplicate": "重复",
}

# 允许的状态流转。进入 resolved 需要 root_cause + resolution；进入 closed 必须先完成复盘。
TRANSITIONS = {
    "open": ["triaged", "in_progress", "verified", "rejected", "duplicate"],
    "triaged": ["in_progress", "verified", "rejected", "duplicate"],
    "in_progress": ["resolved", "verified", "duplicate"],
    "resolved": ["verified", "in_progress"],
    "verified": ["closed", "in_progress"],
    "closed": ["open"],
    "rejected": ["open"],
    "duplicate": ["open"],
}

SOURCE_LABELS = {"manual": "手动", "task": "任务", "instance": "实例"}


class IssueCreate(BaseModel):
    title: str
    description: str = ""
    source: str = "manual"
    task_id: str = ""
    instance_id: str = ""
    severity: str = "P1"
    category: str = "缺陷"
    impact: str = ""
    assignee: str = ""
    owner: str = ""
    collaborators: list[str] = []
    use_oncall: bool = True      # assignee 为空且 use_oncall=True 时带入当前值班人


class IssueUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    severity: Optional[str] = None
    category: Optional[str] = None
    impact: Optional[str] = None
    root_cause_category: Optional[str] = None
    task_id: Optional[str] = None
    instance_id: Optional[str] = None


class IssueAssign(BaseModel):
    assignee: Optional[str] = None
    owner: Optional[str] = None
    collaborators: Optional[list[str]] = None


class IssueTransition(BaseModel):
    to_status: str
    note: str = ""
    root_cause: str = ""
    resolution: str = ""


class IssueCommentCreate(BaseModel):
    content: str
    is_internal: bool = False


class IssueRetrospective(BaseModel):
    root_cause_category: str = ""
    root_cause: str = ""
    resolution: str = ""
    prevention: str = ""
    retrospective: str = ""
    action_items: list[dict[str, Any]] = []
    complete: bool = False


class IssueFromInstance(BaseModel):
    instance_id: str
    title: str = ""
    description: str = ""
    severity: str = "P1"
    category: str = "缺陷"
    impact: str = ""
    assignee: str = ""


class OncallCreate(BaseModel):
    username: str
    role: str = "值班"
    start_date: str
    end_date: str
    note: str = ""


class IssueInfo(BaseModel):
    id: int
    code: str
    title: str
    description: str = ""
    source: str = "manual"
    task_id: str = ""
    instance_id: str = ""
    reporter: str = ""
    severity: str = "P1"
    category: str = "缺陷"
    impact: str = ""
    root_cause_category: str = ""
    assignee: str = ""
    owner: str = ""
    collaborators: list[str] = []
    oncall_username: str = ""
    status: str = "open"
    root_cause: str = ""
    resolution: str = ""
    action_items: list[dict[str, Any]] = []
    prevention: str = ""
    retrospective: str = ""
    resolved_at: Optional[str] = None
    verified_at: Optional[str] = None
    closed_at: Optional[str] = None
    retro_completed_at: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class IssueListItem(BaseModel):
    id: int
    code: str
    title: str
    source: str = "manual"
    task_id: str = ""
    instance_id: str = ""
    reporter: str = ""
    severity: str = "P1"
    category: str = "缺陷"
    assignee: str = ""
    oncall_username: str = ""
    status: str = "open"
    retro_completed: bool = False
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class IssueList(BaseModel):
    items: list[IssueListItem]
    total: int
    page: int
    page_size: int


class IssueCommentInfo(BaseModel):
    id: int
    issue_id: int
    author: str = ""
    content: str
    is_internal: int = 0
    created_at: Optional[str] = None


class IssueHistoryInfo(BaseModel):
    id: int
    issue_id: int
    from_status: str = ""
    to_status: str
    operator: str = ""
    note: str = ""
    created_at: Optional[str] = None


class IssueDetail(IssueInfo):
    comments: list[IssueCommentInfo] = []
    histories: list[IssueHistoryInfo] = []


class OncallInfo(BaseModel):
    id: int
    username: str
    role: str = "值班"
    start_date: str
    end_date: str
    note: str = ""
    created_by: str = ""
    created_at: Optional[str] = None
