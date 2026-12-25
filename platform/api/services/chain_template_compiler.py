"""HIVE native chain compiler from ``config_templates`` (TEAM-286).

Unifies ``/#/native-chains`` and ``/#/config-templates`` onto a single template source:
given a per-owner ``config_templates`` record and task-level inputs, compiles full
linear stages (images, queues, concurrency, timeout, sandbox config, dual Git sources
+ release-tag flags, multi-role model slots, verifier/QC config) and merges default
archive policy with optional task-level target path override, returning a frozen
secret-free snapshot to persist inside ``chain_batches``.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Mapping, Optional

from ..models.config_template import (
    ConfigTemplateValidationError,
    normalize_archive_config,
    normalize_harness_config,
    normalize_model_config,
    normalize_pipeline_config,
    normalize_qc_config,
    normalize_tags,
)
from .chain_contracts import (
    ChainValidationError,
    assert_no_plaintext_secrets,
    sanitize_path_segment,
)

_TAG_TO_SPECIALTY: dict[str, str] = {
    "前端": "frontend",
    "frontend": "frontend",
    "搜索": "search",
    "search": "search",
    "金融": "finance",
    "finance": "finance",
    "代码": "general",
    "code": "general",
}

_HARNESS_SHORT_ALIASES: dict[str, str] = {
    "oc": "openclaw",
    "openclaw_tui": "openclaw-tui",
    "cc": "claude-code",
    "claudecode": "claude-code",
    "claude_code": "claude-code",
    "ds": "dsh",
    "deepseek": "dsh",
    "deepseek-harness": "dsh",
    "jiuwen": "openjiuwen",
    "jiuwenswarm_dev": "jiuwenswarm-dev",
    "jiuwenswarm_xiaoyi": "jiuwenswarm-xiaoyi",
    "tai-chu": "taichu",
}

_QC_SCRIPT_REF_RE = re.compile(r"^([^@/\s]+)(?:@([^@/\s]+))?(?:/(.+))?$")


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _opt_pos_int(value: Any) -> Optional[int]:
    if value in (None, "", 0, "0"):
        return None
    try:
        parsed = int(value)
        return parsed if parsed > 0 else None
    except (TypeError, ValueError):
        return None


def _resolve_chain_harness(raw: Any, fallback: str = "dsh") -> str:
    """Resolve harness name for native chain execution while preserving ``lego`` distinctly."""
    text = str(raw or "").strip().lower()
    if not text or text == "common":
        return fallback
    return _HARNESS_SHORT_ALIASES.get(text, text)


def _extract_ordered_nodes(pipeline_cfg: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_nodes = pipeline_cfg.get("nodes")
    if not isinstance(raw_nodes, list):
        return []
    indexed: list[tuple[int, int, dict[str, Any]]] = []
    for idx, node in enumerate(raw_nodes):
        if not isinstance(node, Mapping):
            continue
        item = dict(node)
        raw_order = item.get("order")
        try:
            order_val = int(raw_order) if raw_order is not None and str(raw_order).strip() != "" else idx
        except (TypeError, ValueError):
            order_val = idx
        indexed.append((order_val, idx, item))
    indexed.sort(key=lambda pair: (pair[0], pair[1]))
    return [item for _, _, item in indexed]


def has_active_qc_config(qc_cfg: Mapping[str, Any] | None) -> bool:
    """Return True when a template/node QC config is enabled and meaningfully configured."""
    cfg = _as_dict(qc_cfg)
    if not cfg or cfg.get("enabled") is False:
        return False
    repo_url = str(cfg.get("repo_url") or "").strip()
    tag = str(cfg.get("tag") or cfg.get("release_tag") or "").strip()
    entrypoint = str(cfg.get("entrypoint") or "").strip()
    qc_pipeline = str(cfg.get("qc_pipeline") or cfg.get("pipeline") or "").strip()
    if (repo_url and tag) or entrypoint or qc_pipeline:
        return True
    if cfg.get("enabled") is True and any(
        bool(cfg.get(k))
        for k in ("enable_rules", "enable_model_qc", "enable_step_mask", "enable_format_filter", "frontend")
    ):
        return True
    return False


def _infer_specialty(tags: list[str], pipeline_cfg: Mapping[str, Any]) -> str:
    pipe_spec = str(pipeline_cfg.get("specialty") or "").strip().lower()
    if pipe_spec:
        return pipe_spec
    for tag in tags:
        mapped = _TAG_TO_SPECIALTY.get(tag.strip().lower()) or _TAG_TO_SPECIALTY.get(tag.strip())
        if mapped:
            return mapped
    return "general"


def _node_code_to_batch_source(
    node_code: Mapping[str, Any],
    *,
    entrypoint: str = "",
    fallback_code_repo_id: Optional[int] = None,
) -> tuple[Optional[dict[str, Any]], Optional[int]]:
    code = _as_dict(node_code)
    repo_id = _opt_pos_int(code.get("code_repo_id")) or fallback_code_repo_id

    repo_url = str(code.get("repo_url") or "").strip()
    tag = str(code.get("tag") or code.get("release_tag") or "").strip()
    branch = str(code.get("branch") or "").strip()
    ref = str(code.get("ref") or "").strip()
    subdir = str(code.get("subdir") or "").strip()
    obs_path = str(code.get("obs_path") or "").strip()
    require_tag = bool(code.get("require_release_tag", False))

    if not any((repo_url, tag, branch, ref, subdir, obs_path, require_tag)):
        return None, repo_id

    src_type = str(code.get("source_type") or ("obs" if (obs_path and not repo_url) else "git")).strip().lower()
    src: dict[str, Any] = {
        "source_type": src_type,
        "require_release_tag": require_tag,
    }
    if repo_id is not None:
        src["code_repo_id"] = repo_id
    if repo_url:
        src["repo_url"] = repo_url
    if tag:
        src["tag"] = tag
        src["release_tag"] = tag
    if branch:
        src["branch"] = branch
    if ref:
        src["ref"] = ref
    if subdir:
        src["subdir"] = subdir
    if obs_path:
        src["obs_path"] = obs_path
    if entrypoint and entrypoint.endswith(".py") and " " not in entrypoint:
        src["main_python_file"] = entrypoint
    return src, repo_id


def _qc_to_verifier_fields(
    qc_cfg: Mapping[str, Any],
    *,
    qc_source: str,
    harness_type: str = "",
) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
    cfg = _as_dict(qc_cfg)
    canon_h = _resolve_chain_harness(harness_type, fallback="")
    qc_pipeline_preset = str(cfg.get("qc_pipeline") or cfg.get("pipeline") or "").strip().lower()
    repo_url = str(cfg.get("repo_url") or "").strip()
    tag = str(cfg.get("tag") or cfg.get("release_tag") or "").strip()
    subdir = str(cfg.get("subdir") or "").strip()
    entrypoint = str(cfg.get("entrypoint") or "").strip()
    require_release_tag = bool(cfg.get("require_release_tag", False))

    verifier_code_source: Optional[dict[str, Any]] = None
    if repo_url or tag:
        verifier_code_source = {
            "source_type": "git",
            "repo_url": repo_url,
            "tag": tag,
            "release_tag": tag,
            "require_release_tag": require_release_tag,
        }
        if subdir:
            verifier_code_source["subdir"] = subdir

    verifier_config: dict[str, Any] = {
        "enabled": True,
        "enable_rules": bool(cfg.get("enable_rules", True)),
        "qc_source": qc_source,
    }
    if qc_pipeline_preset == "oc_qc_v1118":
        verifier_config["qc_pipeline"] = "oc_qc_v1118"
        verifier_config.setdefault("verifier_script_ref", "annealing@20261112/rule_filter_v4_oc_general.py")
        verifier_config["enable_normalize_pgml2"] = bool(cfg.get("enable_normalize_pgml2", True))
        verifier_config["enable_rules"] = bool(cfg.get("enable_rules", True))
        verifier_config["enable_model_qc"] = bool(cfg.get("enable_model_qc", True))
        verifier_config["model_qc_checks"] = str(cfg.get("model_qc_checks") or "all").strip() or "all"
        verifier_config["enable_step_mask"] = bool(cfg.get("enable_step_mask", True))
        verifier_config["step_mask_version"] = str(cfg.get("step_mask_version") or "v6").strip() or "v6"
        verifier_config["enable_format_filter"] = bool(cfg.get("enable_format_filter", False))
        verifier_config["frontend"] = bool(cfg.get("frontend", False))
    elif qc_pipeline_preset:
        verifier_config["qc_pipeline"] = qc_pipeline_preset

    for bool_key in (
        "enable_model_qc",
        "enable_step_mask",
        "enable_format_filter",
        "enable_normalize_pgml2",
        "frontend",
        "year_drift",
        "allow_long_reasoning",
    ):
        if bool_key in cfg and cfg[bool_key] is not None:
            verifier_config[bool_key] = bool(cfg[bool_key])

    for str_key in ("model_qc_checks", "checks", "step_mask_version", "domain"):
        val = cfg.get(str_key)
        if isinstance(val, str) and val.strip():
            verifier_config[str_key] = val.strip()

    for int_key in ("workers", "min_turns"):
        ival = _opt_pos_int(cfg.get(int_key))
        if ival is not None:
            verifier_config[int_key] = ival

    if entrypoint:
        eff_entry = entrypoint
        # When cloning the default general-agent DSH template and switching the Pipeline node
        # to claude-code / openclaw without explicitly overriding node.qc_override, automatically
        # adapt the inherited DSH rule filter ref to the matching harness rule filter so CC
        # runtime_attachment / compaction windows are not falsely rejected.
        if (
            qc_source == "template_default"
            and eff_entry == "dsh_scripts@20261112/rule_filter_v4_dsh_general.py"
        ):
            if canon_h == "claude-code":
                eff_entry = "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py"
            elif canon_h == "openclaw":
                eff_entry = "annealing@20261112/rule_filter_v4_oc_general.py"
        if _QC_SCRIPT_REF_RE.fullmatch(eff_entry) and "@" in eff_entry:
            verifier_config["verifier_script_ref"] = eff_entry
        else:
            verifier_config["entrypoint"] = eff_entry
            verifier_config["verifier_script"] = eff_entry
    elif canon_h == "openclaw" and not verifier_config.get("verifier_script_ref"):
        verifier_config["verifier_script_ref"] = "annealing@20261112/rule_filter_v4_oc_general.py"
    elif canon_h == "claude-code" and not verifier_config.get("verifier_script_ref"):
        verifier_config["verifier_script_ref"] = "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py"

    if canon_h == "openclaw":
        if verifier_config.get("enable_step_mask") and not verifier_config.get("step_mask_version"):
            verifier_config["step_mask_version"] = "v6"
        if "enable_format_filter" not in verifier_config:
            verifier_config["enable_format_filter"] = False

    return verifier_code_source, verifier_config


def _build_base_model_slots(
    models_cfg: Mapping[str, Any],
    qc_cfg: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    slots: dict[str, Any] = {}
    invite_codes: dict[str, str] = {}
    qc_role = _as_dict(models_cfg.get("qc")) or _as_dict(qc_cfg.get("qc_model"))
    role_sources: tuple[tuple[str, str, dict[str, Any]], ...] = (
        ("main", "main", _as_dict(models_cfg.get("main"))),
        ("evaluator", "evaluator", _as_dict(models_cfg.get("evaluator"))),
        ("user", "simulator", _as_dict(models_cfg.get("user"))),
        ("qc", "qc", qc_role),
    )
    for src_role, slot_key, role_cfg in role_sources:
        mid = str(role_cfg.get("model_name") or role_cfg.get("id") or "").strip()
        url = str(role_cfg.get("url") or role_cfg.get("base_url") or "").strip()
        inv = str(role_cfg.get("invite_code") or "").strip()
        sref = str(role_cfg.get("secret_ref") or "").strip()
        if src_role in ("main", "evaluator", "user") or inv:
            invite_codes[src_role] = inv
        if mid or url or inv or sref:
            slot: dict[str, Any] = {"id": mid, "route": "template"}
            if url:
                slot["base_url"] = url
            if inv:
                slot["invite_code"] = inv
            if sref:
                slot["secret_ref"] = sref
            if slot_key == "qc":
                slot["api_type"] = "openai-completions"
            slots[slot_key] = slot
    return slots, invite_codes


def _apply_harness_api_types(
    stage_slots: dict[str, Any],
    *,
    node_harness: str,
    default_model_api_type: str,
) -> None:
    if node_harness == "claude-code":
        for cc_role in ("main", "evaluator"):
            if isinstance(stage_slots.get(cc_role), dict):
                stage_slots[cc_role].setdefault("api_type", "anthropic-messages")
        for oai_role in ("simulator", "qc"):
            if isinstance(stage_slots.get(oai_role), dict):
                stage_slots[oai_role].setdefault("api_type", "openai-completions")
    elif node_harness == "openclaw":
        for oc_role in ("main", "evaluator"):
            slot_dict = stage_slots.get(oc_role)
            if isinstance(slot_dict, dict):
                slot_mid = str(slot_dict.get("id") or "").strip().lower()
                inferred = (
                    default_model_api_type
                    if (oc_role == "main" and default_model_api_type)
                    else ("anthropic-messages" if ("claude" in slot_mid or "opus" in slot_mid) else "openai-completions")
                )
                slot_dict.setdefault("api_type", inferred)
        for oai_role in ("simulator", "qc"):
            if isinstance(stage_slots.get(oai_role), dict):
                stage_slots[oai_role].setdefault("api_type", "openai-completions")
    elif default_model_api_type and isinstance(stage_slots.get("main"), dict):
        stage_slots["main"].setdefault("api_type", default_model_api_type)
    if isinstance(stage_slots.get("qc"), dict):
        stage_slots["qc"]["api_type"] = "openai-completions"


def _build_secret_free_template_snapshot(
    tpl: Mapping[str, Any],
    *,
    pipeline_cfg: dict[str, Any],
    qc_cfg: dict[str, Any],
    tags: list[str],
    models_cfg: dict[str, Any],
    harness_cfg: dict[str, Any],
    archive_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Produce a frozen, secret-free template snapshot stored on ``chain_batches``."""
    snapshot = {
        "id": int(tpl.get("id") or 0),
        "name": str(tpl.get("name") or ""),
        "description": str(tpl.get("description") or ""),
        "owner": str(tpl.get("owner") or ""),
        "harness_type": str(tpl.get("harness_type") or harness_cfg.get("harness_type") or ""),
        "image_name": str(tpl.get("image_name") or ""),
        "code_repo_id": tpl.get("code_repo_id"),
        "model_api_type": str(tpl.get("model_api_type") or harness_cfg.get("model_api_type") or ""),
        "pipeline_config": copy.deepcopy(pipeline_cfg),
        "qc_config": copy.deepcopy(qc_cfg),
        "tags": list(tags),
        "model_config": copy.deepcopy(models_cfg),
        "harness_config": copy.deepcopy(harness_cfg),
        "archive_config": copy.deepcopy(archive_cfg),
        "updated_at": str(tpl.get("updated_at") or ""),
    }
    assert_no_plaintext_secrets(snapshot, "config_template_snapshot")
    return snapshot


