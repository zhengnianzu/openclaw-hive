import json
import os
from typing import List

from fastapi import APIRouter, Depends, HTTPException

from ..core.database import get_connection
from ..core.security import get_current_user, require_operator
from ..models.pipeline_template import (
    PipelineTemplateCreate,
    PipelineTemplateInfo,
    PipelineTemplateUpdate,
)
from ..services.pipeline_templates import (
    PipelineTemplateError,
    list_step_types,
    summarize_steps_jsonl,
    validate_steps,
)

router = APIRouter(prefix="/api/pipeline-templates", tags=["pipeline-templates"])


def _validate(steps) -> list[dict]:
    try:
        return validate_steps([s.model_dump() for s in steps])
    except PipelineTemplateError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _row_to_info(row) -> dict:
    d = dict(row)
    d["steps"] = json.loads(d.pop("steps_json") or "[]")
    d["enabled"] = bool(d.get("enabled", 1))
    d["created_at"] = str(d.get("created_at") or "")
    return d


@router.get("/step-types")
def get_step_types(user: dict = Depends(get_current_user)):
    """步骤类型定义：前端据 consumes 显示可覆盖的参数组，据 inputs/outputs 画连线。"""
    return list_step_types()


@router.get("", response_model=List[PipelineTemplateInfo])
def list_pipeline_templates(user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        rows = conn.execute("SELECT * FROM pipeline_templates ORDER BY created_at DESC").fetchall()
    return [_row_to_info(r) for r in rows]


@router.get("/{template_id}", response_model=PipelineTemplateInfo)
def get_pipeline_template(template_id: int, user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM pipeline_templates WHERE id = ?", (template_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="流水线模板不存在")
    return _row_to_info(row)


@router.post("", response_model=PipelineTemplateInfo)
def create_pipeline_template(req: PipelineTemplateCreate, user: dict = Depends(require_operator)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="模板名称不能为空")
    steps = _validate(req.steps)
    with get_connection() as conn:
        if conn.execute("SELECT 1 FROM pipeline_templates WHERE name = ?", (name,)).fetchone():
            raise HTTPException(status_code=400, detail=f"流水线模板 {name} 已存在")
        cur = conn.execute(
            "INSERT INTO pipeline_templates (name, description, steps_json, created_by) VALUES (?, ?, ?, ?)",
            (name, req.description.strip(), json.dumps(steps, ensure_ascii=False), user.get("username", "")),
        )
        row = conn.execute("SELECT * FROM pipeline_templates WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_info(row)


@router.put("/{template_id}", response_model=PipelineTemplateInfo)
def update_pipeline_template(template_id: int, req: PipelineTemplateUpdate,
                             user: dict = Depends(require_operator)):
    sets, params = [], []
    if req.description is not None:
        sets.append("description = ?")
        params.append(req.description.strip())
    if req.steps is not None:
        sets.append("steps_json = ?")
        params.append(json.dumps(_validate(req.steps), ensure_ascii=False))
    if req.enabled is not None:
        sets.append("enabled = ?")
        params.append(1 if req.enabled else 0)
    with get_connection() as conn:
        if not conn.execute("SELECT 1 FROM pipeline_templates WHERE id = ?", (template_id,)).fetchone():
            raise HTTPException(status_code=404, detail="流水线模板不存在")
        if sets:
            sets.append("updated_at = CURRENT_TIMESTAMP")
            conn.execute(f"UPDATE pipeline_templates SET {', '.join(sets)} WHERE id = ?",
                         (*params, template_id))
        row = conn.execute("SELECT * FROM pipeline_templates WHERE id = ?", (template_id,)).fetchone()
    return _row_to_info(row)


@router.delete("/{template_id}")
def delete_pipeline_template(template_id: int, user: dict = Depends(require_operator)):
    # 存量实例在 create_params 里有展开后的快照，删除模板不影响它们。
    with get_connection() as conn:
        cur = conn.execute("DELETE FROM pipeline_templates WHERE id = ?", (template_id,))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="流水线模板不存在")
    return {"detail": "已删除"}


# 实例按步漏斗挂在实例路由下，路径与 /api/instances/{id}/... 其余接口一致。
instance_router = APIRouter(prefix="/api/instances", tags=["pipeline-templates"])


@instance_router.get("/{instance_id}/steps")
def get_instance_steps(instance_id: str, user: dict = Depends(get_current_user)):
    """按步汇总实例输出目录下的 steps.jsonl（hive 每个样本每步追加一行）。

    未启用流水线的实例返回 enabled=false。只读文件，不入库：一期数据量小（样本数×步数行），
    入库同步留到需要跨实例统计时再做。
    """
    from .instances import _get_output_dir

    with get_connection() as conn:
        row = conn.execute("SELECT config_path, create_params FROM task_instances WHERE id = ?",
                           (instance_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="实例不存在")
    create_params = json.loads(row["create_params"] or "{}")
    pipeline = create_params.get("pipeline") or {}
    step_ids = [s.get("id") for s in pipeline.get("steps") or []]
    if not step_ids:
        return {"enabled": False, "steps": []}
    path = os.path.join(_get_output_dir(row["config_path"]), "steps.jsonl")
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    return {"enabled": True, "template": create_params.get("pipeline_template_name", ""),
            "steps": summarize_steps_jsonl(lines, step_ids),
            "config": _step_configs(pipeline.get("steps") or [], create_params.get("code_repo_id"))}


def _step_configs(steps: list, first_repo_id) -> list[dict]:
    """每步用的代码仓 / 入口 / input 版本（建实例时的快照），供实例详情展示。"""
    repo_ids = set()
    for idx, s in enumerate(steps):
        rid = s.get("code_repo_id") or (s.get("extra_config") or {}).get("repo_id") or (first_repo_id if idx == 0 else None)
        if rid:
            repo_ids.add(int(rid))
    names = {}
    if repo_ids:
        marks = ",".join("?" * len(repo_ids))
        with get_connection() as conn:
            names = {r["id"]: f"{r['name']} / {r['version']}" for r in conn.execute(
                f"SELECT id, name, version FROM code_repos WHERE id IN ({marks})", tuple(repo_ids)).fetchall()}
    out = []
    for idx, s in enumerate(steps):
        code = s.get("code") or {}
        extra = s.get("extra_config") or {}
        rid = s.get("code_repo_id") or extra.get("repo_id") or (first_repo_id if idx == 0 else None)
        out.append({
            "id": s.get("id"), "type": s.get("type"), "sandbox": s.get("sandbox"),
            "code_repo_id": rid, "code_repo": names.get(int(rid), f"#{rid}") if rid else "",
            "same_as": code.get("same_as") or "",
            "main_python_file": code.get("main_python_file") or "",
            "input_version": extra.get("version"),
        })
    return out
