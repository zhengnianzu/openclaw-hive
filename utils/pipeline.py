"""多步骤流水线：配置解析、交接文件生成与步骤结论判定。

一个样本按 ``run_config.pipeline.steps`` 依次执行若干步骤（第一期：rollout → reformat）。
本模块只放纯函数，不碰沙箱与网络，便于单测；沙箱侧动作在 hive.py 里。

配置由平台展开后写入实例 config.yaml，hive 拿到的是已经补齐默认值的步骤列表：

    run_config:
      pipeline:
        version: 1
        steps:
          - id: rollout
            type: rollout
            sandbox: new
            harness_start: true
            step_env: {HIVE_SKIP_INLINE_EXPORT: "1"}
            outputs:
              task_root:  {path: ".", kind: dir}
              stats:      {path: logs/traj_stats_result.json, kind: file}
              proxy_logs: {path: logs_proxy, kind: dir}
          - id: reformat
            type: reformat
            sandbox: reuse
            code: {same_as: rollout, main_python_file: scripts/step_reformat.py}
            inputs: {task_root: rollout.task_root, stats: rollout.stats, proxy_logs: rollout.proxy_logs}
            outputs:
              roller: {path: logs/roller, kind: dir}

hive 与步骤脚本之间的交接（详见 platform/wiki/md/pipeline_steps.md）：
  - hive 写 ``{workspace}/_steps/{step_id}/attempt-NNN/input.json``，路径经环境变量
    ``HIVE_STEP_INPUT`` 告诉脚本；
  - 脚本把结论写到 ``HIVE_STEP_OUTPUT`` 指向的 ``result.json``。
只用环境变量、不追加命令行参数：现有入口（harness_automation.py）用 argparse 严格解析，
多一个未知参数就会直接退出。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Iterable, Mapping, Optional

INPUT_SCHEMA = "hive.step-input/v1"
RESULT_SCHEMA = "hive.step-result/v1"

SANDBOX_NEW = "new"
SANDBOX_REUSE = "reuse"
DECISIONS = ("pass", "reject", "error")
ON_REJECT = ("stop", "continue")
PORT_KINDS = ("dir", "file")

# 第一期只做沙箱复用；后续步骤新建沙箱需要按 harness 做会话路径映射，放第二期。
UNSUPPORTED_SANDBOX_TYPES = ("windows", "harmony_pc_x86")

# 上传轨迹时，代码目录下只有这些子目录会被整传到 traj_save_path/{config_stem}/。
# 产物落在这些目录下才有 OBS 地址；其余路径只在沙箱本地可用。
_UPLOADED_SUBDIRS = ("logs", "logs_proxy")

STEPS_DIR_NAME = "_steps"

# 第一步的另一种形态：不跑 harness，把 OBS 上已有的轨迹下载回原沙箱路径，供后续步骤
# （reformat 等）直接使用。源目录由 params.source_traj_path 指定，按 config_stem 取样本。
RESTORE_TYPE = "restore"


class PipelineConfigError(ValueError):
    """流水线配置不合法。启动前抛出，整个实例不跑。"""


@dataclass
class PortSpec:
    kind: str = "dir"
    path: str = ""
    format: str = ""
    required: bool = True


# 多节点流水线：阶段 k 的智能体节点把上游阶段该样本的 OBS 目录下载到这里（{workspace}/_upstream/{name}/）。
# 上下游 harness 不同，不能像 restore 那样还原到原路径。
UPSTREAM_DIR_NAME = "_upstream"
UPSTREAM_DIR_ENV = "HIVE_UPSTREAM_DIR"
# 步骤级续跑：样本整条链结束、轨迹上传成功后，在 steps.jsonl 里追加的一条标记记录。
UPLOAD_MARK_STEP = "_upload"


@dataclass
class ImportSpec:
    name: str       # 本地名，也是 input.json 里 inputs 的键
    obs_root: str   # 上游阶段的 obs://bucket/<traj_save_path>（不带结尾 /），样本目录 = {obs_root}/{config_stem}/


@dataclass
class StepConfig:
    id: str
    type: str
    sandbox: str
    harness_start: bool
    main_python_file: str
    code_tar: str = ""
    code_same_as: str = ""
    timeout: int = 0
    step_env: dict = field(default_factory=dict)
    params: dict = field(default_factory=dict)
    # 本地输入名 -> "上游步骤.输出名"
    inputs: dict = field(default_factory=dict)
    outputs: dict = field(default_factory=dict)  # 输出名 -> PortSpec
    max_concurrency: int = 0  # 0 = 不单独限流
    on_reject: str = "stop"
    # 代码管理里该步代码仓的 input.yaml 版本原文（平台建实例时快照）。非空时 hive 把它写成
    # {step_dir}/extra_config.yaml，并通过环境变量 HIVE_EXTRA_CONFIG=<路径> 告诉脚本，由脚本自行解析。
    extra_config: str = ""
    extra_config_version: int = 0
    # 只用于第一步（智能体节点）：启动 harness 前要下载的上游阶段结果
    imports: list = field(default_factory=list)  # list[ImportSpec]

    @property
    def is_rollout(self) -> bool:
        return self.harness_start

    @property
    def is_restore(self) -> bool:
        return self.type == RESTORE_TYPE and not self.harness_start


def _as_dict(value: Any, label: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise PipelineConfigError(f"{label} 必须是对象")
    return dict(value)


def _valid_id(value: Any, label: str) -> str:
    s = str(value or "").strip()
    if not s or not s.replace("_", "").replace("-", "").isalnum() or not s[0].isalpha():
        raise PipelineConfigError(f"{label} 非法: {value!r}（字母开头，只含字母数字 _ -）")
    return s


def _parse_outputs(raw: Any, label: str) -> dict:
    out: dict = {}
    for name, spec in _as_dict(raw, label).items():
        name = _valid_id(name, f"{label} 的输出名")
        spec = _as_dict(spec, f"{label}.{name}")
        kind = str(spec.get("kind") or "dir")
        if kind not in PORT_KINDS:
            raise PipelineConfigError(f"{label}.{name}.kind 只能是 dir 或 file")
        path = str(spec.get("path") or "").strip()
        if not path:
            raise PipelineConfigError(f"{label}.{name}.path 不能为空")
        if ".." in PurePosixPath(path).parts:
            raise PipelineConfigError(f"{label}.{name}.path 不能包含 ..")
        out[name] = PortSpec(kind=kind, path=path, format=str(spec.get("format") or ""))
    return out


def _parse_step(raw: Mapping, idx: int, default_tar: str, default_py: str) -> StepConfig:
    label = f"pipeline.steps[{idx}]"
    raw = _as_dict(raw, label)
    step_id = _valid_id(raw.get("id"), f"{label}.id")
    label = f"步骤 {step_id}"
    sandbox = str(raw.get("sandbox") or (SANDBOX_NEW if idx == 0 else SANDBOX_REUSE)).strip()
    if sandbox not in (SANDBOX_NEW, SANDBOX_REUSE):
        raise PipelineConfigError(f"{label}.sandbox 只能是 new 或 reuse")
    is_restore = str(raw.get("type") or "") == RESTORE_TYPE
    harness_start = bool(raw.get("harness_start", idx == 0 and not is_restore))
    if is_restore and harness_start:
        raise PipelineConfigError(f"{label}: {RESTORE_TYPE} 步骤不启动 harness，harness_start 必须为 false")

    code = _as_dict(raw.get("code"), f"{label}.code")
    same_as = str(code.get("same_as") or "").strip()
    tar = str(code.get("tar") or "").strip()
    if same_as and tar:
        raise PipelineConfigError(f"{label}.code 里 same_as 与 tar 只能填一个")
    if idx == 0 and not tar:
        tar = default_tar
    main_py = str(code.get("main_python_file") or "").strip()
    if not main_py:
        if idx == 0:
            main_py = default_py
        else:
            raise PipelineConfigError(f"{label}.code.main_python_file 不能为空")
    if not same_as and not tar:
        raise PipelineConfigError(f"{label}.code 需要填 tar 或 same_as")

    step_env = {}
    for k, v in _as_dict(raw.get("step_env"), f"{label}.step_env").items():
        key = str(k)
        if not key.replace("_", "").isalnum() or key[0].isdigit():
            raise PipelineConfigError(f"{label}.step_env 变量名非法: {key!r}")
        step_env[key] = "" if v is None else str(v)

    inputs = {}
    for local, ref in _as_dict(raw.get("inputs"), f"{label}.inputs").items():
        local = _valid_id(local, f"{label} 的输入名")
        ref = str(ref or "").strip()
        if ref.count(".") != 1:
            raise PipelineConfigError(f"{label}.inputs.{local} 应写成 上游步骤.输出名，收到 {ref!r}")
        inputs[local] = ref

    on_reject = str(raw.get("on_reject") or "stop").strip()
    if on_reject not in ON_REJECT:
        raise PipelineConfigError(f"{label}.on_reject 只能是 stop 或 continue")

    try:
        timeout = int(raw.get("timeout") or 0)
        max_conc = int(raw.get("max_concurrency") or 0)
    except (TypeError, ValueError) as exc:
        raise PipelineConfigError(f"{label}.timeout / max_concurrency 必须是整数") from exc
    if timeout < 0 or max_conc < 0:
        raise PipelineConfigError(f"{label}.timeout / max_concurrency 不能为负数")

    extra = _as_dict(raw.get("extra_config"), f"{label}.extra_config")
    extra_content = str(extra.get("content") or "")
    try:
        extra_version = int(extra.get("version") or 0)
    except (TypeError, ValueError) as exc:
        raise PipelineConfigError(f"{label}.extra_config.version 必须是整数") from exc

    imports = []
    raw_imports = raw.get("imports") or []
    if not isinstance(raw_imports, list):
        raise PipelineConfigError(f"{label}.imports 必须是数组")
    for j, item in enumerate(raw_imports):
        item = _as_dict(item, f"{label}.imports[{j}]")
        name = _valid_id(item.get("name"), f"{label}.imports[{j}].name")
        root = str(item.get("obs_root") or "").strip().rstrip("/")
        if not root.startswith("obs://") or root.count("/") < 3:
            raise PipelineConfigError(f"{label}.imports[{j}].obs_root 应为 obs://bucket/路径，收到 {root!r}")
        imports.append(ImportSpec(name=name, obs_root=root))

    return StepConfig(
        id=step_id,
        type=str(raw.get("type") or step_id),
        sandbox=sandbox,
        harness_start=harness_start,
        main_python_file=main_py,
        code_tar=tar,
        code_same_as=same_as,
        timeout=timeout,
        step_env=step_env,
        params=_as_dict(raw.get("params"), f"{label}.params"),
        inputs=inputs,
        outputs=_parse_outputs(raw.get("outputs"), f"{label}.outputs"),
        max_concurrency=max_conc,
        on_reject=on_reject,
        extra_config=extra_content,
        extra_config_version=extra_version,
        imports=imports,
    )


def parse_pipeline(
    raw: Any,
    *,
    default_tar: str,
    default_python_file: str,
    sandbox_type: str = "x86_cpu",
) -> list[StepConfig]:
    """解析并校验 ``run_config.pipeline``。未配置时返回空列表（走原有单步流程）。"""
    if raw is None or raw == {} or raw == []:
        return []
    raw = _as_dict(raw, "pipeline")
    raw_steps = raw.get("steps")
    if not raw_steps:
        return []
    if not isinstance(raw_steps, list):
        raise PipelineConfigError("pipeline.steps 必须是数组")
    if sandbox_type in UNSUPPORTED_SANDBOX_TYPES:
        raise PipelineConfigError(f"多步骤流水线暂不支持 {sandbox_type} 沙箱（第一期仅 Linux）")

    steps = [_parse_step(s, i, default_tar, default_python_file) for i, s in enumerate(raw_steps)]

    seen: dict[str, StepConfig] = {}
    for idx, step in enumerate(steps):
        label = f"步骤 {step.id}"
        if step.id in seen:
            raise PipelineConfigError(f"步骤 id 重复: {step.id}")
        if idx == 0:
            if step.sandbox != SANDBOX_NEW:
                raise PipelineConfigError("第一步必须新建沙箱（sandbox: new）")
            if not step.harness_start and step.type != RESTORE_TYPE:
                raise PipelineConfigError(
                    f"第一步必须启动 harness（harness_start: true），或者是 {RESTORE_TYPE} 步骤")
            if step.is_restore:
                src = step.params.get("source_traj_path")
                if not isinstance(src, str) or not src.strip().strip("/"):
                    raise PipelineConfigError(f"{label}: 需要 params.source_traj_path（源轨迹的 OBS 目录）")
            if step.max_concurrency:
                # 沙箱在第一步开始前就已建好，此处再限流只会让沙箱空等；
                # 第一步的并发就是实例的 concurrent_num。
                raise PipelineConfigError("第一步不能单独设 max_concurrency，请调整实例并发 concurrent_num")
            if step.inputs:
                raise PipelineConfigError("第一步没有上游，不能声明 inputs")
            if step.imports and not step.harness_start:
                raise PipelineConfigError(f"{label}: 只有启动 harness 的第一步能导入上游结果（imports）")
            names = [i.name for i in step.imports]
            if len(names) != len(set(names)):
                raise PipelineConfigError(f"{label}.imports 的 name 重复")
        else:
            if step.sandbox == SANDBOX_NEW:
                raise PipelineConfigError(f"{label}: 后续步骤新建沙箱放在第二期，当前只支持 reuse")
            if step.harness_start:
                raise PipelineConfigError(f"{label}: 只有第一步能启动 harness")
            if step.type == RESTORE_TYPE:
                raise PipelineConfigError(f"{label}: {RESTORE_TYPE} 只能作为第一步")
            if step.imports:
                raise PipelineConfigError(f"{label}: 只有第一步能导入上游结果（imports）")
        if step.code_same_as and step.code_same_as not in seen:
            raise PipelineConfigError(f"{label}.code.same_as 必须指向前面的步骤: {step.code_same_as}")
        for local, ref in step.inputs.items():
            up_id, out_name = ref.split(".", 1)
            up = seen.get(up_id)
            if up is None:
                raise PipelineConfigError(f"{label}.inputs.{local} 引用了不在它前面的步骤: {up_id}")
            if out_name not in up.outputs:
                raise PipelineConfigError(f"{label}.inputs.{local} 引用的输出不存在: {ref}")
        seen[step.id] = step
    return steps


CODE_DIR_NAME = "_code"


def code_extract_dir(step: StepConfig, workspace: str, is_first: bool) -> str:
    """步骤代码包的解压位置。

    第一步沿用原约定，直接解压到 workspace。后续步骤自带代码仓时，解压到
    ``{workspace}/_code/{step_id}/``：平台打出的包都叫 openclaw-task.tar、顶层目录多半
    也叫 openclaw-task，解压到 workspace 会覆盖第一步的代码目录。
    """
    if is_first:
        return workspace
    return str(PurePosixPath(workspace, CODE_DIR_NAME, step.id))


def code_root_of(
    step: StepConfig,
    steps_by_id: Mapping[str, StepConfig],
    workspace: str,
    top_dir_of=None,
) -> str:
    """步骤代码在沙箱内的根目录（入口脚本的 cwd）。same_as 时沿用被引用步骤的目录。

    第一步：``{workspace}/{tar stem}``，与 hive.py 的 Path(main_code_tar).stem 同一规则。
    后续步骤自带 tar：``{workspace}/_code/{step_id}/{tar 顶层目录}``，顶层目录由调用方
    传入的 top_dir_of(tar_path) 读 tar 得出（缺省按 tar stem）。
    """
    seen = set()
    cur = step
    while cur.code_same_as:
        if cur.id in seen:
            raise PipelineConfigError(f"same_as 出现循环: {cur.id}")
        seen.add(cur.id)
        cur = steps_by_id[cur.code_same_as]
    first_id = next(iter(steps_by_id))
    if cur.id == first_id:
        return str(PurePosixPath(workspace, PurePosixPath(cur.code_tar).stem))
    top = top_dir_of(cur.code_tar) if top_dir_of else PurePosixPath(cur.code_tar).stem
    return str(PurePosixPath(code_extract_dir(cur, workspace, False), top))


def resolve_output(spec: PortSpec, code_root: str, obs_prefix: str) -> dict:
    """把输出声明解析成沙箱绝对路径 + OBS 地址。

    code_root 传第一步的任务根目录（``{workspace}/{rollout 代码目录}``），所有步骤的相对输出
    都以它为基准；后续步骤自己的代码目录（``_code/<step_id>/``）只用来 cd 和跑脚本。
    obs_prefix 是 ``{bucket}/{traj_save_path}/{config_stem}``。只有落在任务根目录下、且属于
    轨迹上传范围（logs/、logs_proxy/，或根目录本身）的路径才有 OBS 地址。
    """
    p = PurePosixPath(spec.path)
    local = str(p) if p.is_absolute() else str(PurePosixPath(code_root, p))
    obs_uri = ""
    if not p.is_absolute() and obs_prefix:
        rel = p.as_posix()
        prefix = obs_prefix.rstrip("/")
        if rel in ("", "."):
            obs_uri = prefix + "/"
        elif rel.split("/", 1)[0] in _UPLOADED_SUBDIRS:
            obs_uri = f"{prefix}/{rel}" + ("/" if spec.kind == "dir" else "")
    return {"kind": spec.kind, "format": spec.format, "local_path": local, "obs_uri": obs_uri}


@dataclass
class RestoreItem:
    obs_uri: str      # 源对象：目录以 / 结尾
    local_path: str   # 沙箱内的目标路径（原沙箱里的同一路径）
    kind: str         # dir | file


def restore_source_root(source_traj_path: str, bucket_name: str) -> str:
    """params.source_traj_path → ``obs://bucket/<path>``（不带结尾 /）。已带 obs:// 的原样使用。"""
    src = str(source_traj_path or "").strip().rstrip("/")
    if src.startswith("obs://"):
        return src
    return f"{bucket_name.rstrip('/')}/{src.lstrip('/')}"


