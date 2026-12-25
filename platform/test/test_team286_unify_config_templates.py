# -*- coding: utf-8 -*-
"""TEAM-286: Unify HIVE native chain orchestration onto config_templates & deprecate chain_profiles writes.

Covers:
1. config_templates archive_config & extended chain/QC/model fields CRUD + legacy default compatibility
2. POST /api/chains with config_template_id + minimal task-level inputs compiles full stages,
   dual Git sources, 4-role model slots, QC toggles, timeout/driver/sandbox, and merged archive policy
3. Legacy 0-node config_templates synthesize 1 executable stage cleanly
4. Snapshot decoupling: mutating or deleting the source config_template never alters persisted chain_batches
5. Strict per-owner isolation on config_template_id & GET /api/chains/options
6. Soft deprecation of chain_profiles write paths (POST/PUT -> 410 Gone) + read-only GET with Deprecation header
7. 100% backward compatibility loading pre-TEAM-286 legacy chain_batches (no config_template_id/snapshot)
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PLATFORM_DIR = Path(__file__).resolve().parents[1]
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))

from api.core import config as config_mod  # noqa: E402
from api.core import database as db  # noqa: E402
from api.core import security  # noqa: E402
from api.routers import chains as chains_router  # noqa: E402
from api.routers import config_templates as ct_router  # noqa: E402
from api.services import chain_archive, chain_executor, chain_scheduler  # noqa: E402


@pytest.fixture()
def unified_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "platform.db"
    inst_dir = tmp_path / "instances"
    archive_dir = tmp_path / "archive_mirror"
    monkeypatch.setattr(config_mod.settings, "DB_PATH", str(db_path))
    monkeypatch.setattr(config_mod.settings, "INSTANCE_DIR", str(inst_dir))
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-286-unify-secret-key-0123456789")
    monkeypatch.setattr(config_mod.settings, "OBS_BUCKET", "obs://test-chain-bucket")
    monkeypatch.setenv("HIVE_CHAIN_ARCHIVE_LOCAL_ROOT", str(archive_dir))
    monkeypatch.setenv("HIVE_CHAIN_ARCHIVE_OBS_DISABLE", "1")

    security.invalidate_user_cache()
    db.init_db()
    db.init_db()  # idempotent migration check

    with db.get_connection() as conn:
        for uname, role in (("admin", "admin"), ("alice", "operator"), ("bob", "operator"), ("viewer1", "viewer")):
            conn.execute(
                "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
                (uname, security.get_password_hash("pass1234"), role),
            )
        conn.execute(
            """INSERT INTO task_queues (id, name, max_concurrent, specialty, max_concurrency, enabled, paused, created_by)
               VALUES ('q-fe', '前端队列', 10, 'frontend', 16, 1, 0, 'admin')"""
        )
        conn.execute(
            """INSERT INTO task_queues (id, name, max_concurrent, specialty, max_concurrency, enabled, paused, created_by)
               VALUES ('q-gen', '通用队列', 10, 'general', 32, 1, 0, 'admin')"""
        )

    app = FastAPI()
    app.include_router(ct_router.router)
    app.include_router(chains_router.router)
    client = TestClient(app)

    tokens = {
        uname: security.create_access_token({"sub": uname})
        for uname in ("admin", "alice", "bob", "viewer1")
    }

    def auth(uname: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {tokens[uname]}"}

    chain_scheduler.set_stage_runner(None)
    chain_archive.set_obs_uploader(None)
    yield {"client": client, "auth": auth, "db_path": db_path, "inst_dir": inst_dir}
    chain_scheduler.wait_for_all_drivers(timeout=5.0)
    chain_scheduler.set_stage_runner(None)
    chain_archive.set_obs_uploader(None)


def _rich_multi_stage_template_payload() -> dict:
    return {
        "name": "前端双阶段-含归档策略模板",
        "description": "DSH 生产 + 独立复检 + 自动流式归档",
        "harness_type": "dsh",
        "image_name": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03-dsh-subagent-2522",
        "pipeline_config": {
            "enabled": True,
            "topology": "linear",
            "runner_mode": "local_sandbox",
            "specialty": "frontend",
            "nodes": [
                {
                    "node_id": "stage-1-produce",
                    "name": "阶段1 生产+内联质检",
                    "execution_mode": "produce_and_verify",
                    "harness_type": "lego",
                    "image": "multiharness:26.12.03-dsh-subagent-2522",
                    "code": {
                        "source_type": "git",
                        "repo_url": "https://git.example.com/team/general-agent.git",
                        "tag": "release-20261217",
                        "subdir": "modules/02-batch-run/openclaw-task",
                        "require_release_tag": False,
                    },
                    "entrypoint": "harness_automation.py",
                    "queue_id": "q-fe",
                    "max_concurrency": 8,
                    "sandbox_config_id": 3,
                    "timeout_seconds": 7200,
                    "produce_driver": "lego",
                    "obs_upload_mode": "disabled",
                    "harness_config_id": 12,
                    "qc_override": {
                        "enabled": True,
                        "repo_url": "https://git.example.com/team/general-agent.git",
                        "tag": "release-20261217",
                        "subdir": "modules/03-trajectory-qa/qc_scripts",
                        "entrypoint": "dsh_scripts@20261112/rule_filter_v4_dsh_general.py",
                        "require_release_tag": False,
                        "enable_rules": True,
                        "enable_model_qc": False,
                        "enable_step_mask": True,
                        "enable_format_filter": True,
                        "frontend": True,
                        "workers": 4,
                        "min_turns": 2,
                    },
                },
                {
                    "node_id": "stage-2-verify",
                    "name": "阶段2 独立复检",
                    "execution_mode": "verify_only",
                    "harness_type": "dsh",
                    "image": "multiharness:verify-v2",
                    "queue_id": "q-gen",
                    "max_concurrency": 4,
                    "timeout_seconds": 1800,
                },
            ],
        },
        "qc_config": {
            "enabled": True,
            "repo_url": "https://git.example.com/team/general-agent.git",
            "tag": "release-20261217",
            "subdir": "modules/03-trajectory-qa/qc_scripts",
            "entrypoint": "",
            "require_release_tag": False,
            "enable_rules": True,
            "enable_model_qc": True,
            "enable_step_mask": True,
            "enable_format_filter": False,
            "frontend": True,
            "workers": 3,
            "min_turns": 1,
        },
        "archive_config": {
            "enabled": True,
            "mode": "auto_streaming",
            "target_obs_path": "obs://test-chain-bucket/archive/tpl_default",
            "micro_batch_size": 12,
            "allow_override_at_archive": True,
            "only_final_passed": True,
            "upload_to_obs": False,
        },
        "tags": ["前端", "代码"],
        "model_config": {
            "main": {
                "model_name": "deepseek-v4.1-flash-1214",
                "url": "http://llm-gateway.example.internal:8082/v1",
                "invite_code": "self_host",
            },
            "evaluator": {
                "model_name": "deepseek-v4.1-flash",
                "url": "http://llm-gateway.example.internal:8082/",
                "invite_code": "eval_inv",
            },
            "user": {
                "model_name": "gemini-3.5-flash",
                "url": "http://llm-gateway.example.internal:8082/v1",
                "invite_code": "user_inv",
            },
            "qc": {
                "model_name": "qc-judge-v2",
                "url": "http://llm-gateway.example.internal:8082/v1",
                "invite_code": "qc_inv",
                "secret_ref": "env:QC_API_KEY",
            },
        },
        "harness_config": {
            "harness_type": "dsh",
            "harness_config_id": 12,
            "harness_config_version_id": 19,
            "model_api_type": "openai-completions",
            "sandbox_config_id": 3,
            "queue_id": "q-fe",
            "concurrent_num": 8,
            "timeout_seconds": 14400,
            "produce_driver": "dsh",
            "obs_upload_mode": "disabled",
            "extra_params": {"max_turns": 30},
        },
    }


def test_config_template_archive_and_extended_fields_crud_and_legacy_compat(unified_env):
    client = unified_env["client"]
    auth_alice = unified_env["auth"]("alice")

    # 1. Create template with full archive_config + QC toggles + 4 models + stage params
    r = client.post("/api/config-templates", json=_rich_multi_stage_template_payload(), headers=auth_alice)
    assert r.status_code == 200, r.text
    tpl = r.json()
    tid = tpl["id"]
    assert tpl["archive_config"]["enabled"] is True
    assert tpl["archive_config"]["mode"] == "auto_streaming"
    assert tpl["archive_config"]["micro_batch_size"] == 12
    assert tpl["archive_config"]["target_obs_path"] == "obs://test-chain-bucket/archive/tpl_default"
    assert tpl["archive_config"]["upload_to_obs"] is False
    assert tpl["qc_config"]["enable_model_qc"] is True
    assert tpl["qc_config"]["workers"] == 3
    assert tpl["qc_config"]["min_turns"] == 1
    assert tpl["model_config"]["qc"]["model_name"] == "qc-judge-v2"
    assert tpl["model_config"]["qc"]["secret_ref"] == "env:QC_API_KEY"
    assert tpl["pipeline_config"]["nodes"][0]["timeout_seconds"] == 7200
    assert tpl["pipeline_config"]["nodes"][0]["produce_driver"] == "lego"
    assert tpl["harness_config"]["timeout_seconds"] == 14400

    # 2. Update archive_config
    r_upd = client.put(
        f"/api/config-templates/{tid}",
        json={"archive_config": {"enabled": True, "mode": "manual", "micro_batch_size": 25}},
        headers=auth_alice,
    )
    assert r_upd.status_code == 200, r_upd.text
    assert r_upd.json()["archive_config"]["mode"] == "manual"
    assert r_upd.json()["archive_config"]["micro_batch_size"] == 25

    # 3. Fail-Closed archive validation on config_templates
    bad_trav = client.post(
        "/api/config-templates",
        json={
            "name": "bad-arch-path",
            "archive_config": {"enabled": True, "mode": "manual", "target_obs_path": "obs://test-chain-bucket/archive/../escape"},
        },
        headers=auth_alice,
    )
    assert bad_trav.status_code == 400

    bad_only_pass = client.post(
        "/api/config-templates",
        json={
            "name": "bad-only-pass",
            "archive_config": {"enabled": True, "mode": "manual", "only_final_passed": False},
        },
        headers=auth_alice,
    )
    assert bad_only_pass.status_code == 400

    # 4. Legacy row without archive_config_json returns backward-compatible default
    with sqlite3.connect(unified_env["db_path"]) as conn:
        cur = conn.execute(
            """INSERT INTO config_templates
               (name, owner, harness_type, model_id, model_base_url, invite_code)
               VALUES ('存量旧模板', 'alice', 'openclaw', 'glm-legacy', 'http://old/v1', 'pangu')"""
        )
        legacy_id = int(cur.lastrowid)

    r_leg = client.get(f"/api/config-templates/{legacy_id}", headers=auth_alice)
    assert r_leg.status_code == 200
    leg = r_leg.json()
    assert leg["archive_config"]["enabled"] is False
    assert leg["archive_config"]["mode"] == "manual"
    assert leg["archive_config"]["micro_batch_size"] == 20
    assert leg["archive_config"]["only_final_passed"] is True


def test_create_chain_from_config_template_compiles_decouples_and_enforces_owner_isolation(unified_env):
    client = unified_env["client"]
    auth_alice = unified_env["auth"]("alice")
    auth_bob = unified_env["auth"]("bob")

    tpl_res = client.post("/api/config-templates", json=_rich_multi_stage_template_payload(), headers=auth_alice)
    assert tpl_res.status_code == 200, tpl_res.text
    tid = tpl_res.json()["id"]

    # GET /api/chains/options exposes current user's config_templates only (per-owner isolation)
    alice_opts = client.get("/api/chains/options", headers=auth_alice).json()
    bob_opts = client.get("/api/chains/options", headers=auth_bob).json()
    assert any(t["id"] == tid for t in alice_opts["config_templates"])
    assert not any(t["id"] == tid for t in bob_opts["config_templates"])

    # Bob cannot reference Alice's config_template_id -> 404
    r_cross = client.post(
        "/api/chains",
        json={"name": "cross-owner", "config_template_id": tid, "case_ids": ["c-1"]},
        headers=auth_bob,
    )
    assert r_cross.status_code == 404

    # Conflict: config_template_id + stages -> 400
    r_dup_stages = client.post(
        "/api/chains",
        json={
            "name": "dup-stages",
            "config_template_id": tid,
            "case_ids": ["c-1"],
            "stages": [{"node_id": "s1", "execution_mode": "produce_only"}],
        },
        headers=auth_alice,
    )
    assert r_dup_stages.status_code == 400

    # Minimalist POST /api/chains: ONLY config_template_id + task-level inputs
    r_batch = client.post(
        "/api/chains",
        json={
            "config_template_id": tid,
            "name": "极简表单创建的链式批次",
            "description": "任务级备注",
            "obs_root": "obs://test-chain-bucket/chains/minimal-run-01",
            "archive_target_obs_path": "obs://test-chain-bucket/archive/task_override_01",
            "case_ids": ["case-001", "case-002"],
            "auto_start": False,
        },
        headers=auth_alice,
    )
    assert r_batch.status_code == 200, r_batch.text
    batch = r_batch.json()
    bid = batch["id"]

    assert batch["config_template_id"] == tid
    assert batch["config_template_name"] == "前端双阶段-含归档策略模板"
    assert batch["specialty"] == "frontend"
    assert batch["runner_mode"] == "local_sandbox"
    assert batch["obs_root"] == "obs://test-chain-bucket/chains/minimal-run-01"
    assert batch["total_cases"] == 2

    # Archive policy inherited from template, target path overridden by task-level input
    assert batch["archive_config"]["enabled"] is True
    assert batch["archive_config"]["mode"] == "auto_streaming"
    assert batch["archive_config"]["micro_batch_size"] == 12
    assert batch["archive_config"]["target_obs_path"] == "obs://test-chain-bucket/archive/task_override_01"

    # Compiled stages fidelity
    assert len(batch["stages"]) == 2
    s0, s1 = batch["stages"][0], batch["stages"][1]
    assert s0["node_id"] == "stage-1-produce"
    assert s0["execution_mode"] == "produce_and_verify"
    assert s0["harness_type"] == "lego"
    assert s0["queue_id"] == "q-fe"
    assert s0["max_concurrency"] == 8
    assert s0["sandbox_config_id"] == 3
    assert s0["stage_params"]["timeout_seconds"] == 7200
    assert s0["stage_params"]["produce_driver"] == "lego"
    assert s0["stage_params"]["harness_config_id"] == 12
    assert s0["batch_code_source"]["tag"] == "release-20261217"
    assert s0["verifier_code_source"]["subdir"] == "modules/03-trajectory-qa/qc_scripts"
    assert s0["verifier_config"]["verifier_script_ref"] == "dsh_scripts@20261112/rule_filter_v4_dsh_general.py"
    assert s0["verifier_config"]["enable_step_mask"] is True
    assert s0["verifier_config"]["enable_format_filter"] is True
    assert s0["verifier_config"]["frontend"] is True
    assert s0["verifier_config"]["workers"] == 4
    assert s0["verifier_config"]["min_turns"] == 2
    assert s0["model_slots"]["main"]["id"] == "deepseek-v4.1-flash-1214"
    assert s0["model_slots"]["main"]["invite_code"] == "self_host"
    assert s0["model_slots"]["evaluator"]["invite_code"] == "eval_inv"
    assert s0["model_slots"]["simulator"]["id"] == "gemini-3.5-flash"
    assert s0["model_slots"]["qc"]["id"] == "qc-judge-v2"
    assert s0["model_slots"]["qc"]["secret_ref"] == "env:QC_API_KEY"

    assert s1["node_id"] == "stage-2-verify"
    assert s1["execution_mode"] == "verify_only"
    assert s1["queue_id"] == "q-gen"
    assert s1["verifier_config"]["qc_source"] == "template_default"
    assert s1["verifier_config"]["enable_model_qc"] is True
    assert s1["verifier_config"]["workers"] == 3

    # Snapshot decoupling: mutate and then delete the original config_template!
    r_mut = client.put(
        f"/api/config-templates/{tid}",
        json={
            "name": "已修改后的模板名",
            "archive_config": {"enabled": False, "mode": "manual", "micro_batch_size": 99},
            "model_config": {
                "main": {"model_name": "mutated-model-v9", "url": "http://mut/v1", "invite_code": "mut"}
            },
        },
        headers=auth_alice,
    )
    assert r_mut.status_code == 200
    assert client.delete(f"/api/config-templates/{tid}", headers=auth_alice).status_code == 200

    # Persisted batch snapshot & compiled stages MUST remain completely unchanged
    r_after = client.get(f"/api/chains/{bid}", headers=auth_alice)
    assert r_after.status_code == 200
    after = r_after.json()
    assert after["config_template_id"] == tid
    assert after["config_template_name"] == "前端双阶段-含归档策略模板"
    assert after["archive_config"]["enabled"] is True
    assert after["archive_config"]["mode"] == "auto_streaming"
    assert after["archive_config"]["micro_batch_size"] == 12
    assert after["stages"][0]["model_slots"]["main"]["id"] == "deepseek-v4.1-flash-1214"
    assert after["config_template_snapshot"]["name"] == "前端双阶段-含归档策略模板"


def test_zero_node_legacy_template_compiles_and_executes_with_auto_archive(unified_env):
    client = unified_env["client"]
    auth_alice = unified_env["auth"]("alice")

    # Create a legacy-style 0-node template with enabled QC & auto_streaming archive
    r_tpl = client.post(
        "/api/config-templates",
        json={
            "name": "零节点单阶段自动编译模板",
            "harness_type": "openclaw",
            "image_name": "multiharness:oc-v1",
            "model_config": {
                "main": {"model_name": "deepseek-v4.1-flash", "url": "http://m/v1", "invite_code": "self_host"}
            },
            "harness_config": {
                "harness_type": "openclaw",
                "queue_id": "q-gen",
                "concurrent_num": 6,
            },
            "qc_config": {
                "enabled": True,
                "qc_pipeline": "oc_qc_v1118",
                "enable_rules": True,
                "enable_model_qc": True,
                "enable_step_mask": True,
            },
            "archive_config": {
                "enabled": True,
                "mode": "auto_streaming",
                "micro_batch_size": 1,
                "target_obs_path": "obs://test-chain-bucket/archive/zero_node_auto",
                "upload_to_obs": False,
            },
        },
        headers=auth_alice,
    )
    assert r_tpl.status_code == 200, r_tpl.text
    tid = r_tpl.json()["id"]

    # Fake runner writing valid trajectory so auto_streaming archive succeeds end-to-end
    async def fake_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        obs_base = ctx.stage_obs_uri.rstrip("/")
        local_dir = (
            chain_executor.chain_local_mirror_root(ctx.batch_id)
            / "tasks"
            / ctx.case_id
            / ctx.node_id
            / f"attempt-{int(ctx.attempt):03d}"
            / "rollout"
        )
        local_dir.mkdir(parents=True, exist_ok=True)
        traj_file = local_dir / "verified_trajectory.jsonl"
        traj_file.write_text(
            json.dumps(
                {
                    "case_id": ctx.case_id,
                    "messages": [
                        {"role": "user", "content": "hi"},
                        {"role": "assistant", "content": "ok", "weight": 1.0},
                    ],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        now = chain_archive._utc_now()
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}",
            sandbox_released=True,
            sandbox_released_at=now,
            status="pass",
            verdict="pass",
            obs_uri=obs_base + "/",
            traj_uuid=ctx.traj_uuid,
            receipt={
                "decision": "pass",
                "outputs": {
                    "verified_trajectory_obs_uri": f"{obs_base}/rollout/verified_trajectory.jsonl",
                    "workspace_obs_uri": f"{obs_base}/rollout/workspace",
                },
            },
        )

    chain_scheduler.set_stage_runner(fake_runner)

    r_batch = client.post(
        "/api/chains",
        json={
            "config_template_id": tid,
            "name": "零节点模板自动执行批次",
            "case_ids": ["case-z1"],
            "auto_start": True,
        },
        headers=auth_alice,
    )
    assert r_batch.status_code == 200, r_batch.text
    bid = r_batch.json()["id"]
    assert len(r_batch.json()["stages"]) == 1
    assert r_batch.json()["stages"][0]["execution_mode"] == "produce_and_verify"
    assert r_batch.json()["stages"][0]["verifier_config"]["qc_pipeline"] == "oc_qc_v1118"
    assert r_batch.json()["stages"][0]["stage_params"]["synthesized_from_zero_nodes"] is True

    # Wait for batch completion & auto archive
    for _ in range(60):
        cur = client.get(f"/api/chains/{bid}", headers=auth_alice).json()
        if cur["status"] == "completed" and cur["archive_summary"]["archived_count"] == 1:
            break
        time.sleep(0.05)

    final_b = client.get(f"/api/chains/{bid}", headers=auth_alice).json()
    assert final_b["status"] == "completed"
    assert final_b["archive_summary"]["archived_count"] == 1
    assert final_b["archive_summary"]["enabled"] is True
    assert final_b["archive_summary"]["mode"] == "auto_streaming"


def test_chain_profiles_write_deprecation_and_historical_batches_backward_compat(unified_env):
    client = unified_env["client"]
    auth_op = unified_env["auth"]("alice")
    auth_viewer = unified_env["auth"]("viewer1")

    # 1. chain_profiles write paths softly deprecated -> 410 Gone (preserving 401/403 RBAC)
    assert client.post("/api/chains/profiles", json={"name": "x", "stages": []}).status_code == 401
    assert client.post("/api/chains/profiles", json={"name": "x", "stages": []}, headers=auth_viewer).status_code == 403

    r_post = client.post(
        "/api/chains/profiles",
        json={"name": "deprecated-prof", "stages": [{"node_id": "s1"}]},
        headers=auth_op,
    )
    assert r_post.status_code == 410
    assert r_post.headers.get("deprecation") == "true"
    assert r_post.headers.get("x-deprecated-replacement") == "/api/config-templates"

    r_put = client.put("/api/chains/profiles/old-prof-1", json={"name": "updated"}, headers=auth_op)
    assert r_put.status_code == 410
    assert r_put.headers.get("deprecation") == "true"

    # 2. Seed a legacy chain_profile row + a legacy pre-TEAM-286 chain_batch row directly in SQLite
    with db.get_connection() as conn:
        conn.execute(
            """INSERT INTO chain_profiles
               (id, name, description, specialty, topology, runner_mode, stages_json, created_by)
               VALUES ('cprof-legacy', '历史模板', 'legacy', 'general', 'linear', 'local_sandbox', '[]', 'admin')"""
        )
        conn.execute(
            """INSERT INTO chain_batches
               (id, seq, name, description, specialty, topology, obs_root, runner_mode,
                cases_json, total_cases, status, config_json, archive_config_json, archive_state_json, created_by)
               VALUES ('Chain-20261220-001', 99, '历史旧批次', 'TEAM-273 遗留批次', 'general', 'linear',
                       'obs://test-chain-bucket/chains/Chain-20261220-001', 'local_sandbox',
                       '["old-c1"]', 1, 'completed', '{"topology":"linear"}', '{}', '{}', 'alice')"""
        )
        conn.execute(
            """INSERT INTO chain_stages
               (batch_id, stage_index, node_id, name, execution_mode, harness_type, queue_id, max_concurrency)
               VALUES ('Chain-20261220-001', 0, 'stage-1', '旧阶段1', 'produce_and_verify', 'dsh', 'q-gen', 2)"""
        )
        conn.execute(
            """INSERT INTO chain_cases
               (batch_id, case_id, case_index, input_spec_json, current_stage_index, status, final_verdict,
                case_obs_root, case_index_obs_uri)
               VALUES ('Chain-20261220-001', 'old-c1', 0, '{}', 0, 'completed', 'pass',
                       'obs://test-chain-bucket/chains/Chain-20261220-001/tasks/old-c1/',
                       'obs://test-chain-bucket/chains/Chain-20261220-001/tasks/old-c1/case_index.json')"""
        )

    # Read-only GET /api/chains/profiles still works with Deprecation header, and DELETE cleans up old profile
    r_list_p = client.get("/api/chains/profiles", headers=auth_viewer)
    assert r_list_p.status_code == 200
    assert r_list_p.headers.get("deprecation") == "true"
    assert r_list_p.json()["deprecated"] is True
    assert any(p["id"] == "cprof-legacy" for p in r_list_p.json()["items"])

    r_get_p = client.get("/api/chains/profiles/cprof-legacy", headers=auth_viewer)
    assert r_get_p.status_code == 200
    assert r_get_p.headers.get("deprecation") == "true"

    r_del_p = client.delete("/api/chains/profiles/cprof-legacy", headers=auth_op)
    assert r_del_p.status_code == 200
    assert r_del_p.json()["deleted"] is True

    # 3. Historical chain_batches load 100% cleanly across list, detail, funnel, cases, archive
    r_list = client.get("/api/chains", headers=auth_viewer)
    assert r_list.status_code == 200
    hit = next(b for b in r_list.json()["items"] if b["id"] == "Chain-20261220-001")
    assert hit["config_template_id"] is None
    assert hit["config_template_name"] == ""

    r_det = client.get("/api/chains/Chain-20261220-001", headers=auth_viewer)
    assert r_det.status_code == 200
    assert len(r_det.json()["stages"]) == 1
    assert "config_template_snapshot" not in r_det.json()

    assert client.get("/api/chains/Chain-20261220-001/funnel", headers=auth_viewer).status_code == 200
    assert client.get("/api/chains/Chain-20261220-001/cases", headers=auth_viewer).status_code == 200
    assert client.get("/api/chains/Chain-20261220-001/archive", headers=auth_viewer).status_code == 200