def compile_config_template_for_native_chain(
    template: Mapping[str, Any],
    *,
    explicit_specialty: Optional[str] = None,
    explicit_runner_mode: Optional[str] = None,
    explicit_archive_config: Optional[Mapping[str, Any]] = None,
    explicit_archive_target_obs_path: Optional[str] = None,
) -> dict[str, Any]:
    """Compile a HIVE ``config_templates`` record into complete native chain stage & policy specs.

    Handles multi-node, single-node, and legacy 0-node templates uniformly so any
    ``config_templates`` entry selected from ``/#/native-chains`` compiles cleanly
    without exposing low-level fields in the chain creation drawer.
    """
    tpl = _as_dict(template)
    try:
        pipeline_cfg = normalize_pipeline_config(tpl.get("pipeline_config"))
        qc_cfg = normalize_qc_config(tpl.get("qc_config"))
        tags = normalize_tags(tpl.get("tags"))
        models_cfg = normalize_model_config(
            tpl.get("model_config") if tpl.get("model_config") is not None else tpl.get("models_config"),
            legacy_model_id=str(tpl.get("model_id") or ""),
            legacy_base_url=str(tpl.get("model_base_url") or ""),
            legacy_invite_code=str(tpl.get("invite_code") or ""),
            legacy_agents_json=str(tpl.get("agents_json") or "[]"),
        )
        harness_cfg = normalize_harness_config(
            tpl.get("harness_config"),
            legacy_harness_type=str(tpl.get("harness_type") or "dsh"),
            legacy_model_api_type=str(tpl.get("model_api_type") or ""),
        )
        tpl_archive_cfg = normalize_archive_config(tpl.get("archive_config"))
    except ConfigTemplateValidationError as exc:
        raise ChainValidationError(f"配置模板编译失败: {exc}") from exc

    template_id = int(tpl.get("id") or 0)
    template_name = str(tpl.get("name") or "")
    default_harness = _resolve_chain_harness(
        tpl.get("harness_type") or harness_cfg.get("harness_type"),
        fallback="dsh",
    )
    default_image = str(tpl.get("image_name") or "").strip()
    default_code_repo_id = _opt_pos_int(tpl.get("code_repo_id"))
    default_queue = str(harness_cfg.get("queue_id") or "").strip()
    default_conc = _opt_pos_int(harness_cfg.get("concurrent_num")) or 4
    default_sandbox_cfg_id = _opt_pos_int(harness_cfg.get("sandbox_config_id"))
    default_hc_id = _opt_pos_int(harness_cfg.get("harness_config_id"))
    default_hc_ver_id = _opt_pos_int(harness_cfg.get("harness_config_version_id"))
    default_model_api_type = str(harness_cfg.get("model_api_type") or tpl.get("model_api_type") or "").strip()
    default_extra_params = _as_dict(harness_cfg.get("extra_params"))
    default_timeout_sec = (
        _opt_pos_int(pipeline_cfg.get("timeout_seconds"))
        or _opt_pos_int(harness_cfg.get("timeout_seconds"))
        or _opt_pos_int(default_extra_params.get("timeout_seconds"))
    )
    default_max_ttl_sec = (
        _opt_pos_int(pipeline_cfg.get("max_ttl_seconds"))
        or _opt_pos_int(default_extra_params.get("max_ttl_seconds"))
    )
    default_driver = str(
        harness_cfg.get("produce_driver") or default_extra_params.get("produce_driver") or ""
    ).strip().lower()
    default_obs_upload = str(
        harness_cfg.get("obs_upload_mode") or default_extra_params.get("obs_upload_mode") or ""
    ).strip().lower()
    default_scheme_preset = str(
        harness_cfg.get("scheme_preset") or default_extra_params.get("scheme_preset") or ""
    ).strip()

    base_model_slots, model_invite_codes = _build_base_model_slots(models_cfg, qc_cfg)
    has_tpl_qc = has_active_qc_config(qc_cfg)

    raw_nodes = _extract_ordered_nodes(pipeline_cfg)
    synthesized_zero_node = False
    if not raw_nodes:
        synthesized_zero_node = True
        nodes = [{
            "node_id": "stage-1",
            "name": "阶段 1：批跑与质检" if has_tpl_qc else "阶段 1：批跑生产",
            "order": 0,
            "execution_mode": "produce_and_verify" if has_tpl_qc else "produce_only",
            "harness_type": default_harness,
            "image": default_image,
            "code": {},
            "entrypoint": str(default_extra_params.get("entrypoint") or "").strip(),
            "queue_id": default_queue,
            "max_concurrency": default_conc,
            "sandbox_config_id": default_sandbox_cfg_id,
            "qc_override": None,
        }]
    else:
        nodes = raw_nodes

    # Determine tail stage where template-level default QC mounts automatically
    tail_qc_idx: Optional[int] = None
    if has_tpl_qc:
        last_idx = len(nodes) - 1
        last_mode = str(nodes[last_idx].get("execution_mode") or "").strip().lower()
        if last_mode == "verify_only":
            tail_qc_idx = last_idx
        else:
            prod_indices = [
                i for i, n in enumerate(nodes)
                if str(n.get("execution_mode") or "").strip().lower() != "verify_only"
            ]
            tail_qc_idx = prod_indices[-1] if prod_indices else last_idx

    compiled_stages: list[dict[str, Any]] = []
    for idx, node in enumerate(nodes):
        raw_nid = str(node.get("node_id") or f"stage-{idx + 1}").strip()
        try:
            node_id = sanitize_path_segment(raw_nid, label=f"nodes[{idx}].node_id", allow_sanitize=False)
        except Exception:
            node_id = f"stage-{idx + 1}"
        node_name = str(node.get("name") or node_id).strip()
        node_harness = _resolve_chain_harness(node.get("harness_type"), fallback=default_harness)
        node_image = str(node.get("image") or node.get("image_name") or default_image).strip()
        node_entry = str(node.get("entrypoint") or "").strip()
        batch_src, repo_id = _node_code_to_batch_source(
            node.get("code") or {},
            entrypoint=node_entry,
            fallback_code_repo_id=default_code_repo_id,
        )

        node_qc_ov = _as_dict(node.get("qc_override"))
        explicit_mode = str(node.get("execution_mode") or "").strip().lower()

        verifier_src: Optional[dict[str, Any]] = None
        verifier_cfg: dict[str, Any] = {"enabled": False}
        qc_source = "none"

        if has_active_qc_config(node_qc_ov):
            qc_source = "node_override"
            verifier_src, verifier_cfg = _qc_to_verifier_fields(
                node_qc_ov, qc_source="node_override", harness_type=node_harness
            )
            exec_mode = explicit_mode if explicit_mode in ("produce_and_verify", "verify_only") else "produce_and_verify"
        elif has_tpl_qc and idx == tail_qc_idx:
            qc_source = "template_default"
            verifier_src, verifier_cfg = _qc_to_verifier_fields(
                qc_cfg, qc_source="template_default", harness_type=node_harness
            )
            exec_mode = explicit_mode if explicit_mode in ("produce_and_verify", "verify_only") else "produce_and_verify"
        else:
            exec_mode = explicit_mode if explicit_mode in ("produce_and_verify", "produce_only", "verify_only") else "produce_only"
            if exec_mode in ("produce_and_verify", "verify_only"):
                _, verifier_cfg = _qc_to_verifier_fields(
                    {"enabled": True, "enable_rules": True},
                    qc_source="builtin",
                    harness_type=node_harness,
                )

        node_conc = _opt_pos_int(node.get("max_concurrency")) or default_conc
        node_queue = str(node.get("queue_id") or default_queue).strip()
        node_sbx_cfg_id = _opt_pos_int(node.get("sandbox_config_id")) or default_sandbox_cfg_id
        node_sbx_type = str(node.get("sandbox_type") or "linux").strip().lower() or "linux"

        stage_params: dict[str, Any] = {
            "order": idx,
            "config_template_id": template_id,
            "config_template_name": template_name,
            "tags": list(tags),
            "qc_source": qc_source,
            "model_invite_codes": dict(model_invite_codes),
        }
        if synthesized_zero_node:
            stage_params["synthesized_from_zero_nodes"] = True
        if node_entry:
            stage_params["entrypoint"] = node_entry
        if verifier_cfg.get("entrypoint"):
            stage_params["qc_entrypoint"] = verifier_cfg["entrypoint"]

        explicit_node_hc_id = _opt_pos_int(node.get("harness_config_id"))
        explicit_node_hc_ver_id = _opt_pos_int(node.get("harness_config_version_id"))
        if explicit_node_hc_id is not None:
            stage_params["harness_config_id"] = explicit_node_hc_id
            if explicit_node_hc_ver_id is not None:
                stage_params["harness_config_version_id"] = explicit_node_hc_ver_id
            elif (
                explicit_node_hc_id == default_hc_id
                and default_hc_ver_id is not None
                and node_harness == default_harness
            ):
                stage_params["harness_config_version_id"] = default_hc_ver_id
        elif default_hc_id is not None and node_harness == default_harness:
            # Never inherit a top-level DSH harness_config_id onto a claude-code/openclaw node;
            # let chain_hive_sandbox resolve the DB default scheme matching node_harness instead.
            stage_params["harness_config_id"] = default_hc_id
            if default_hc_ver_id is not None:
                stage_params["harness_config_version_id"] = default_hc_ver_id
        if default_model_api_type:
            stage_params["model_api_type"] = default_model_api_type
        if default_extra_params:
            stage_params["harness_extra_params"] = dict(default_extra_params)

        node_timeout = _opt_pos_int(node.get("timeout_seconds")) or default_timeout_sec
        if node_timeout is not None:
            stage_params["timeout_seconds"] = max(15, min(36000, node_timeout))
        if default_max_ttl_sec is not None:
            stage_params["max_ttl_seconds"] = max(60, min(36000, default_max_ttl_sec))

        node_driver = str(node.get("produce_driver") or default_driver or "").strip().lower()
        if node_driver and node_driver != "auto":
            stage_params["produce_driver"] = node_driver
        node_obs_up = str(node.get("obs_upload_mode") or node.get("obs_upload") or default_obs_upload or "").strip().lower()
        if node_obs_up and node_obs_up != "auto":
            stage_params["obs_upload_mode"] = node_obs_up
        node_scheme = str(node.get("scheme_preset") or default_scheme_preset or "").strip()
        if node_scheme:
            stage_params["scheme_preset"] = node_scheme

        stage_model_slots = copy.deepcopy(base_model_slots)
        raw_node_slots = node.get("model_slots")
        if isinstance(raw_node_slots, Mapping):
            for sk, sv in raw_node_slots.items():
                if isinstance(sv, Mapping) and sv:
                    merged_slot = dict(stage_model_slots.get(sk) or {"route": "template"})
                    merged_slot.update(dict(sv))
                    stage_model_slots[sk] = merged_slot
        _apply_harness_api_types(
            stage_model_slots,
            node_harness=node_harness,
            default_model_api_type=default_model_api_type,
        )

        stage_obj: dict[str, Any] = {
            "node_id": node_id,
            "name": node_name,
            "execution_mode": exec_mode,
            "harness_type": node_harness,
            "image_id": None,
            "image_name": node_image,
            "sandbox_config_id": node_sbx_cfg_id,
            "sandbox_type": node_sbx_type,
            "code_repo_id": repo_id,
            "batch_code_source": batch_src or {},
            "verifier_code_source": verifier_src or {},
            "model_slots": stage_model_slots,
            "queue_id": node_queue,
            "max_concurrency": node_conc,
            "verifier_config": verifier_cfg,
            "stage_params": stage_params,
        }
        compiled_stages.append(stage_obj)

    eff_specialty = (
        str(explicit_specialty).strip().lower()
        if explicit_specialty is not None and str(explicit_specialty).strip()
        else _infer_specialty(tags, pipeline_cfg)
    )
    eff_runner_mode = (
        str(explicit_runner_mode).strip().lower()
        if explicit_runner_mode is not None and str(explicit_runner_mode).strip()
        else str(pipeline_cfg.get("runner_mode") or "auto").strip().lower() or "auto"
    )

    # Merge template default archive policy with optional task-level target path or archive overrides
    eff_archive = copy.deepcopy(tpl_archive_cfg)
    if isinstance(explicit_archive_config, Mapping) and explicit_archive_config:
        for k, v in explicit_archive_config.items():
            if v is not None:
                eff_archive[k] = v
    if explicit_archive_target_obs_path is not None and str(explicit_archive_target_obs_path).strip():
        eff_archive["target_obs_path"] = str(explicit_archive_target_obs_path).strip()

    snapshot = _build_secret_free_template_snapshot(
        tpl,
        pipeline_cfg=pipeline_cfg,
        qc_cfg=qc_cfg,
        tags=tags,
        models_cfg=models_cfg,
        harness_cfg=harness_cfg,
        archive_cfg=tpl_archive_cfg,
    )

    return {
        "topology": str(pipeline_cfg.get("topology") or "linear"),
        "specialty": eff_specialty,
        "runner_mode": eff_runner_mode,
        "stages": compiled_stages,
        "archive_config": eff_archive,
        "config_template_id": template_id,
        "config_template_name": template_name,
        "config_template_snapshot": snapshot,
    }