def restore_plan(
    *,
    source_root: str,
    config_stem: str,
    task_root: str,
    upload_paths: list[str],
    workspaces: list[str] = (),
    agent_names: list[str] = (),
    harness: str = "",
) -> list[RestoreItem]:
    """把一个样本在 OBS 上的轨迹目录映射回沙箱路径（hive.py:_upload_traj_to_obs 的逆过程）。

    上传时每个源目录都以自己的 basename 落到 ``{traj_save_path}/{config_stem}/`` 下：
      {task_root}/logs、{task_root}/logs_proxy、各 agent workspace、harness 的 upload_paths；
      hermes 的 upload_paths 额外带 ``profiles/<agent>/`` 一层。
    下载回原路径后，traj_stats_result.json 里记录的会话绝对路径直接可用，不需要 path_map。
    """
    base = f"{source_root.rstrip('/')}/{config_stem}"
    items: list[RestoreItem] = []
    seen: set[str] = set()

    def add(rel: str, local: str, kind: str = "dir") -> None:
        if not local or local in seen:
            return
        seen.add(local)
        items.append(RestoreItem(obs_uri=f"{base}/{rel}" + ("/" if kind == "dir" else ""),
                                 local_path=local, kind=kind))

    add("logs", str(PurePosixPath(task_root, "logs")))
    add("logs_proxy", str(PurePosixPath(task_root, "logs_proxy")))
    for ws in workspaces:
        add(PurePosixPath(ws).name, ws)
    for pattern in upload_paths:
        # upload_paths 里带后缀的是单个文件（opencode.db、state.db）；.dsh 这类点目录没有 suffix。
        kind = "file" if PurePosixPath(pattern).suffix else "dir"
        if harness == "hermes":
            for name in agent_names:
                local = pattern.replace("*", name)
                add(f"profiles/{name}/{PurePosixPath(local).name}", local, kind)
        else:
            add(PurePosixPath(pattern).name, pattern, kind)
    return items


