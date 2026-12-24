# -*- coding: utf-8 -*-
"""TEAM-329: Backend compatibility tests for full multi-tab native chain submission & UI alignment fields."""

from __future__ import annotations

from pathlib import Path
import sys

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
from api.routers import config_templates as tpl_router  # noqa: E402
from api.services import chain_obs_loader  # noqa: E402
from api.services import chain_scheduler  # noqa: E402


@pytest.fixture()
def team329_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "platform.db"
    inst_dir = tmp_path / "instances"
    hive_root = tmp_path / "hive_root"
    inst_dir.mkdir(parents=True, exist_ok=True)
    (hive_root / "platform").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config_mod.settings, "DB_PATH", str(db_path))
    monkeypatch.setattr(config_mod.settings, "INSTANCE_DIR", str(inst_dir))
    monkeypatch.setattr(config_mod.settings, "HIVE_ROOT", str(hive_root))
    monkeypatch.setattr(config_mod.settings, "OBS_BUCKET", "obs://test-chain-bucket")
    monkeypatch.setattr(config_mod.settings, "EXTERNAL_OBS_URL", "https://obs.example.test")
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-329-test-secret-key-0123456789")
    monkeypatch.setenv("CHAIN_RUNNER_MODE", "local_sandbox")
    security.invalidate_user_cache()
    chain_scheduler.set_stage_runner(None)
    chain_obs_loader.set_obs_ls_runner(None)

    db.init_db()
    with db.get_connection() as conn:
        for uname, role in (("alice", "operator"), ("bob", "operator"), ("admin1", "admin")):
            conn.execute(
                "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
                (uname, security.get_password_hash("pass1234"), role),
            )
        conn.execute(
            "INSERT INTO task_queues (id, name, max_concurrent, created_by) VALUES ('q-fe', 'q-fe', 8, 'admin1')"
        )

    app = FastAPI()
    app.include_router(tpl_router.router)
    app.include_router(chains_router.router)
    client = TestClient(app)

    def auth(username: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {security.create_access_token({'sub': username})}"}

    yield {"client": client, "auth": auth}
    chain_obs_loader.set_obs_ls_runner(None)
    chain_scheduler.wait_for_all_drivers(timeout=5.0)
    chain_scheduler.set_stage_runner(None)


def test_optional_template_prefill_with_stage_overrides_and_pure_full_param_submit(team329_env):
    client = team329_env["client"]
    auth_alice = team329_env["auth"]("alice")
    auth_bob = team329_env["auth"]("bob")

    # Seed Alice's config template
    r_tpl = client.post(
        "/api/config-templates",
        json={
            "name": "前端预填模板",
            "harness_type": "dsh",
            "image_name": "multiharness:26.12.03-dsh-subagent-2522",
            "model_config": {
                "main": {"model_name": "deepseek-v4.1-flash-1214", "url": "http://m/v1", "invite_code": "self_host"}
            },
            "pipeline_config": {
                "enabled": True,
                "runner_mode": "local_sandbox",
                "specialty": "frontend",
                "nodes": [
                    {
                        "node_id": "stage-1",
                        "name": "原始阶段1",
                        "order": 0,
                        "execution_mode": "produce_and_verify",
                        "harness_type": "dsh",
                        "max_concurrency": 4,
                    }
                ],
            },
        },
        headers=auth_alice,
    )
    assert r_tpl.status_code == 200, r_tpl.text
    tid = r_tpl.json()["id"]

    # 1) Legacy TEAM-286 conflict guard remains enforced when allow_stage_overrides is False/omitted
    r_conflict = client.post(
        "/api/chains",
        json={
            "name": "legacy-conflict",
            "config_template_id": tid,
            "case_ids": ["c-1"],
            "stages": [{"node_id": "s1", "execution_mode": "produce_only"}],
        },
        headers=auth_alice,
    )
    assert r_conflict.status_code == 400

    # 2) Cross-owner override still blocked with 404
    r_cross = client.post(
        "/api/chains",
        json={
            "name": "cross-owner-override",
            "config_template_id": tid,
            "allow_stage_overrides": True,
            "case_ids": ["c-1"],
            "stages": [{"node_id": "s1", "execution_mode": "produce_only"}],
        },
        headers=auth_bob,
    )
    assert r_cross.status_code == 404

    # 3) Plaintext secret inside create_params is rejected fail-closed
    r_secret = client.post(
        "/api/chains",
        json={
            "name": "secret-leak",
            "case_ids": ["c-1"],
            "create_params": {"model_api_key": "sk-1234567890abcdef1234567890"},
            "stages": [{"node_id": "s1", "execution_mode": "produce_only"}],
        },
        headers=auth_alice,
    )
    assert r_secret.status_code == 400

    # 4) Template prefill + user-overridden multi-tab stages succeeds and freezes snapshot provenance
    r_ov = client.post(
        "/api/chains",
        json={
            "name": "模板预填+改参提交",
            "task_name": "alice2612231610",
            "config_template_id": tid,
            "allow_stage_overrides": True,
            "specialty": "frontend",
            "runner_mode": "local_sandbox",
            "default_skills": "find-skills,skill-scope",
            "case_ids": ["case-001", "case-002"],
            "create_params": {
                "task_name": "alice2612231610",
                "harness_type": "lego",
                "concurrent_num": 16,
                "max_ttl_second": 18000,
                "suffix_api_keys": False,
                "proxy_enable": True,
            },
            "stages": [
                {
                    "node_id": "stage-1-custom",
                    "name": "用户改参阶段1",
                    "execution_mode": "produce_and_verify",
                    "harness_type": "lego",
                    "image_name": "multiharness:26.12.03-dsh-subagent-2522",
                    "queue_id": "q-fe",
                    "max_concurrency": 16,
                    "model_slots": {
                        "main": {
                            "id": "claude-opus-4-7-thinking",
                            "base_url": "http://llm-proxy.example.internal:8084",
                            "invite_code": "pangu",
                            "api_type": "anthropic-messages",
                        }
                    },
                    "verifier_config": {"enabled": True, "enable_rules": True, "frontend": True},
                    "stage_params": {"timeout_seconds": 17400, "suffix_api_keys": False, "proxy_enable": True},
                }
            ],
        },
        headers=auth_alice,
    )
    assert r_ov.status_code == 200, r_ov.text
    ov = r_ov.json()
    assert ov["config_template_id"] == tid
    assert ov["config_template_name"] == "前端预填模板"
    assert ov["config_template_snapshot"]["name"] == "前端预填模板"
    assert ov["harness_type"] == "lego"
    assert ov["max_concurrency"] == 16
    assert ov["concurrent_num"] == 16
    assert ov["queue_id"] == "q-fe"
    assert ov["image_name"] == "multiharness:26.12.03-dsh-subagent-2522"
    assert ov["task_name"] == "alice2612231610"
    assert ov["stages"][0]["node_id"] == "stage-1-custom"
    assert ov["stages"][0]["model_slots"]["main"]["id"] == "claude-opus-4-7-thinking"
    assert ov["stages"][0]["stage_params"]["default_skills"] == "find-skills,skill-scope"
    assert ov["create_params"]["proxy_enable"] is True
    assert ov["create_params"]["max_ttl_second"] == 18000

    # 5) Pure full-parameter submission WITHOUT any config_template_id + start_index OBS slicing
    async def fake_ls(prefix: str, timeout: int):
        lines = ["Object list:"]
        for i in range(1, 6):
            lines.append(f"{prefix}task_{i:03d}.json  2026-12-23T00:00:00Z  1.0KB  standard")
        return 0, "\n".join(lines), ""

    chain_obs_loader.set_obs_ls_runner(fake_ls)
    r_full = client.post(
        "/api/chains",
        json={
            "name": "无模板纯全参数提交",
            "task_name": "alice2612231615",
            "task_configs_obs": "obs://test-chain-bucket/datasets/demo/task_configs",
            "start_index": 2,
            "sample_limit": 2,
            "runner_mode": "local_sandbox",
            "stages": [
                {
                    "node_id": "stage-1",
                    "name": "纯生产",
                    "execution_mode": "produce_only",
                    "harness_type": "claude-code",
                    "max_concurrency": 6,
                }
            ],
        },
        headers=auth_alice,
    )
    assert r_full.status_code == 200, r_full.text
    full = r_full.json()
    assert full["config_template_id"] is None
    assert full["total_cases"] == 2
    assert full["obs_inputs"]["start_index"] == 2
    assert full["obs_inputs"]["raw_scanned_cases"] == 5
    cases_res = client.get(f"/api/chains/{full['id']}/cases", headers=auth_alice).json()
    assert [c["case_id"] for c in cases_res["items"]] == ["task_003", "task_004"]

    # List endpoint exposes Dashboard-aligned summary columns
    list_res = client.get("/api/chains", headers=auth_alice).json()
    by_id = {item["id"]: item for item in list_res["items"]}
    assert by_id[ov["id"]]["harness_type"] == "lego"
    assert by_id[ov["id"]]["concurrent_num"] == 16
    assert by_id[ov["id"]]["queue_id"] == "q-fe"
    assert by_id[ov["id"]]["stages_brief"][0]["node_id"] == "stage-1-custom"
    assert by_id[full["id"]]["harness_type"] == "claude-code"
