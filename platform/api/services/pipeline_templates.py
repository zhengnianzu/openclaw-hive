"""流水线模板：步骤类型定义、模板校验，以及建实例时展开成 run_config.pipeline。

参数分层（新建任务页 InstanceCreate 的字段按作用对象分四组）：
  T 任务与数据   实例共享，模板不可覆盖
  S 沙箱运行时   只对新建沙箱的步骤生效；reuse 步骤沿用所在沙箱
  H Harness/模型 只对启动 harness 的步骤生效
  C 代码与入口   纯步骤级
步骤类型：rollout（智能体节点，新建沙箱，S/H/C 均可覆盖）和 reformat（reuse，只吃 C）。
restore 是第一步的另一种形态：不跑 harness，把 OBS 上已有的轨迹下载回沙箱，
后面接 reformat 即可「跳过 rollout 直接转换」。
rollout 的 S/H 覆盖直接改写本次建实例的 InstanceCreate（rollout 就是实例原有的那次执行），
其余步骤的 C 覆盖写进 run_config.pipeline.steps[*]，由 hive.py / utils/pipeline.py 执行。

模板里禁止出现明文密钥：模板是共享资源，key 一律走新建任务页或 key 申请流程。

多阶段（多节点流水线任务）：每个 sandbox: new 的步骤开一个新阶段，阶段内后面的 reuse 步骤跟着它。
每个阶段建成一个普通实例（split_stages + expand_pipeline），由 services/pipeline_runs.py 依次推进。
非第一阶段的智能体节点可声明 imports（上游阶段的节点 id，缺省 = 上一阶段），执行前把上游该样本的
OBS 结果下载到沙箱 _upstream/<节点id>/。只有一个阶段的模板与原来完全一样。
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Iterable, Mapping, Optional

import yaml

# ---------------------------------------------------------------------------
# 参数分组
# ---------------------------------------------------------------------------

GROUP_T = "T"
GROUP_S = "S"
GROUP_H = "H"
GROUP_C = "C"

PARAM_GROUPS: dict[str, tuple[str, ...]] = {
    GROUP_T: (
        "name", "task_name", "start_index", "total_num", "traj_save_path", "source_traj_path", "skill_dir",
        "default_skills", "agent_dir", "user_config_dir", "user_profile_dir",
        "copy_complete_from", "queue_id", "concurrent_num",
    ),
    GROUP_S: (
        "image_name", "sandbox_config_id", "max_ttl_second", "api_wait_enabled",
        "serper_api_url", "image_reading", "vl_api_url", "vl_model_id", "extra_envs",
    ),
    GROUP_H: (
        "harness_type", "harness_config_id", "harness_config_version_id", "model_base_url",
        "model_id", "model_api_type", "suffix_api_keys", "proxy_enable", "invite_code",
        "agents", "user_proxy_model_name", "user_proxy_base_url",
    ),
    # input_version：该步代码仓的 input.yaml 版本（代码管理里维护）；缺省 = 代码仓的默认版本。
    # rules：规则勾选（如 reformat 的 formats），按步骤类型的 params_schema 校验，覆盖 input.yaml 里的同名键。
    GROUP_C: ("code_repo_id", "input_version", "main_python_file", "timeout", "step_env", "rules"),
}
# 明文凭据：模板里一律拒绝（agents[].api_key 单独检查）。
SECRET_FIELDS = ("model_api_key", "serper_api_key", "vl_api_key", "user_proxy_api_key")

_FIELD_GROUP = {f: g for g, fields in PARAM_GROUPS.items() for f in fields}

# 步骤可引用一个「配置模板」（config_templates，见 services/config_template_params.py）：
# 智能体节点引用智能体模板（展开成 InstanceCreate 字段 + input_version），
# reuse 步骤引用同类型的算子模板（展开成本步的 C 组覆盖项 + on_reject）。
# 优先级：节点字段 > 配置模板 > 新建任务页。
CONFIG_TEMPLATE_FIELD = "config_template_id"

# ---------------------------------------------------------------------------
# 步骤类型
# ---------------------------------------------------------------------------

ROLLOUT_OUTPUTS = {
    "task_root": {"kind": "dir", "path": "."},
    "logs": {"kind": "dir", "path": "logs"},
    "stats": {"kind": "file", "path": "logs/traj_stats_result.json", "format": "traj_stats/v1"},
    "proxy_logs": {"kind": "dir", "path": "logs_proxy", "format": "llm_proxy_lite/v1"},
}

RESTORE_TYPE = "restore"

STEP_TYPES: dict[str, dict[str, Any]] = {
    "rollout": {
        "type": "rollout",
        "version": "1",
        "label": "Rollout（Agent 执行）",
        "consumes": [GROUP_T, GROUP_S, GROUP_H, GROUP_C],
        "sandbox": {"allowed": ["new"], "default": "new"},
        "harness_start": True,
        # 第一步之后出现即开启新阶段（多节点流水线任务）
        "first_only": False,
        "inputs": {},
        "outputs": ROLLOUT_OUTPUTS,
        # 已知键校验类型；其余键放行 —— 自定义代码在代码仓 input.yaml 里声明自己的参数。
        "params_schema": {"type": "object", "properties": {}},
        "default_code": {},  # 缺省 = 新建任务页选的代码仓
    },
    RESTORE_TYPE: {
        "type": RESTORE_TYPE,
        "version": "1",
        "label": "导入已有轨迹（OBS）",
        # 不吃 H 组：不跑 harness，模型和 key 都用不到；代码仍是新建任务页选的代码仓。
        "consumes": [GROUP_T, GROUP_S, GROUP_C],
        "sandbox": {"allowed": ["new"], "default": "new"},
        "harness_start": False,
        "first_only": True,
        "inputs": {},
        # 与 rollout 同名同路径，下游步骤的输入连线不用改。
        "outputs": ROLLOUT_OUTPUTS,
        "params_schema": {
            "type": "object",
            "properties": {"source_traj_path": {"type": "string", "minLength": 1}},
        },
        "default_code": {},
    },
    "reformat": {
        "type": "reformat",
        "version": "1",
        "label": "Reformat（导出 Roller / PanguML）",
        "consumes": [GROUP_C],
        "sandbox": {"allowed": ["reuse"], "default": "reuse"},  # new 模式第二期
        "harness_start": False,
        "first_only": False,
        # rollout 内嵌的 export_roller 由本步接管，展开时给 rollout 加 HIVE_SKIP_INLINE_EXPORT=1
        "replaces_inline_export": True,
        "inputs": {
            "task_root": {"kind": "dir", "required": True},
            "stats": {"kind": "file", "required": True, "format": "traj_stats/v1"},
            "proxy_logs": {"kind": "dir", "required": True, "format": "llm_proxy_lite/v1"},
        },
        "default_inputs": {
            "task_root": "rollout.task_root",
            "stats": "rollout.stats",
            "proxy_logs": "rollout.proxy_logs",
        },
        "outputs": {
            "roller": {"kind": "dir", "path": "logs/roller", "format": "roller.sample/v1"},
            "panguml": {"kind": "dir", "path": "logs/panguml", "format": "panguml/v1"},
        },
        "params_schema": {
            "type": "object",
            "properties": {
                "formats": {
                    "type": "array", "minItems": 1, "uniqueItems": True,
                    "items": {"enum": ["roller", "panguml"]},
                },
            },
        },
        "default_code": {"same_as": "rollout", "main_python_file": "scripts/step_reformat.py"},
    },
}

MAX_STEPS = 8
MAX_STAGES = 4
_ID_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]{0,31}$")
_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class PipelineTemplateError(ValueError):
    """模板不合法。路由层转成 400。"""


def list_step_types() -> list[dict]:
    return [copy.deepcopy(t) for t in STEP_TYPES.values()]


def _check_params(params: Mapping, schema: Mapping, label: str) -> None:
    try:
        from jsonschema import Draft202012Validator
    except ImportError:  # pragma: no cover - 依赖缺失时退化为只校验类型
        if not isinstance(params, Mapping):
            raise PipelineTemplateError(f"{label}.params 必须是对象")
        return
    errors = sorted(Draft202012Validator(schema).iter_errors(params), key=lambda e: list(e.path))
    if errors:
        e = errors[0]
        where = ".".join(str(p) for p in e.path) or "params"
        raise PipelineTemplateError(f"{label}.{where}: {e.message}")


def _check_overrides(overrides: Mapping, step_type: Mapping, sandbox: str, label: str) -> dict:
    out = {}
    consumes = set(step_type["consumes"])
    for key, value in overrides.items():
        if key == CONFIG_TEMPLATE_FIELD:
            if not step_type["harness_start"] and sandbox == "new":
                raise PipelineTemplateError(f"{label}: {step_type['type']} 不能引用配置模板")
            if value in (None, "", 0):
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise PipelineTemplateError(f"{label}.{CONFIG_TEMPLATE_FIELD} 必须是正整数")
            out[key] = value
            continue
        if key in SECRET_FIELDS:
            raise PipelineTemplateError(f"{label}: 模板里不能保存明文密钥 {key}，请在新建任务页填写")
        group = _FIELD_GROUP.get(key)
        if group is None:
            raise PipelineTemplateError(f"{label}: 未知参数 {key}")
        if group == GROUP_T:
            raise PipelineTemplateError(f"{label}: {key} 属于任务与数据参数，只能在新建任务页填写")
        if group not in consumes:
            raise PipelineTemplateError(f"{label}: 步骤类型 {step_type['type']} 不使用参数 {key}")
        if group == GROUP_S and sandbox != "new":
            raise PipelineTemplateError(f"{label}: reuse 步骤沿用所在沙箱，不能覆盖沙箱参数 {key}")
        if key == "agents":
            if not isinstance(value, list):
                raise PipelineTemplateError(f"{label}.agents 必须是数组")
            for i, agent in enumerate(value):
                if isinstance(agent, Mapping) and (agent.get("api_key") or agent.get("api_keys")):
                    raise PipelineTemplateError(f"{label}.agents[{i}] 不能带 api_key")
        if key == "step_env":
            if not isinstance(value, Mapping) or not all(_ENV_RE.match(str(k)) for k in value):
                raise PipelineTemplateError(f"{label}.step_env 必须是 {{变量名: 值}}")
            value = {str(k): "" if v is None else str(v) for k, v in value.items()}
        if key == "rules":
            if value in (None, {}):
                continue
            if not isinstance(value, Mapping):
                raise PipelineTemplateError(f"{label}.rules 必须是对象")
            props = (step_type.get("params_schema") or {}).get("properties") or {}
            unknown = sorted(set(value) - set(props))
            if unknown:
                raise PipelineTemplateError(f"{label}.rules 不认识 {unknown}（可选 {sorted(props)}）")
            _check_params(dict(value), step_type["params_schema"], f"{label}.rules")
            value = dict(value)
        if key == "timeout":
            if not isinstance(value, int) or value < 0:
                raise PipelineTemplateError(f"{label}.timeout 必须是非负整数（秒）")
        if key == "input_version":
            if value in (None, "", 0):
                continue                     # 空 = 用代码仓的默认版本，不存
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise PipelineTemplateError(f"{label}.input_version 必须是正整数（版本号）")
        out[key] = value
    return out


def validate_steps(raw_steps: Any) -> list[dict]:
    """校验并规范化模板的 steps。返回补齐默认值后的列表（存库 / 展开都用它）。

    每一步的规范化形态：
      {id, type, sandbox, overrides{}, inputs{本地名: "上游.输出"},
       max_concurrency, on_reject}
    非第一阶段的智能体节点另有 imports: [上游阶段的节点 id]。

    阶段：sandbox: new 的步骤开启新阶段。reuse 步骤的输入与 same_as 只能连本阶段的步骤
    （不同阶段是不同沙箱、不同实例），跨阶段的数据走 imports。
    """
    if not isinstance(raw_steps, list) or not raw_steps:
        raise PipelineTemplateError("steps 不能为空")
    if len(raw_steps) > MAX_STEPS:
        raise PipelineTemplateError(f"最多 {MAX_STEPS} 个步骤")

    out: list[dict] = []
    outputs_by_step: dict[str, dict] = {}
    stage_heads: list[str] = []          # 各阶段第一个步骤的 id
    stage_ids: set[str] = set()          # 当前阶段已有的步骤 id
    for idx, raw in enumerate(raw_steps):
        if not isinstance(raw, Mapping):
            raise PipelineTemplateError(f"steps[{idx}] 必须是对象")
        type_name = str(raw.get("type") or "").strip()
        st = STEP_TYPES.get(type_name)
        if st is None:
            raise PipelineTemplateError(f"steps[{idx}].type 未知: {type_name!r}，可选 {list(STEP_TYPES)}")
        step_id = str(raw.get("id") or type_name).strip()
        if not _ID_RE.match(step_id):
            raise PipelineTemplateError(f"steps[{idx}].id 非法: {step_id!r}")
        if step_id in outputs_by_step:
            raise PipelineTemplateError(f"步骤 id 重复: {step_id}")
        label = f"步骤 {step_id}"

        if idx == 0 and "new" not in st["sandbox"]["allowed"]:
            raise PipelineTemplateError(f"第一步必须是 rollout 或 {RESTORE_TYPE}")
        if idx > 0 and st["first_only"]:
            raise PipelineTemplateError(f"{label}: {type_name} 只能作为第一步")

        sandbox = str(raw.get("sandbox") or st["sandbox"]["default"]).strip()
        if sandbox not in st["sandbox"]["allowed"]:
            raise PipelineTemplateError(
                f"{label}: {type_name} 的 sandbox 只能是 {st['sandbox']['allowed']}，收到 {sandbox!r}")
        is_head = sandbox == "new"
        if is_head:
            stage_ids = set()
        if is_head and len(stage_heads) >= MAX_STAGES:
            raise PipelineTemplateError(f"最多 {MAX_STAGES} 个阶段（智能体节点）")

        imports: Optional[list] = None
        if is_head and stage_heads:
            raw_imports = raw.get("imports")
            if raw_imports is None:
                raw_imports = [stage_heads[-1]]       # 缺省导入上一阶段的结果
            if not isinstance(raw_imports, list):
                raise PipelineTemplateError(f"{label}.imports 必须是步骤 id 数组")
            imports = []
            for ref in raw_imports:
                ref = str(ref).strip()
                if ref not in stage_heads:
                    raise PipelineTemplateError(
                        f"{label}.imports 只能引用前面阶段的智能体节点，收到 {ref!r}（可选 {stage_heads}）")
                if ref not in imports:
                    imports.append(ref)
            if imports and not st["harness_start"]:
                raise PipelineTemplateError(f"{label}: {type_name} 不能导入上游结果")
        elif raw.get("imports"):
            raise PipelineTemplateError(f"{label}: 只有非第一阶段的智能体节点可以导入上游结果（imports）")

        overrides = raw.get("overrides") or {}
        if not isinstance(overrides, Mapping):
            raise PipelineTemplateError(f"{label}.overrides 必须是对象")
        if raw.get("overrides_yaml"):
            overrides = {**parse_input_yaml(raw["overrides_yaml"], f"{label}.其它覆盖"), **overrides}
        overrides = _check_overrides(overrides, st, sandbox, label)

        # 模板不再保存步骤参数：参数一律来自代码管理里的 input.yaml 版本（overrides.input_version）。
        # 老模板存过的 params 读出来时直接丢弃，编辑页会提示「请迁到 input 版本」。

        inputs = {}
        for name, ref in (st.get("default_inputs") or {}).items():
            # 缺省连线写的是 rollout.*；连到本阶段第一个节点的同名输出
            # （第一步是 restore、节点改了 id、或处在第二阶段时都成立）。
            up_id, _, out_name = str(ref).partition(".")
            if up_id not in stage_ids and stage_heads and not is_head:
                ref = f"{stage_heads[-1]}.{out_name}"
            inputs[name] = ref
        inputs.update(raw.get("inputs") or {})
        for name, spec in st["inputs"].items():
            if spec.get("required") and name not in inputs:
                raise PipelineTemplateError(f"{label}: 缺少必需输入 {name}")
        for name, ref in inputs.items():
            if name not in st["inputs"]:
                raise PipelineTemplateError(f"{label}: {type_name} 没有输入端口 {name}")
            ref = str(ref)
            up_id, _, out_name = ref.partition(".")
            up_outs = outputs_by_step.get(up_id)
            if up_outs is None:
                raise PipelineTemplateError(f"{label}.inputs.{name} 引用了不在它前面的步骤: {up_id!r}")
            if up_id not in stage_ids:
                raise PipelineTemplateError(
                    f"{label}.inputs.{name} 引用了其它阶段的步骤 {up_id!r}；跨阶段请用智能体节点的导入（imports）")
            if out_name not in up_outs:
                raise PipelineTemplateError(f"{label}.inputs.{name} 引用的输出不存在: {ref}")
            want, have = st["inputs"][name], up_outs[out_name]
            if want["kind"] != have["kind"]:
                raise PipelineTemplateError(
                    f"{label}.inputs.{name} 需要 {want['kind']}，{ref} 是 {have['kind']}")
            if want.get("format") and have.get("format") and want["format"] != have["format"]:
                raise PipelineTemplateError(
                    f"{label}.inputs.{name} 需要格式 {want['format']}，{ref} 是 {have['format']}")
            inputs[name] = ref

        try:
            max_conc = int(raw.get("max_concurrency") or 0)
        except (TypeError, ValueError):
            raise PipelineTemplateError(f"{label}.max_concurrency 必须是整数")
        if max_conc < 0 or (is_head and max_conc):
            raise PipelineTemplateError(
                f"{label}.max_concurrency 不合法（阶段第一步的并发就是实例并发 concurrent_num）")
        # 空 = 跟随算子模板（模板也没填时按 stop）
        on_reject = str(raw.get("on_reject") or "")
        if on_reject not in ("", "stop", "continue"):
            raise PipelineTemplateError(f"{label}.on_reject 只能是 stop 或 continue")

        item = {
            "id": step_id, "type": type_name, "sandbox": sandbox,
            "overrides": overrides, "inputs": inputs,
            "max_concurrency": max_conc, "on_reject": on_reject,
        }
        if imports is not None:
            item["imports"] = imports
        out.append(item)
        outputs_by_step[step_id] = st["outputs"]
        stage_ids.add(step_id)
        if is_head:
            stage_heads.append(step_id)
    return out


def split_stages(steps: list[dict]) -> list[list[dict]]:
    """按 sandbox: new 把规范化后的 steps 切成阶段。每段都是一个合法的单阶段 steps。"""
    stages: list[list[dict]] = []
    for s in steps:
        if s.get("sandbox") == "new" or not stages:
            stages.append([])
        stages[-1].append(s)
    return stages


def is_multi_stage(steps: list[dict]) -> bool:
    return any(s.get("sandbox") == "new" for s in steps[1:])


def resolve_config_template(conn, template_id: Optional[int]) -> dict:
    """智能体模板 → InstanceCreate 字段（不含 Key）。"""
    from .config_template_params import KIND_AGENT, ConfigTemplateError, resolve

    try:
        return resolve(conn, template_id, expect=KIND_AGENT)[0]
    except ConfigTemplateError as e:
        raise PipelineTemplateError(str(e))


TEMPLATE_REQUEST = "template_request"   # resolve_step_templates 写进智能体节点的模板请求字段


def resolve_step_templates(conn, steps: list[dict]) -> list[dict]:
    """把每步引用的配置模板合并进 overrides（模板 < 节点），返回副本。

    智能体节点：模板的 InstanceCreate 字段放在 step[TEMPLATE_REQUEST]（由调用方并进请求），
      input_version 并进 overrides；reuse 步骤：算子模板的 C 组字段并进 overrides，
      节点没填 on_reject 时用模板的。合并后的 overrides 重新过一遍 _check_overrides。
    """
    from .config_template_params import KIND_AGENT, KIND_OPERATOR, ConfigTemplateError, resolve

    out = copy.deepcopy(steps)
    for s in out:
        ov = s.get("overrides") or {}
        tid = ov.get(CONFIG_TEMPLATE_FIELD)
        if not tid:
            continue
        st = STEP_TYPES[s["type"]]
        try:
            if st["harness_start"]:
                req, step_ov = resolve(conn, tid, expect=KIND_AGENT)
                s[TEMPLATE_REQUEST] = req
            else:
                _, step_ov = resolve(conn, tid, expect=KIND_OPERATOR, step_type=s["type"])
                on_reject = step_ov.pop("on_reject", None)
                if on_reject and not s.get("on_reject"):
                    s["on_reject"] = on_reject
        except ConfigTemplateError as e:
            raise PipelineTemplateError(f"步骤 {s['id']}: {e}")
        merged = {**step_ov, **{k: v for k, v in ov.items() if k != CONFIG_TEMPLATE_FIELD}}
        if "rules" in step_ov and "rules" in ov:
            merged["rules"] = {**step_ov["rules"], **ov["rules"]}
        s["overrides"] = {**_check_overrides(merged, st, s["sandbox"], f"步骤 {s['id']}"),
                          CONFIG_TEMPLATE_FIELD: tid}
    return out


def rollout_request_overrides(steps: list[dict]) -> dict:
    """第一步（rollout）的 S/H/C 覆盖，用来改写本次建实例的 InstanceCreate。"""
    ov = dict(steps[0].get("overrides") or {})
    for key in ("timeout", "step_env", "main_python_file", "input_version", "rules", CONFIG_TEMPLATE_FIELD):
        ov.pop(key, None)  # 这几项不在 InstanceCreate 上，展开时写进 pipeline.steps[0]
    return ov


def referenced_repo_ids(steps: Iterable[Mapping]) -> list[int]:
    """后续步骤自带代码仓的 id（准备阶段要逐个同步）。第一步的代码仓走 req.code_repo_id。"""
    ids = []
    for s in list(steps)[1:]:
        rid = (s.get("overrides") or {}).get("code_repo_id")
        if rid:
            ids.append(int(rid))
    return ids


def parse_input_yaml(text: Optional[str], label: str = "input.yaml") -> dict:
    """input.yaml 文本 → dict。空 = {}；顶层不是映射时报错。"""
    if not (text or "").strip():
        return {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise PipelineTemplateError(f"{label} 不是合法的 YAML: {e}")
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise PipelineTemplateError(f"{label} 顶层必须是键值映射")
    return data


def expand_pipeline(
    steps: list[dict],
    *,
    main_code_tar: str,
    main_python_file: str,
    repo_of,
    input_of,
    first_repo_id: Optional[int] = None,
    traj_save_path: str = "",
    source_traj_path: str = "",
    imports: Optional[list[dict]] = None,
    resume_steps: bool = False,
) -> dict:
    """把规范化后的模板 steps 展开成 hive 读取的 run_config.pipeline。

    main_code_tar / main_python_file：建实例逻辑按（已应用第一步覆盖的）请求算出的第一步代码。
    repo_of(code_repo_id) -> {"tar", "main_python_file"}，后续步骤自带代码仓时使用。
    input_of(code_repo_id, version|None) -> {"version", "content"} 或 None：
      取该代码仓的 input.yaml 版本；version=None 取默认版本，代码仓没有任何版本时返回 None。
    first_repo_id：第一步实际用的代码仓（模板第一步的 code_repo_id 已改写进请求）。
      None = 没选代码仓、用默认 uploads 里的 tar，此时第一步不能指定 input 版本。

    每步的参数只来自它所用代码仓的 input.yaml 版本：
      - 自带代码仓的步骤用自己的；same_as 复用代码的步骤用**被复用步骤的代码仓**里的版本
        （同一份代码、同一个版本列表，比如 reformat 复用 rollout 的 openclaw-task）。
      - 版本在这里解析成具体版本号并快照内容（extra_config），之后新增版本或改默认版本
        都不影响已建实例。
      - 内容同时解析成 step.params（input.json 的契约不变，按步骤类型的 params_schema 校验），
        执行时 hive 再把原文写成文件，路径通过环境变量 HIVE_EXTRA_CONFIG 交给脚本。
    traj_save_path：本实例的轨迹保存路径（已去桶前缀），restore 的源目录不能与它相同。
    source_traj_path：新建任务页「OBS配置 → 源轨迹保存路径」，restore 步骤的源目录
      （优先于 input.yaml 里的同名键）。
    imports：多节点流水线任务的阶段实例才有，[{name, obs_root}]，写到第一步；
      obs_root 是上游阶段实例的 obs://桶/轨迹保存路径，hive 按样本下载 {obs_root}/{config 名}/。
    resume_steps：打开 hive 的步骤级续跑（只给流水线任务的阶段实例）。
    steps 必须是单个阶段；多阶段模板先 split_stages 再逐段展开。
    """
    if is_multi_stage(steps):
        raise PipelineTemplateError("多阶段流水线模板请在「新建任务 → 流水线任务」里启动")
    if str(source_traj_path or "").strip() and steps[0]["type"] != RESTORE_TYPE:
        raise PipelineTemplateError(
            f"填写了源轨迹保存路径，但流水线第一步是 {steps[0]['type']}；"
            f"只有第一步为 {RESTORE_TYPE}（导入已有轨迹）的流水线会用到它")
    replaces_inline = any(STEP_TYPES[s["type"]].get("replaces_inline_export") for s in steps[1:])
    repo_by_step: dict[str, Optional[int]] = {}
    out_steps = []
    for idx, s in enumerate(steps):
        st = STEP_TYPES[s["type"]]
        ov = s.get("overrides") or {}
        step_env = dict(ov.get("step_env") or {})
        if idx == 0:
            code = {"tar": main_code_tar,
                    "main_python_file": ov.get("main_python_file") or main_python_file}
            repo_id = first_repo_id
            if replaces_inline:
                step_env.setdefault("HIVE_SKIP_INLINE_EXPORT", "1")
        elif ov.get("code_repo_id"):
            repo_id = int(ov["code_repo_id"])
            repo = repo_of(repo_id)
            code = {"tar": repo["tar"], "main_python_file": ov.get("main_python_file") or repo["main_python_file"]}
        else:
            default = st.get("default_code") or {}
            code = {"same_as": default.get("same_as") or steps[0]["id"],
                    "main_python_file": ov.get("main_python_file") or default.get("main_python_file") or ""}
            if not code["main_python_file"]:
                raise PipelineTemplateError(f"步骤 {s['id']}: 未指定入口文件 main_python_file")
            if code["same_as"] not in {p["id"] for p in steps[:idx]}:
                code["same_as"] = steps[0]["id"]
            repo_id = repo_by_step.get(code["same_as"])
        repo_by_step[s["id"]] = repo_id

        want_version = ov.get("input_version")
        extra = None
        if repo_id:
            extra = input_of(repo_id, want_version)
            if want_version and not extra:
                raise PipelineTemplateError(
                    f"步骤 {s['id']}: 代码仓 {repo_id} 没有 input.yaml 版本 v{want_version}")
        elif want_version:
            raise PipelineTemplateError(
                f"步骤 {s['id']}: 指定了 input 版本 v{want_version}，但这一步没有选代码仓")
        params = parse_input_yaml(
            extra["content"] if extra else "",
            f"步骤 {s['id']} 的 input.yaml（代码仓 {repo_id} v{extra['version'] if extra else '-'}）")
        params.update(ov.get("rules") or {})     # 规则勾选优先于 input.yaml
        if s["type"] == RESTORE_TYPE and str(source_traj_path or "").strip():
            params["source_traj_path"] = str(source_traj_path).strip()
        _check_params(params, st["params_schema"], f"步骤 {s['id']}")
        if s["type"] == RESTORE_TYPE:
            params["source_traj_path"] = _restore_source(
                params.get("source_traj_path"), traj_save_path, s["id"])
        item = {
            "id": s["id"], "type": s["type"], "sandbox": s["sandbox"],
            "harness_start": bool(st["harness_start"]),
            "code": code,
            "code_repo_id": repo_id,   # 只供页面展示（实例详情的步骤列表）；hive 不读
            "step_env": step_env,
            "params": params,
            "inputs": s.get("inputs") or {},
            "outputs": copy.deepcopy(st["outputs"]),
            "on_reject": s.get("on_reject") or "stop",
        }
        if extra and (extra.get("content") or "").strip():
            item["extra_config"] = {"repo_id": repo_id, "version": int(extra["version"]),
                                    "content": extra["content"]}
        if ov.get("timeout"):
            item["timeout"] = int(ov["timeout"])
        if s.get("max_concurrency"):
            item["max_concurrency"] = int(s["max_concurrency"])
        out_steps.append(item)
    if imports:
        out_steps[0]["imports"] = [{"name": str(i["name"]), "obs_root": str(i["obs_root"])} for i in imports]
    pipeline = {"version": 1, "steps": out_steps}
    if resume_steps:
        pipeline["resume_steps"] = True
    return pipeline


def _restore_source(value: Any, traj_save_path: str, step_id: str) -> str:
    from .obs_path import strip_bucket

    src = strip_bucket(value if isinstance(value, str) else "")
    if not src:
        raise PipelineTemplateError(
            f"步骤 {step_id}: 需要源轨迹目录，请在「OBS配置 → 源轨迹保存路径」填写源实例的轨迹保存路径（如 cc_trajs/traj_xxx）")
    if traj_save_path and src == strip_bucket(traj_save_path):
        raise PipelineTemplateError(
            f"步骤 {step_id}: 源轨迹保存路径与本实例的轨迹保存路径相同（{src}），会覆盖源轨迹，请换一个新的轨迹保存路径")
    return src


def load_template_steps(conn, template_id: int) -> tuple[dict, list[dict]]:
    row = conn.execute("SELECT * FROM pipeline_templates WHERE id = ?", (template_id,)).fetchone()
    if not row:
        raise PipelineTemplateError(f"流水线模板不存在: {template_id}")
    row = dict(row)
    if not row.get("enabled", 1):
        raise PipelineTemplateError(f"流水线模板已停用: {row['name']}")
    try:
        steps = json.loads(row.get("steps_json") or "[]")
    except ValueError:
        raise PipelineTemplateError(f"流水线模板 {row['name']} 的 steps 已损坏")
    # 存库时已校验过，这里再校验一次：步骤类型定义可能在模板保存后变更。
    return row, validate_steps(steps)


def summarize_steps_jsonl(lines: Iterable[str], step_ids: Optional[list[str]] = None) -> list[dict]:
    """按步汇总 steps.jsonl：每个样本每步取最后一条记录（重跑后以最新为准）。"""
    latest: dict[tuple[str, str], dict] = {}
    order: list[str] = list(step_ids or [])
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        sid = str(rec.get("step_id") or "")
        if not sid or sid.startswith("_"):     # _upload 等 hive 内部标记，不是步骤
            continue
        if sid not in order:
            order.append(sid)
        latest[(str(rec.get("config_name") or ""), sid)] = rec
    out = []
    for sid in order:
        recs = [r for (_, s), r in latest.items() if s == sid]
        counts = {"pass": 0, "reject": 0, "error": 0, "skipped": 0}
        errors: dict[str, int] = {}
        elapsed = []
        for r in recs:
            d = str(r.get("decision") or "error")
            counts[d] = counts.get(d, 0) + 1
            if r.get("error_code"):
                errors[r["error_code"]] = errors.get(r["error_code"], 0) + 1
            if d in ("pass", "reject") and r.get("elapsed"):
                elapsed.append(float(r["elapsed"]))
        total = len(recs)
        out.append({
            "step_id": sid,
            "total": total,
            **counts,
            "pass_rate": round(counts["pass"] / total, 4) if total else 0.0,
            "error_codes": errors,
            "avg_elapsed": round(sum(elapsed) / len(elapsed), 1) if elapsed else None,
        })
    return out