EXTRA_CONFIG_FILE = "extra_config.yaml"
EXTRA_CONFIG_ENV = "HIVE_EXTRA_CONFIG"


def extra_config_env(step: "StepConfig", sdir: str) -> dict:
    """有 input.yaml 内容时返回 {HIVE_EXTRA_CONFIG: 文件路径}，否则空 dict。

    走环境变量而不是命令行参数：不认识它的脚本直接忽略，不会像 argparse 遇到未知参数那样退出。
    值是文件路径而不是内容，避免换行/引号转义和长度限制，也不让配置内容出现在进程列表里。
    """
    if not (step.extra_config or "").strip():
        return {}
    return {EXTRA_CONFIG_ENV: str(PurePosixPath(sdir, EXTRA_CONFIG_FILE))}


def upstream_dir(workspace: str, name: str) -> str:
    return str(PurePosixPath(workspace, UPSTREAM_DIR_NAME, name))


def import_inputs(step: "StepConfig", workspace: str, config_stem: str) -> dict:
    """第一步导入的上游结果，按 input.json 的 inputs 格式给出（下载由 hive 在启动 harness 前完成）。"""
    return {
        imp.name: {
            "kind": "dir", "format": "", "from": f"import:{imp.name}",
            "local_path": upstream_dir(workspace, imp.name),
            "obs_uri": f"{imp.obs_root}/{config_stem}/",
            "available_locally": True,
        }
        for imp in step.imports
    }


