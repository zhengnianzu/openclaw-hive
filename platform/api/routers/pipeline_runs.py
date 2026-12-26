"""流水线任务（多节点流水线）接口与推进。

纯逻辑（参数解析、结果读取、脱敏）在 services/pipeline_runs.py；这里负责建 / 启 / 停阶段实例，
复用 routers/instances.py 的 create_instance_impl / start_instance / stop_instance。

推进：后台刷新循环（instances.background_cache_refresher，只在 leader worker 跑）每轮调 tick()，
对 running 的 run 看当前阶段实例：
  - 还在跑 → 等；
  - completed / finished 且进程已退出 → 下一阶段（include = 本阶段通过的样本），最后一阶段则 run 结束；
  - failed / stopped → run 置 failed / stopped，等用户续跑。
抢占：current_stage 用 UPDATE ... WHERE current_stage=? AND status='running' 推进，
建实例的接口与推进不会重复建同一阶段（新建 / 续跑期间 run 是 pending，tick 不碰）。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

from ..core.database import get_connection
from ..core.security import get_current_user, require_operator
from ..models.instance import InstanceCreate
from ..models.pipeline_template import PipelineRunCreate
from ..services import pipeline_runs as pr
from ..services import pipeline_templates as pt
from ..services.secrets import mask_create_params
from . import harness_meta

router = APIRouter(prefix="/api/pipeline-runs", tags=["pipeline-runs"])

_STAGE_ACTIVE = ("created", "queued", "preparing", "running")


def _now() -> str:
    return datetime.now().isoformat()


def _instances():
    # 延迟导入：instances.py 的后台循环反过来会 import 本模块
    from . import instances
    return instances


def _get_run(run_id: int) -> dict:
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM pipeline_runs WHERE id = ?", (run_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="流水线任务不存在")
    return dict(row)


def _stage_instance(run_id: int, stage: int) -> Optional[dict]:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM task_instances WHERE pipeline_run_id = ? AND pipeline_stage = ? "
            "ORDER BY created_at DESC LIMIT 1", (run_id, stage)).fetchone()
    return dict(row) if row else None


def _stage_states(run: dict, params: dict) -> list[dict]:
    inst_mod = _instances()
    out = []
    for k, st in enumerate(params.get("stages") or []):
        inst = _stage_instance(run["id"], k)
        item = {
            "stage": k, "head": st["head"], "step_ids": st.get("step_ids") or [],
            "imports": st.get("imports") or [],
            "harness_type": (st.get("request") or {}).get("harness_type") or "",
            "traj_save_path": (st.get("request") or {}).get("traj_save_path") or "",
            "instance_id": None, "instance_seq": None, "status": None,
            "total": 0, "passed": 0, "failed": 0, "error_summary": "",
        }
        if inst:
            out_dir = inst_mod._get_output_dir(inst["config_path"])
            item.update({
                "instance_id": inst["id"], "instance_seq": inst.get("seq"),
                "status": inst["status"], "total": int(inst.get("total_tasks") or 0),
                "passed": len(pr.stage_passed(out_dir)),
                "failed": len(pr.read_lines(os.path.join(out_dir, "failed.jsonl"))),
                "error_summary": inst.get("error_summary") or "",
                "pid_alive": bool(inst.get("pid")) and inst_mod._is_pid_running(inst.get("pid")),
            })
        out.append(item)
    return out


def _set_run(run_id: int, *, where_status: Optional[tuple] = None, **fields) -> bool:
    fields["updated_at"] = _now()
    sets = ", ".join(f"{k} = ?" for k in fields)
    sql = f"UPDATE pipeline_runs SET {sets} WHERE id = ?"
    args = [*fields.values(), run_id]
    if where_status:
        sql += f" AND status IN ({','.join('?' * len(where_status))})"
        args += list(where_status)
    with get_connection() as conn:
        return conn.execute(sql, args).rowcount > 0


def _reset_failed_record(config_path: str) -> None:
    """重启阶段实例前清空 failed.jsonl。

    hive 启动后自己也会删（run_tasks 的非 run_failed 分支），但那之前状态同步会拿
    「旧 failed + 新 complete >= total」把正在跑的实例判成 finished，流水线就会提前推进。
    """
    path = os.path.join(_instances()._get_output_dir(config_path), "failed.jsonl")
    if os.path.exists(path):
        open(path, "w").close()


async def _launch_stage(run: dict, params: dict, k: int) -> str:
    """建（或重启）阶段 k 的实例并启动。返回实例 id。失败抛异常，由调用方把 run 置 failed。"""
    inst_mod = _instances()
    stage = params["stages"][k]
    include = None
    imports = []
    if k > 0:
        prev = _stage_instance(run["id"], k - 1)
        if not prev:
            raise pr.PipelineRunError(f"阶段 {k} 的实例不存在")
        include = pr.stage_passed(inst_mod._get_output_dir(prev["config_path"]))
        heads = [s["head"] for s in params["stages"]]
        for name in stage.get("imports") or []:
            up = _stage_instance(run["id"], heads.index(name))
            if not up:
                raise pr.PipelineRunError(f"导入的上游节点 {name} 还没有实例")
            imports.append({"name": name, "obs_root": pr.stage_obs_root(up["config_path"])})

    inst = _stage_instance(run["id"], k)
    if inst:
        if include is not None:
            inst_mod.write_include_list(inst["config_path"], include)
        _reset_failed_record(inst["config_path"])
        instance_id = inst["id"]
    else:
        req = InstanceCreate(**stage["request"])
        info = await inst_mod.create_instance_impl(
            req, created_by=run.get("created_by") or "",
            pipeline_stage={
                "run_id": run["id"], "stage": k, "template_name": run.get("template_name") or "",
                "steps": stage["steps"], "imports": imports, "include": include,
            })
        instance_id = info.id
    await inst_mod.start_instance(instance_id, user={})
    return instance_id


def _error_text(e: Exception) -> str:
    detail = getattr(e, "detail", None)
    return str(detail if detail is not None else e)[:1000]


async def advance_run(run: dict) -> None:
    """看一眼 running 的 run 当前阶段，必要时推进。幂等，可重复调用。"""
    params = pr.load_params(run)
    stages = params.get("stages") or []
    k = int(run.get("current_stage") or 0)
    if k >= len(stages):
        return
    inst = _stage_instance(run["id"], k)
    if not inst:
        # 推进时抢到了阶段号但建实例前进程退出：补建
        try:
            await _launch_stage(run, params, k)
        except Exception as e:
            _set_run(run["id"], where_status=("running",), status="failed",
                     error=f"阶段 {k + 1}（{stages[k]['head']}）启动失败: {_error_text(e)}")
        return
    status = inst["status"]
    if status in _STAGE_ACTIVE:
        if status == "created":
            # 建好但没启动成功（例如启动时后端重启），再启动一次
            try:
                await _instances().start_instance(inst["id"], user={})
            except Exception:
                pass
        return
    head = stages[k]["head"]
    if status == "stopped":
        _set_run(run["id"], where_status=("running",), status="stopped",
                 error=f"阶段 {k + 1}（{head}）实例已停止")
        return
    if status == "failed":
        _set_run(run["id"], where_status=("running",), status="failed",
                 error=f"阶段 {k + 1}（{head}）实例失败: {inst.get('error_summary') or ''}".rstrip(": "))
        return
    if status not in ("completed", "finished"):
        return
    if inst.get("pid") and _instances()._is_pid_running(inst.get("pid")):
        return  # 状态同步判完了但进程还在收尾（上传 complete 记录等），等它退出

    states = _stage_states(run, params)
    if k == len(stages) - 1:
        _set_run(run["id"], where_status=("running",),
                 status=pr.run_summary_status(states), error="")
        return
    if not states[k]["passed"]:
        _set_run(run["id"], where_status=("running",), status="failed",
                 error=f"阶段 {k + 1}（{head}）没有通过的样本，后续阶段不再执行")
        return
    # 抢占推进：多个调用方同时到这里时只有一个能把 current_stage 从 k 改成 k+1
    with get_connection() as conn:
        claimed = conn.execute(
            "UPDATE pipeline_runs SET current_stage = ?, updated_at = ? "
            "WHERE id = ? AND current_stage = ? AND status = 'running'",
            (k + 1, _now(), run["id"], k)).rowcount > 0
    if not claimed:
        return
    try:
        await _launch_stage(run, params, k + 1)
    except Exception as e:
        _set_run(run["id"], where_status=("running",), status="failed",
                 error=f"阶段 {k + 2}（{stages[k + 1]['head']}）启动失败: {_error_text(e)}")


async def tick() -> None:
    """后台循环每轮调用：推进所有 running 的流水线任务。"""
    try:
        with get_connection() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM pipeline_runs WHERE status = 'running'").fetchall()]
    except Exception:
        return
    for run in rows:
        try:
            await advance_run(run)
        except Exception as e:
            print(f"[pipeline-run] 推进 #{run['id']} 出错: {e}")


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------

def _run_info(run: dict, with_params: bool = False) -> dict:
    params = pr.load_params(run)
    states = _stage_states(run, params)
    info = {k: run.get(k) for k in ("id", "name", "template_id", "template_name", "status",
                                    "current_stage", "error", "created_by")}
    info["created_at"] = str(run.get("created_at") or "")
    info["updated_at"] = str(run.get("updated_at") or "")
    info["stages"] = states
    info["dataset_total"] = states[0]["total"] if states else 0
    if with_params:
        info["params"] = pr.masked_params(params)
    return info


@router.get("/preview")
def preview_template(template_id: int, user: dict = Depends(get_current_user)):
    """启动页用：模板各步合并配置模板后的值（节点弹窗的预填值），以及每步引用的模板名。"""
    try:
        with get_connection() as conn:
            tpl, steps = pt.load_template_steps(conn, template_id)
            resolved = pt.resolve_step_templates(conn, steps)
            ids = {(s.get("overrides") or {}).get(pt.CONFIG_TEMPLATE_FIELD) for s in steps} - {None}
            names = {r["id"]: r["name"] for r in conn.execute(
                f"SELECT id, name FROM config_templates WHERE id IN ({','.join('?' * len(ids)) or 'NULL'})",
                tuple(ids)).fetchall()} if ids else {}
    except pt.PipelineTemplateError as e:
        raise HTTPException(status_code=400, detail=str(e))
    for s in resolved:
        tid = (s.get("overrides") or {}).get(pt.CONFIG_TEMPLATE_FIELD)
        s["config_template_name"] = names.get(tid, "") if tid else ""
        if pt.TEMPLATE_REQUEST in s:
            # invite_code 打码；节点弹窗原样提交回来时 plan_stages 按模板换回原文
            s[pt.TEMPLATE_REQUEST] = mask_create_params(s[pt.TEMPLATE_REQUEST])
    return {"template": {"id": tpl["id"], "name": tpl["name"]},
            "stages": [[s["id"] for s in st] for st in pt.split_stages(resolved)],
            "steps": resolved}


@router.post("")
async def create_run(req: PipelineRunCreate, user: dict = Depends(require_operator)):
    try:
        with get_connection() as conn:
            tpl, steps = pt.load_template_steps(conn, req.template_id)
            steps = pt.resolve_step_templates(conn, steps)
        stages = pr.plan_stages(steps, req.base, req.nodes, traj_prefix_of=harness_meta.traj_prefix)
        for st in stages:
            InstanceCreate(**st["request"])      # 提前校验，免得后面阶段建实例时才报错
    except (pt.PipelineTemplateError, pr.PipelineRunError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ValueError as e:                       # pydantic ValidationError
        raise HTTPException(status_code=400, detail=f"参数不合法: {e}")

    params = {"base": req.base, "nodes": req.nodes, "stages": stages}
    now = _now()
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO pipeline_runs (name, template_id, template_name, params_json, status, "
            "current_stage, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, ?)",
            (str(req.base.get("name") or ""), tpl["id"], tpl["name"],
             json.dumps(params, ensure_ascii=False), user["username"], now, now))
        run_id = cur.lastrowid
    run = _get_run(run_id)
    try:
        await _launch_stage(run, params, 0)
    except Exception as e:
        _set_run(run_id, status="failed", error=f"阶段 1（{stages[0]['head']}）启动失败: {_error_text(e)}")
        raise HTTPException(status_code=400, detail=_error_text(e))
    _set_run(run_id, where_status=("pending",), status="running")
    return _run_info(_get_run(run_id))


@router.get("")
def list_runs(user: dict = Depends(get_current_user)):
    with get_connection() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT 500").fetchall()]
    return [_run_info(r) for r in rows]


@router.get("/{run_id}")
def get_run(run_id: int, user: dict = Depends(get_current_user)):
    return _run_info(_get_run(run_id), with_params=True)


@router.post("/{run_id}/resume")
async def resume_run(run_id: int, user: dict = Depends(require_operator)):
    """续跑：从第一个还有未通过样本的阶段重启，已全部通过的阶段跳过。
    重启的阶段实例跳过 complete.jsonl 里的样本，样本内已通过的步骤由 hive 步骤级续跑跳过；
    它跑完后下游阶段按新的通过名单重新生成 include.jsonl 再重启。"""
    run = _get_run(run_id)
    params = pr.load_params(run)
    states = _stage_states(run, params)
    k = pr.first_unfinished_stage(states)
    if k is None:
        raise HTTPException(status_code=400, detail="所有阶段的样本都已通过，没有需要续跑的")
    if any(s["status"] in _STAGE_ACTIVE for s in states):
        raise HTTPException(status_code=400, detail="还有阶段实例在运行或排队，请等它结束或先停止")
    if not _set_run(run_id, where_status=pr.RUN_RESUMABLE, status="pending", current_stage=k, error=""):
        raise HTTPException(status_code=400, detail=f"当前状态 {run['status']} 不能续跑")
    run = _get_run(run_id)
    try:
        await _launch_stage(run, params, k)
    except Exception as e:
        _set_run(run_id, status="failed",
                 error=f"阶段 {k + 1}（{params['stages'][k]['head']}）启动失败: {_error_text(e)}")
        raise HTTPException(status_code=400, detail=_error_text(e))
    _set_run(run_id, where_status=("pending",), status="running")
    return _run_info(_get_run(run_id))


@router.post("/{run_id}/stop")
async def stop_run(run_id: int, user: dict = Depends(require_operator)):
    run = _get_run(run_id)
    if not _set_run(run_id, where_status=pr.RUN_ACTIVE, status="stopped", error="用户停止"):
        raise HTTPException(status_code=400, detail=f"当前状态 {run['status']} 不能停止")
    inst = _stage_instance(run_id, int(run.get("current_stage") or 0))
    if inst and inst["status"] in _STAGE_ACTIVE:
        await _instances().stop_instance(inst["id"], user={})
    return _run_info(_get_run(run_id))
