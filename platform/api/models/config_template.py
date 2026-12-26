from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class ConfigTemplateCreate(BaseModel):
    """配置模板（共享，不存 Key）。kind=agent 智能体模板 / operator 算子模板；
    params 的字段见 services/config_template_params.py。旧客户端只传旧字段时按智能体模板处理。"""
    name: str = "默认配置"
    kind: str = "agent"
    params: Optional[Dict[str, Any]] = None
    # 「复制为我的模板」：源模板 id。读接口给的 invite_code 是打码的，原样提交时按源模板换回原文
    copy_from: Optional[int] = None
    # 旧字段（老版本配置模板页）：params 为空时用它们生成
    harness_type: str = "openclaw"
    model_base_url: str = ""
    invite_code: str = "pangu"
    model_api_type: str = ""
    model_id: str = ""
    agents_json: str = "[]"
    image_name: str = ""
    code_repo_id: Optional[int] = None


class ConfigTemplateUpdate(BaseModel):
    name: Optional[str] = None
    params: Optional[Dict[str, Any]] = None
    harness_type: Optional[str] = None
    model_base_url: Optional[str] = None
    invite_code: Optional[str] = None
    model_api_type: Optional[str] = None
    model_id: Optional[str] = None
    agents_json: Optional[str] = None
    image_name: Optional[str] = None
    code_repo_id: Optional[int] = None


class ConfigTemplateInfo(BaseModel):
    id: int
    name: str = "默认配置"
    owner: str
    kind: str = "agent"
    params: Dict[str, Any] = Field(default_factory=dict)
    can_edit: bool = False
    is_default: int = 0
    harness_type: str = "openclaw"
    model_base_url: str = ""
    invite_code: str = "pangu"
    model_api_type: str = ""
    model_id: str = ""
    agents_json: str = "[]"
    image_name: str = ""
    code_repo_id: Optional[int] = None
    created_at: str = ""
    updated_at: str = ""