def import_env(step: "StepConfig", workspace: str) -> dict:
    """有导入时设 HIVE_UPSTREAM_DIR = 第一个导入的本地目录（多个导入时其余的从 input.json 取）。"""
    if not step.imports:
        return {}
    return {UPSTREAM_DIR_ENV: upstream_dir(workspace, step.imports[0].name)}


@dataclass
class ResumePoint:
    start: int     # 从第几步开始（>0；前面的步骤都已通过并上传）
    attempt: int   # 本次的 attempt 号（该样本历史最大 attempt + 1）


def compute_resume_points(lines: Iterable[str], steps: list) -> dict:
    """按 steps.jsonl 算每个样本的续跑起点：config_name -> ResumePoint。

    规则：取每步最新一条记录，第一个最新结论不是 pass 的步骤为起点；要求起点前的步骤全部 pass，
    并且最后一次 pass 之后出现过上传标记（UPLOAD_MARK_STEP），否则 OBS 上没有可还原的轨迹、
    只能从头跑（不放进结果）。起点为 0 或全部已通过的样本也不放进结果。
    """
    ids = [s.id for s in steps]
    per: dict[str, list[dict]] = {}
    for line in lines:
        line = (line or "").strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        name = str(rec.get("config_name") or "")
        if name:
            per.setdefault(name, []).append(rec)
    out: dict = {}
    for name, recs in per.items():
        latest: dict[str, tuple[int, dict]] = {}
        last_upload = -1
        max_attempt = 1
        for i, r in enumerate(recs):
            sid = str(r.get("step_id") or "")
            try:
                max_attempt = max(max_attempt, int(r.get("attempt") or 1))
            except (TypeError, ValueError):
                pass
            if sid == UPLOAD_MARK_STEP:
                last_upload = i
            elif sid in ids:
                latest[sid] = (i, r)
        start = next((k for k, sid in enumerate(ids)
                      if sid not in latest or latest[sid][1].get("decision") != "pass"), len(ids))
        if start == 0 or start >= len(ids):
            continue
        last_pass = max(latest[sid][0] for sid in ids[:start])
        if last_upload < last_pass:
            continue
        out[name] = ResumePoint(start=start, attempt=max_attempt + 1)
    return out


