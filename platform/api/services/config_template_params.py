"""配置模板的内容（params_json）：字段清单、去 Key、旧列兼容、展开。

两类模板（config_templates.kind）：
  agent     智能体模板：新建任务页四个页签（OBS配置 / Harness配置 / 用户模拟配置 / 高级配置）
            加顶部的 harness 类型 / 配置方案 / 配置版本。流水线的智能体节点引用它。
  operator  算子模板：只有高级配置（代码仓、input 版本、入口、超时、环境变量、reject 策略）
            和规则勾选（rules，按步骤类型的 params_schema 校验）。reformat 等 reuse 步骤引用它。

模板是共享资源，一律不存 Key：保存时剥掉明文 key 字段、agents[].api_key 和名字像密钥的环境变量值。
任务级参数（名称、任务标识、样本范围、并发、队列、结果路径…）也不进模板，在启动时填。
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional

KIND_AGENT = "agent"
KIND_OPERATOR = "operator"
KINDS = (KIND_AGENT, KIND_OPERATOR)

# 智能体模板：按页签分组（前端按这个顺序渲染）
AGENT_GROUPS: dict[str, tuple[str, ...]] = {
    "top": ("harness_type", "harness_config_id", "harness_config_version_id"),
    "obs": ("skill_dir", "default_skills", "agent_dir", "user_config_dir", "user_profile_dir"),
    "harness": ("model_base_url", "model_api_type", "model_id", "invite_code", "proxy_enable",
                "suffix_api_keys", "api_wait_enabled", "serper_api_url", "image_reading",
                "vl_api_url", "vl_model_id", "user_proxy_model_name", "user_proxy_base_url"),
    "agents": ("agents",),
    "advanced": ("max_ttl_second", "sandbox_config_id", "image_name", "code_repo_id",
                 "input_version", "extra_envs"),
}
AGENT_FIELDS = tuple(f for fs in AGENT_GROUPS.values() for f in fs)
# 不在 InstanceCreate 上、展开成流水线步骤覆盖项的字段
AGENT_STEP_FIELDS = ("input_version",)

OPERATOR_FIELDS = ("step_type", "code_repo_id", "input_version", "main_python_file", "timeout",
                   "step_env", "on_reject", "rules")

SECRET_FIELDS = ("model_api_key", "serper_api_key", "vl_api_key", "user_proxy_api_key")
_SECRET_ENV_RE = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD", re.I)

# 旧列 ↔ params 的对应（旧列保留给只读 id/name 的老代码和列表展示）
LEGACY_COLUMNS = ("harness_type", "model_base_url", "invite_code", "model_api_type", "model_id",
                  "image_name", "code_repo_id")


class ConfigTemplateError(ValueError):
    """模板内容不合法。路由层转成 400。"""


def strip_secrets(params: Mapping[str, Any]) -> dict:
    """去掉所有 Key：明文 key 字段、agents[].api_key(s)、名字像密钥的环境变量值。"""
    out = {k: v for k, v in dict(params).items() if k not in SECRET_FIELDS}
    if isinstance(out.get("agents"), list):
        out["agents"] = [
            {k: v for k, v in a.items() if k not in ("api_key", "api_keys")}
            for a in out["agents"] if isinstance(a, Mapping)
        ]
    if isinstance(out.get("extra_envs"), list):
        envs = []
        for e in out["extra_envs"]:
            if not isinstance(e, Mapping) or not str(e.get("name") or "").strip():
                continue
            name = str(e["name"]).strip()
            envs.append({"name": name, "value": "" if _SECRET_ENV_RE.search(name) else str(e.get("value") or "")})
        out["extra_envs"] = envs
    return out


def _empty(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


def normalize(kind: str, params: Any) -> dict:
    """校验并规范化模板内容：只留本类模板的字段、去空值、去 Key。"""
    if kind not in KINDS:
        raise ConfigTemplateError(f"模板类型只能是 {KINDS}，收到 {kind!r}")
    if not isinstance(params, Mapping):
        raise ConfigTemplateError("params 必须是对象")
    params = strip_secrets(params)
    allowed = AGENT_FIELDS if kind == KIND_AGENT else OPERATOR_FIELDS
    unknown = sorted(k for k in params if k not in allowed and not _empty(params[k]))
    if unknown:
        raise ConfigTemplateError(f"{'智能体' if kind == KIND_AGENT else '算子'}模板不能包含 {unknown}")
    out = {k: params[k] for k in allowed if k in params and not _empty(params[k])}
    if kind == KIND_OPERATOR:
        from . import pipeline_templates as pt

        step_type = str(out.get("step_type") or "reformat")
        st = pt.STEP_TYPES.get(step_type)
        if not st or st["harness_start"] or "reuse" not in st["sandbox"]["allowed"]:
            raise ConfigTemplateError(f"算子模板的步骤类型不合法: {step_type!r}")
        out["step_type"] = step_type
        label = f"算子模板（{step_type}）"
        # 与流水线节点覆盖项同一套校验（timeout / step_env / input_version / rules）
        checked = pt._check_overrides({k: v for k, v in out.items() if k not in ("step_type", "on_reject")},
                                      st, "reuse", label)
        out = {"step_type": step_type, **checked,
               **({"on_reject": out["on_reject"]} if out.get("on_reject") else {})}
        if out.get("on_reject") not in (None, "stop", "continue"):
            raise ConfigTemplateError(f"{label}.on_reject 只能是 stop 或 continue")
    return out


def from_legacy_row(row: Mapping) -> dict:
    """老模板（只有旧列）→ 智能体模板 params。"""
    params = {k: row.get(k) for k in LEGACY_COLUMNS}
    try:
        agents = json.loads(row.get("agents_json") or "[]")
    except ValueError:
        agents = []
    if isinstance(agents, list) and agents:
        params["agents"] = agents
    return normalize(KIND_AGENT, {k: v for k, v in params.items() if not _empty(v)})


def legacy_columns(kind: str, params: Mapping) -> dict:
    """params → 旧列的值（保存时同步写入）。"""
    cols = {k: params.get(k) for k in LEGACY_COLUMNS}
    cols = {k: ("" if v is None and k != "code_repo_id" else v) for k, v in cols.items()}
    if kind == KIND_OPERATOR:
        cols["harness_type"] = "common"
    if not cols.get("harness_type"):
        cols["harness_type"] = "openclaw"
    cols["agents_json"] = json.dumps(params.get("agents") or [], ensure_ascii=False)
    return cols


def load_params(row: Mapping) -> dict:
    """库里一行 → params（params_json 缺失的老行按旧列生成）。"""
    raw = row.get("params_json")
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    return from_legacy_row(row)


def resolve(conn, template_id: Optional[int], *, expect: str, step_type: str = "") -> tuple[dict, dict]:
    """展开模板，返回 (InstanceCreate 字段, 流水线步骤覆盖项)。

    expect：引用方需要的类型（智能体节点要 agent，reuse 步骤要 operator）；
    step_type：reuse 步骤的类型，算子模板的 step_type 必须一致。
    """
    if not template_id:
        return {}, {}
    row = conn.execute("SELECT * FROM config_templates WHERE id = ?", (int(template_id),)).fetchone()
    if not row:
        raise ConfigTemplateError(f"配置模板不存在: {template_id}")
    row = dict(row)
    kind = row.get("kind") or KIND_AGENT
    if kind != expect:
        want = "智能体模板" if expect == KIND_AGENT else "算子模板"
        raise ConfigTemplateError(f"配置模板「{row['name']}」不是{want}")
    params = strip_secrets(load_params(row))
    if kind == KIND_OPERATOR:
        if step_type and params.get("step_type", "reformat") != step_type:
            raise ConfigTemplateError(
                f"算子模板「{row['name']}」是给 {params.get('step_type')} 用的，不能用在 {step_type} 步骤")
        return {}, {k: v for k, v in params.items() if k != "step_type"}
    req = {k: v for k, v in params.items() if k not in AGENT_STEP_FIELDS}
    step = {k: params[k] for k in AGENT_STEP_FIELDS if k in params}
    return req, step
