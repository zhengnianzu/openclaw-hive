"""Pydantic schemas for HIVE native per-case multi-stage chain orchestration (TEAM-273)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class ChainCodeSourceSpec(BaseModel):
    code_repo_id: Optional[int] = None
    source_type: str = "git"  # git | obs | repo_ref
    repo_url: str = ""
    ref: str = ""
    release_tag: str = ""
    branch: str = ""
    tag: str = ""
    commit_sha: str = ""
    subdir: str = ""
    obs_path: str = ""
    require_release_tag: bool = False
    allowed_tag_patterns: Optional[List[str]] = None
    mount_dir: str = ""


class ChainReleaseTagValidateRequest(BaseModel):
    """Pre-check request for /native-chains release-tag admission."""
    repo_url: str = ""
    code_repo_id: Optional[int] = None
    ref: str = ""
    release_tag: str = ""
    tag: str = ""
    branch: str = ""
    subdir: str = ""
    require_release_tag: bool = True
    allowed_tag_patterns: Optional[List[str]] = None


class ChainModelSlotSpec(BaseModel):
    id: str = ""
    base_url: str = ""
    api_type: str = ""
    route: str = "template"
    invite_code: str = ""
    max_tokens: Optional[int] = None
    secret_ref: str = ""


class ChainVerifierConfig(BaseModel):
    enabled: bool = True
    verifier_script_ref: str = ""
    verifier_dir: str = ""
    domain: str = ""
    enable_normalize_pgml2: bool = True
    enable_rules: bool = True
    enable_model_qc: bool = False
    enable_step_mask: bool = False
    enable_format_filter: Optional[bool] = None
    frontend: bool = False
    model_qc_checks: str = "all"
    step_mask_version: str = "auto"
    min_turns: int = 1
    workers: int = 2
    reject_if_contains: List[str] = Field(default_factory=list)
    require_keywords: List[str] = Field(default_factory=list)
    extra: Dict[str, Any] = Field(default_factory=dict)


class ChainStageCreate(BaseModel):
    node_id: str
    name: str = ""
    execution_mode: str = "produce_and_verify"  # produce_and_verify | produce_only | verify_only
    harness_type: str = "dsh"
    image_id: Optional[int] = None
    image_name: str = ""
    sandbox_config_id: Optional[int] = None
    sandbox_type: str = "linux"
    code_repo_id: Optional[int] = None
    batch_code_source: Optional[Dict[str, Any]] = None
    verifier_code_source: Optional[Dict[str, Any]] = None
    model_slots: Dict[str, Any] = Field(default_factory=dict)
    queue_id: str = ""
    max_concurrency: int = 4
    verifier_config: Dict[str, Any] = Field(default_factory=dict)
    stage_params: Dict[str, Any] = Field(default_factory=dict)


class ChainCaseInput(BaseModel):
    case_id: str
    prompt: str = ""
    task_config_path: str = ""
    artifact_uri: str = ""
    obs_inputs: Dict[str, Any] = Field(default_factory=dict)
    metadata: Dict[str, Any] = Field(default_factory=dict)
    simulate_by_stage: Dict[str, Any] = Field(default_factory=dict)


class ChainObsCasesPreviewRequest(BaseModel):
    """Read-only preview request scanning OBS ``task_configs/`` and validating 4 OBS paths (TEAM-279)."""
    registration_id: Optional[int] = None
    task_configs_obs: str = ""
    skills_obs: str = ""
    agents_obs: str = ""
    environments_obs: str = ""
    sample_limit: Optional[int] = Field(default=None, ge=1)
    preview_limit: int = Field(default=10, ge=1, le=100)


class ChainArchiveConfig(BaseModel):
    """Optional final archive configuration for a native chain batch/profile (TEAM-280)."""
    enabled: bool = False
    mode: str = "manual"  # auto_streaming | manual
    target_obs_path: str = ""
    target_obs_uri: Optional[str] = None
    archive_target: Optional[str] = None
    archive_subdir: Optional[str] = None
    micro_batch_size: int = 20
    allow_override_at_archive: bool = True
    only_final_passed: bool = True
    uuid_map_filename: str = "uuid_map.json"
    archive_format: str = "uuid_map_v1"
    upload_to_obs: bool = True


class ChainArchiveTriggerRequest(BaseModel):
    """Trigger or retry final archiving for a native chain batch (TEAM-280 / TEAM-307)."""
    target_obs_path: Optional[str] = None
    target_obs_uri: Optional[str] = None
    archive_target: Optional[str] = None
    archive_subdir: Optional[str] = None
    case_ids: Optional[List[str]] = None
    retry_failed: bool = False
    only_final_passed: bool = True
    upload_to_obs: Optional[bool] = None
    async_mode: bool = False


class ChainBatchCreate(BaseModel):
    name: str
    task_name: str = ""
    description: str = ""
    config_template_id: Optional[int] = None
    allow_stage_overrides: bool = False
    specialty: str = "general"
    topology: str = "linear"  # v1 enforces linear; fan_in reserved for v2
    obs_root: str = ""
    registration_id: Optional[int] = None
    dataset_obs_path: str = ""
    task_configs_obs: str = ""
    skills_obs: str = ""
    agents_obs: str = ""
    environments_obs: str = ""
    default_skills: str = ""
    start_index: int = Field(default=0, ge=0)
    sample_limit: Optional[int] = Field(default=None, ge=1)
    runner_mode: str = "auto"  # auto | local_sandbox | hive_sandbox
    cases: List[ChainCaseInput] = Field(default_factory=list)
    case_ids: List[str] = Field(default_factory=list)
    case_count: Optional[int] = None
    stages: List[ChainStageCreate] = Field(default_factory=list)
    profile_id: Optional[str] = None
    archive_config: Optional[Dict[str, Any]] = None
    archive_target_obs_path: Optional[str] = None
    create_params: Optional[Dict[str, Any]] = None
    auto_start: bool = False


class ChainProfileCreate(BaseModel):
    """Create a reusable named HIVE native chain profile (TEAM-255)."""
    id: Optional[str] = None
    name: str
    description: str = ""
    specialty: str = "general"
    topology: str = "linear"
    obs_root: str = ""
    runner_mode: str = "auto"
    stages: List[ChainStageCreate] = Field(default_factory=list)
    default_batch_code_source: Optional[Dict[str, Any]] = None
    default_verifier_code_source: Optional[Dict[str, Any]] = None
    run_config: Dict[str, Any] = Field(default_factory=dict)
    archive_config: Optional[Dict[str, Any]] = None
    is_default: bool = False


class ChainProfileUpdate(BaseModel):
    """Update an existing named HIVE native chain profile (TEAM-255)."""
    name: Optional[str] = None
    description: Optional[str] = None
    specialty: Optional[str] = None
    topology: Optional[str] = None
    obs_root: Optional[str] = None
    runner_mode: Optional[str] = None
    stages: Optional[List[ChainStageCreate]] = None
    default_batch_code_source: Optional[Dict[str, Any]] = None
    default_verifier_code_source: Optional[Dict[str, Any]] = None
    run_config: Optional[Dict[str, Any]] = None
    archive_config: Optional[Dict[str, Any]] = None
    is_default: Optional[bool] = None


class ChainRerunRequest(BaseModel):
    case_ids: List[str] = Field(default_factory=list)
    stage_index: Optional[int] = None
    node_id: Optional[str] = None
    only_failed_or_rejected: bool = False
    continue_downstream: bool = True
    allow_without_upstream_pass: bool = False


class ChainStageFunnelItem(BaseModel):
    stage_index: int
    node_id: str
    name: str
    execution_mode: str
    queue_id: str = ""
    max_concurrency: int = 4
    image_name: str = ""
    total: int = 0
    pending: int = 0
    queued: int = 0
    running: int = 0
    pass_count: int = 0
    reject_count: int = 0
    error_count: int = 0
    skipped_count: int = 0
    cancelled_count: int = 0
    active_sandboxes: int = 0
    pass_rate: float = 0.0


class ChainStageRunInfo(BaseModel):
    id: int
    batch_id: str
    case_id: str
    stage_index: int
    node_id: str
    attempt: int
    execution_mode: str
    status: str
    verdict: str = ""
    sandbox_id: str = ""
    sandbox_released: bool = False
    sandbox_released_at: Optional[str] = None
    queue_id: str = ""
    traj_uuid: str = ""
    obs_uri: str = ""
    obs_browser_url: Optional[str] = None
    upstream_obs_uri: str = ""
    receipt: Dict[str, Any] = Field(default_factory=dict)
    error_code: str = ""
    error_message: str = ""
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    updated_at: Optional[str] = None