def step_dir(workspace: str, step_id: str, attempt: int = 1) -> str:
    return str(PurePosixPath(workspace, STEPS_DIR_NAME, step_id, f"attempt-{attempt:03d}"))


def build_step_input(
    *,
    step: StepConfig,
    attempt: int,
    task: Mapping[str, Any],
    resolved_outputs: Mapping[str, Mapping[str, dict]],
    upstream_results: Mapping[str, Mapping[str, Any]],
) -> dict:
    """生成 input.json 内容。

    resolved_outputs: 已完成步骤 -> 输出名 -> resolve_output() 的结果
    upstream_results: 已完成步骤 -> 规范化后的 result（normalize_result 的返回）
    第一期所有步骤同沙箱，输入一律 available_locally=true，path_map 为空。
    """
    inputs = {}
    for local, ref in step.inputs.items():
        up_id, out_name = ref.split(".", 1)
        resolved = dict(resolved_outputs[up_id][out_name])
        resolved.update({"from": ref, "available_locally": True})
        inputs[local] = resolved
    upstream = {
        sid: {"decision": r.get("decision"), "params": r.get("params") or {}}
        for sid, r in upstream_results.items()
    }
    return {
        "schema": INPUT_SCHEMA,
        "task": dict(task),
        "step": {"id": step.id, "type": step.type, "attempt": attempt, "params": step.params},
        "inputs": inputs,
        "path_map": {},
        "upstream": upstream,
    }


