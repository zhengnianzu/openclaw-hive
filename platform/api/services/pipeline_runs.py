"""流水线任务（多节点流水线）：纯逻辑部分。

一个流水线任务 = 按阶段串起来的多个普通实例。模板里每个 sandbox: new 的智能体节点开一个阶段
（见 pipeline_templates.split_stages），阶段 k 跑完后，阶段 k+1 只跑阶段 k 通过的样本
（include.jsonl = 阶段 k 的 complete.jsonl），并按 imports 把上游阶段该样本的 OBS 结果下载进沙箱。

这里只放不碰实例生命周期的部分：启动参数解析成每阶段的 InstanceCreate、读阶段实例的结果、
读接口脱敏。建 / 启 / 停实例与推进在 routers/pipeline_runs.py（要调 routers/instances.py）。

params_json 结构：
  {"base": 启动页公共参数, "nodes": {节点id: 启动页按节点填的值},
   "stages": [{"head": 节点id, "step_ids": [...], "steps": [...], "imports": [节点id],
               "request": InstanceCreate dict}]}
"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping, Optional

from . import pipeline_templates as pt
from .secrets import mask_create_params

RUN_ACTIVE = ("pending", "running")
# completed：每个阶段的样本全部通过；finished：跑完了但有阶段存在失败样本（可续跑）
RUN_TERMINAL = ("completed", "finished", "failed", "stopped")
RUN_RESUMABLE = ("finished", "failed", "stopped")

# 启动页按节点能填的字段：结果路径 + key + S/H/C（模型、镜像、harness 方案、代码仓…）
NODE_FIELDS = (
    {"traj_save_path"} | set(pt.SECRET_FIELDS)
    | {f for g in (pt.GROUP_S, pt.GROUP_H, pt.GROUP_C) for f in pt.PARAM_GROUPS[g]}
) - {"main_python_file", "timeout", "step_env", "input_version"}

# 公共参数里不该出现的东西：流水线自己管
_BASE_DROP = ("pipeline_template_id", "copy_complete_from", "traj_save_path")


class PipelineRunError(ValueError):
    """启动参数不合法。路由层转成 400。"""


def plan_stages(
    steps: list[dict],
    base: Mapping[str, Any],
    nodes: Mapping[str, Mapping[str, Any]],
    *,
    config_template_of,
    traj_prefix_of,
) -> list[dict]:
    """模板 steps + 启动页参数 → 每阶段的 {head, step_ids, steps, imports, request}。

    request 的合并顺序（后者覆盖前者）：启动页公共参数 → 配置模板 → 节点字段（模板）→ 启动页按节点填的值。
    启动页的节点侧栏是用「配置模板 + 节点字段」预填的，用户在侧栏里改了就以侧栏为准。
    config_template_of(id) -> dict：配置模板展开成的 InstanceCreate 字段。
    traj_prefix_of(harness_type) -> str：结果路径缺省前缀（cc_trajs 等）。
    """
    stages = pt.split_stages(steps)
    heads = [s[0]["id"] for s in stages]
    unknown = set(nodes) - set(heads)
    if unknown:
        raise PipelineRunError(f"节点不存在或不是智能体节点: {sorted(unknown)}")
    base = {k: v for k, v in dict(base).items() if k not in _BASE_DROP}
    task_name = str(base.get("task_name") or "").strip()
    run_name = str(base.get("name") or "").strip()
    if not task_name or not run_name:
        raise PipelineRunError("请填写任务名称")

    out = []
    seen_paths: dict[str, str] = {}
    for k, stage_steps in enumerate(stages):
        head = stage_steps[0]
        node_in = dict(nodes.get(head["id"]) or {})
        bad = set(node_in) - NODE_FIELDS
        if bad:
            raise PipelineRunError(f"节点 {head['id']}: 不能按节点填写 {sorted(bad)}")
        req = dict(base)
        req.update(config_template_of((head.get("overrides") or {}).get(pt.CONFIG_TEMPLATE_FIELD)))
        req.update(pt.rollout_request_overrides(stage_steps))
        req.update({f: v for f, v in node_in.items() if v not in (None, "")})
        req["name"] = run_name if len(stages) == 1 else f"{run_name}-{k + 1}-{head['id']}"
        req["pipeline_template_id"] = None
        req["copy_complete_from"] = None
        if k > 0:
            # 下游阶段的样本由 include.jsonl 决定，不再按序号截取；源轨迹只给第一阶段的 restore
            req["start_index"] = 0
            req["total_num"] = 0
            req["source_traj_path"] = ""
        from .obs_path import strip_bucket
        path = strip_bucket(str(req.get("traj_save_path") or "").strip())
        if not path:
            path = f"{traj_prefix_of(req.get('harness_type') or '')}/traj_{task_name}_{head['id']}"
        if path in seen_paths:
            raise PipelineRunError(
                f"节点 {head['id']} 与节点 {seen_paths[path]} 的结果路径相同（{path}），每个节点要单独的结果路径")
        seen_paths[path] = head["id"]
        req["traj_save_path"] = path
        out.append({
            "head": head["id"],
            "step_ids": [s["id"] for s in stage_steps],
            "steps": stage_steps,
            "imports": list(head.get("imports") or []),
            "request": req,
        })
    return out


def read_lines(path: str) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [line.strip() for line in f if line.strip()]
    except OSError:
        return []


def stage_passed(output_dir: str) -> list[str]:
    """阶段实例通过的样本（complete.jsonl，去重保序）。"""
    seen, out = set(), []
    for name in read_lines(os.path.join(output_dir, "complete.jsonl")):
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def stage_obs_root(config_path: str) -> str:
    """阶段实例的结果根目录 obs://桶/轨迹保存路径（与 hive 上传用的 s3.bucket_name 一致）。"""
    from omegaconf import OmegaConf

    cfg = OmegaConf.load(config_path)
    bucket = str(OmegaConf.select(cfg, "s3.bucket_name") or "").rstrip("/")
    path = str(OmegaConf.select(cfg, "run_config.obs.traj_save_path") or "").strip("/")
    if not bucket.startswith("obs://") or not path:
        raise PipelineRunError(f"读不到阶段实例的结果路径（s3.bucket_name={bucket!r}, traj_save_path={path!r}）")
    return f"{bucket}/{path}"


def load_params(row: Mapping) -> dict:
    try:
        return json.loads(row.get("params_json") or "{}")
    except ValueError:
        return {}


def masked_params(params: Mapping) -> dict:
    """读接口用：公共参数、节点参数、各阶段 request 里的 key 全部打码。"""
    out = dict(params)
    out["base"] = mask_create_params(dict(params.get("base") or {}))
    out["nodes"] = {k: mask_create_params(dict(v or {})) for k, v in (params.get("nodes") or {}).items()}
    out["stages"] = [
        {**s, "request": mask_create_params(dict(s.get("request") or {}))}
        for s in params.get("stages") or []
    ]
    return out


def run_summary_status(stage_states: list[dict]) -> str:
    """最后一个阶段结束后 run 的终态：全部通过 completed，否则 finished。"""
    for s in stage_states:
        if (s.get("passed") or 0) < (s.get("total") or 0):
            return "finished"
    return "completed"


def first_unfinished_stage(stage_states: list[dict]) -> Optional[int]:
    """续跑起点：第一个没建实例、或还有未通过样本、或没有正常结束的阶段。全部完成返回 None。"""
    for k, s in enumerate(stage_states):
        if not s.get("instance_id"):
            return k
        if s.get("status") != "completed" or (s.get("passed") or 0) < (s.get("total") or 0):
            return k
    return None
