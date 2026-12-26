from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, Field


class PipelineStep(BaseModel):
    """模板里的一个步骤。字段含义见 services/pipeline_templates.validate_steps。"""
    id: str = ""
    type: str
    sandbox: str = ""                 # 留空 = 步骤类型的默认值（rollout=new, reformat=reuse）
    # 覆盖新建任务页的 S/H/C 组参数；T 组（测试集、OBS 路径、并发…）不可覆盖，明文 key 不可保存。
    overrides: Dict[str, Any] = Field(default_factory=dict)
    # 可选：YAML 映射文本形式的额外覆盖项（模板页「其它覆盖」），与 overrides 合并，overrides 优先。
    overrides_yaml: str = ""
    # 已废弃：步骤参数改为代码管理里的 input.yaml 版本（overrides.input_version）。
    # 字段保留只为接住老客户端的请求，validate_steps 会丢弃它。
    params: Union[Dict[str, Any], str] = Field(default_factory=dict)
    inputs: Dict[str, str] = Field(default_factory=dict)   # 留空 = 步骤类型的默认连线
    max_concurrency: int = 0
    on_reject: str = "stop"
    # 非第一阶段的智能体节点：导入哪些上游阶段节点的结果。None = 上一阶段；[] = 不导入。
    imports: Optional[List[str]] = None


class PipelineTemplateCreate(BaseModel):
    name: str
    description: str = ""
    steps: List[PipelineStep]


class PipelineTemplateUpdate(BaseModel):
    description: Optional[str] = None
    steps: Optional[List[PipelineStep]] = None
    enabled: Optional[bool] = None


class PipelineTemplateInfo(BaseModel):
    id: int
    name: str
    description: str = ""
    steps: List[Dict[str, Any]]
    enabled: bool = True
    created_at: str
    created_by: str = ""
    updated_at: Optional[str] = None


class PipelineRunCreate(BaseModel):
    """新建流水线任务。base = 新建任务页的公共参数（InstanceCreate 字段），
    nodes = {智能体节点 id: 按节点填的值（结果路径、key、模型 / 镜像覆盖…）}。"""
    template_id: int
    base: Dict[str, Any]
    nodes: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