def required_input_paths(step_input: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """返回需要在沙箱里核实存在的 (输入名, 本地路径, kind)。"""
    return [
        (name, spec["local_path"], spec.get("kind") or "dir")
        for name, spec in (step_input.get("inputs") or {}).items()
    ]


def normalize_result(
    raw_text: Optional[str],
    *,
    step: StepConfig,
    attempt: int,
    exit_code: int,
) -> tuple[dict, str]:
    """把脚本写的 result.json 规范化。返回 (result, problem)。

    - 文件不存在：退出码 0 视为 pass，输出取声明；非 0 视为 error。
    - 文件存在但不合法：problem 非空，调用方按 P001 处理。
    """
    declared = {name: {"path": spec.path, "kind": spec.kind} for name, spec in step.outputs.items()}
    if raw_text is None or not raw_text.strip():
        decision = "pass" if exit_code == 0 else "error"
        return ({
            "schema": RESULT_SCHEMA, "step": step.id, "attempt": attempt,
            "decision": decision, "outputs": declared, "params": {}, "metrics": {},
            "error": None if decision == "pass" else f"exit_code={exit_code}",
            "synthesized": True,
        }, "")

    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        return {}, f"result.json 不是合法 JSON: {exc}"
    if not isinstance(data, dict):
        return {}, "result.json 必须是对象"
    decision = str(data.get("decision") or "").strip().lower()
    if decision not in DECISIONS:
        return {}, f"result.json.decision 只能是 {'/'.join(DECISIONS)}，收到 {data.get('decision')!r}"
    if exit_code != 0 and decision == "pass":
        # 脚本自称成功但进程非零退出，以退出码为准。
        decision = "error"
        data.setdefault("error", f"decision=pass 但 exit_code={exit_code}")
    outputs = data.get("outputs") or {}
    params = data.get("params") or {}
    metrics = data.get("metrics") or {}
    if not isinstance(outputs, dict) or not isinstance(params, dict) or not isinstance(metrics, dict):
        return {}, "result.json 的 outputs / params / metrics 必须是对象"
    merged = dict(declared)
    for name, spec in outputs.items():
        if not isinstance(spec, dict) or not spec.get("path"):
            return {}, f"result.json.outputs.{name} 缺少 path"
        kind = spec.get("kind") or (step.outputs[name].kind if name in step.outputs else "dir")
        if kind not in PORT_KINDS:
            return {}, f"result.json.outputs.{name}.kind 只能是 dir 或 file"
        merged[name] = {"path": str(spec["path"]), "kind": kind}
    return ({
        "schema": RESULT_SCHEMA, "step": step.id, "attempt": attempt,
        "decision": decision, "outputs": merged, "params": params, "metrics": metrics,
        "error": data.get("error"), "synthesized": False,
    }, "")
