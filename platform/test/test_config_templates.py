# -*- coding: utf-8 -*-
"""TEAM-277: HIVE config_templates 5-category extension & per-owner isolation tests.

Covers:
- Idempotent DB migration from legacy config_templates schema
- Full 5-category CRUD (pipeline_config ordered nodes + per-node qc_override,
  qc_config git+tag+optional entrypoint, tags, model_config main/evaluator/user,
  harness_config)
- JSON key alias "model_config" on both input and output (Pydantic v2 compatibility)
- Backward compatibility with legacy flat fields & legacy row hydration
- Fail-closed validation (plaintext secret block, non-linear topology, duplicate node_id,
  path traversal, incomplete qc_config git/tag)
- Strict per-owner isolation (no cross-user team-sharing leakage)
"""

from __future__ import annotations

import json
import sqlite3
import sys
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
from api.routers import config_templates as ct_router  # noqa: E402


@pytest.fixture()
def tpl_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "platform.db"
    monkeypatch.setattr(config_mod.settings, "DB_PATH", str(db_path))
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-277-ct-secret-key-0123456789")
    security.invalidate_user_cache()
    db.init_db()
    db.init_db()  # idempotent migration check

    with db.get_connection() as conn:
        for uname, role in (("admin", "admin"), ("alice", "operator"), ("bob", "operator")):
            conn.execute(
                "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
                (uname, security.get_password_hash("pass1234"), role),
            )

    app = FastAPI()
    app.include_router(ct_router.router)
    client = TestClient(app)

    tokens = {
        uname: security.create_access_token({"sub": uname})
        for uname in ("admin", "alice", "bob")
    }

    def auth(uname: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {tokens[uname]}"}

    return {"client": client, "auth": auth, "db_path": db_path}


def test_five_category_crud_and_legacy_sync(tpl_env):
    client = tpl_env["client"]
    auth_admin = tpl_env["auth"]("admin")

    payload = {
        "name": "前端双阶段流式模板",
        "description": "DSH 生产 + 前端渲染验证",
        "harness_type": "dsh",
        "image_name": "multiharness:default",
        "pipeline_config": {
            "enabled": True,
            "topology": "linear",
            "runner_mode": "auto",
            "specialty": "frontend",
            "nodes": [
                {
                    "node_id": "stage-1-rollout",
                    "name": "阶段1 生产",
                    "image": "multiharness:dsh-v1",
                    "code": {
                        "source_type": "git",
                        "repo_url": "https://git.example.com/team/general-agent.git",
                        "tag": "release-20261221",
                        "subdir": "modules/02-batch-run/openclaw-task",
                    },
                    "entrypoint": "python3 chain_stage_runner.py",
                    "queue_id": "q-fe",
                    "max_concurrency": 8,
                },
                {
                    "node_id": "stage-2-fe-build",
                    "name": "阶段2 前端二次构建",
                    "image": "frontend-builder:v2",
                    "code": {
                        "source_type": "git",
                        "repo_url": "https://git.example.com/team/general-agent.git",
                        "branch": "develop-1219",
                        "subdir": "modules/02-batch-run/openclaw-task",
                    },
                    "entrypoint": "bash run_fe.sh",
                    "max_concurrency": 4,
                    "qc_override": {
                        "enabled": True,
                        "repo_url": "https://git.example.com/team/fe-qc.git",
                        "tag": "release-fe-v2",
                        "entrypoint": "run_fe_qc.py",
                    },
                },
            ],
        },
        "qc_config": {
            "enabled": True,
            "repo_url": "https://git.example.com/team/general-agent.git",
            "tag": "release-20261221-qc",
            "subdir": "modules/03-trajectory-qa/qc_scripts",
            "entrypoint": "",
            "require_release_tag": True,
        },
        "tags": ["前端", "代码", "前端", " 自定义标签 "],
        "model_config": {
            "main": {
                "model_name": "GLM-53_agent_256K",
                "url": "http://llm-gateway.example.internal:8082/v1",
                "invite_code": "self_host",
            },
            "evaluator": {
                "model_name": "deepseek-v4.1-flash",
                "url": "http://llm-gateway.example.internal:8082/",
                "invite_code": "eval_pool",
            },
            "user": {
                "model_name": "gemini-3.5-flash",
                "url": "http://llm-gateway.example.internal:8082/v1",
                "invite_code": "user_pool",
            },
        },
        "harness_config": {
            "harness_type": "dsh",
            "harness_config_id": 27,
            "model_api_type": "openai-completions",
            "queue_id": "q-fe",
            "concurrent_num": 16,
            "extra_params": {"max_turns": 40},
        },
    }

    r_create = client.post("/api/config-templates", json=payload, headers=auth_admin)
    assert r_create.status_code == 200, r_create.text
    created = r_create.json()
    tid = created["id"]

    assert created["name"] == "前端双阶段流式模板"
    assert created["harness_type"] == "dsh"
    assert created["is_default"] == 1
    # Legacy flat columns synced from model_config.main & harness_config
    assert created["model_id"] == "GLM-53_agent_256K"
    assert created["model_base_url"] == "http://llm-gateway.example.internal:8082/v1"
    assert created["invite_code"] == "self_host"
    assert created["model_api_type"] == "openai-completions"

    # 5 structured categories persisted and returned under exact JSON keys
    assert len(created["pipeline_config"]["nodes"]) == 2
    assert created["pipeline_config"]["nodes"][0]["order"] == 0
    assert created["pipeline_config"]["nodes"][1]["order"] == 1
    assert created["pipeline_config"]["nodes"][1]["qc_override"]["tag"] == "release-fe-v2"
    assert created["qc_config"]["tag"] == "release-20261221-qc"
    assert created["qc_config"]["entrypoint"] == ""
    assert created["tags"] == ["前端", "代码", "自定义标签"]
    assert created["model_config"]["main"]["invite_code"] == "self_host"
    assert created["model_config"]["evaluator"]["invite_code"] == "eval_pool"
    assert created["model_config"]["user"]["model_name"] == "gemini-3.5-flash"
    assert created["harness_config"]["harness_config_id"] == 27
    assert created["harness_config"]["extra_params"] == {"max_turns": 40}

    # Update: reorder pipeline nodes and modify tags + evaluator model
    reordered_nodes = list(reversed(created["pipeline_config"]["nodes"]))
    r_upd = client.put(
        f"/api/config-templates/{tid}",
        json={
            "pipeline_config": {**created["pipeline_config"], "nodes": reordered_nodes},
            "tags": ["搜索", "金融"],
            "model_config": {
                **created["model_config"],
                "evaluator": {
                    "model_name": "deepseek-v4.1-flash-1017",
                    "url": "http://llm-gateway.example.internal:8082/",
                    "invite_code": "eval_v2",
                },
            },
        },
        headers=auth_admin,
    )
    assert r_upd.status_code == 200, r_upd.text
    updated = r_upd.json()
    assert [n["node_id"] for n in updated["pipeline_config"]["nodes"]] == [
        "stage-2-fe-build",
        "stage-1-rollout",
    ]
    assert [n["order"] for n in updated["pipeline_config"]["nodes"]] == [0, 1]
    assert updated["tags"] == ["搜索", "金融"]
    assert updated["model_config"]["evaluator"]["invite_code"] == "eval_v2"

    # Search by tag & harness_type filter
    r_list = client.get("/api/config-templates?harness_type=dsh&q=金融", headers=auth_admin)
    assert r_list.status_code == 200
    assert len(r_list.json()) == 1
    assert r_list.json()[0]["id"] == tid

    # Delete
    r_del = client.delete(f"/api/config-templates/{tid}", headers=auth_admin)
    assert r_del.status_code == 200
    assert client.get(f"/api/config-templates/{tid}", headers=auth_admin).status_code == 404


def test_per_owner_isolation_strictly_preserved(tpl_env):
    client = tpl_env["client"]
    auth_alice = tpl_env["auth"]("alice")
    auth_bob = tpl_env["auth"]("bob")

    r = client.post(
        "/api/config-templates",
        json={"name": "Alice 私有模板", "harness_type": "openclaw", "tags": ["搜索"]},
        headers=auth_alice,
    )
    assert r.status_code == 200
    tid = r.json()["id"]

    # Bob cannot list, read, update, or delete Alice's template (no team-sharing toggle)
    assert client.get("/api/config-templates", headers=auth_bob).json() == []
    assert client.get(f"/api/config-templates/{tid}", headers=auth_bob).status_code == 404
    assert client.put(f"/api/config-templates/{tid}", json={"name": "hijack"}, headers=auth_bob).status_code == 404
    assert client.delete(f"/api/config-templates/{tid}", headers=auth_bob).status_code == 404


def test_legacy_row_migration_and_hydration(tpl_env):
    db_path = tpl_env["db_path"]
    client = tpl_env["client"]
    auth_alice = tpl_env["auth"]("alice")

    # Insert a legacy row with empty new JSON columns
    legacy_agents = json.dumps([
        {"name": "user_simulator", "model": "gemini-old", "base_url": "http://u.local/v1", "invite_code": "u_code"},
        {"name": "evaluator", "model": "eval-old", "base_url": "http://e.local/", "invite_code": "e_code"},
    ])
    with sqlite3.connect(db_path) as conn:
        cur = conn.execute(
            """INSERT INTO config_templates
               (name, owner, is_default, harness_type, model_base_url, invite_code,
                model_api_type, model_id, agents_json, image_name)
               VALUES ('老模板', 'alice', 1, 'openclaw', 'http://m.local/v1', 'legacy_inv',
                       'openai-completions', 'glm-legacy', ?, 'img:old')""",
            (legacy_agents,),
        )
        tid = int(cur.lastrowid)

    r = client.get(f"/api/config-templates/{tid}", headers=auth_alice)
    assert r.status_code == 200
    data = r.json()
    assert data["model_config"]["main"] == {
        "model_name": "glm-legacy",
        "url": "http://m.local/v1",
        "invite_code": "legacy_inv",
    }
    assert data["model_config"]["evaluator"]["model_name"] == "eval-old"
    assert data["model_config"]["user"]["model_name"] == "gemini-old"
    assert data["harness_config"]["harness_type"] == "openclaw"
    assert data["harness_config"]["model_api_type"] == "openai-completions"
    assert data["pipeline_config"]["nodes"] == []
    assert data["qc_config"] == {}
    assert data["tags"] == []


def test_fail_closed_validation_errors(tpl_env):
    client = tpl_env["client"]
    auth_admin = tpl_env["auth"]("admin")

    # 1. Plaintext secret rejected
    r_sec = client.post(
        "/api/config-templates",
        json={
            "name": "bad-secret",
            "model_config": {"main": {"model_name": "m", "url": "http://x/v1", "api_key": "sk-testsecret1234567890"}},
        },
        headers=auth_admin,
    )
    assert r_sec.status_code == 400

    # 2. Duplicate node_id rejected
    r_dup = client.post(
        "/api/config-templates",
        json={
            "name": "bad-dup",
            "pipeline_config": {"nodes": [{"node_id": "s1"}, {"node_id": "s1"}]},
        },
        headers=auth_admin,
    )
    assert r_dup.status_code == 400

    # 3. QC repo without tag rejected
    r_qc = client.post(
        "/api/config-templates",
        json={
            "name": "bad-qc",
            "qc_config": {"enabled": True, "repo_url": "https://git.example/qc.git", "tag": ""},
        },
        headers=auth_admin,
    )
    assert r_qc.status_code == 400

    # 4. Path traversal in entrypoint rejected
    r_trav = client.post(
        "/api/config-templates",
        json={
            "name": "bad-path",
            "qc_config": {
                "enabled": True,
                "repo_url": "https://git.example/qc.git",
                "tag": "release-1",
                "entrypoint": "../../etc/passwd",
            },
        },
        headers=auth_admin,
    )
    assert r_trav.status_code == 400


def test_default_general_agent_template_builder_and_release_tag_compliance(tpl_env):
    from api.models.config_template import (
        DEFAULT_GENERAL_AGENT_BATCH_ENTRYPOINT,
        DEFAULT_GENERAL_AGENT_BATCH_SUBDIR,
        DEFAULT_GENERAL_AGENT_QC_SUBDIR,
        DEFAULT_GENERAL_AGENT_RELEASE_TAG,
        DEFAULT_GENERAL_AGENT_REPO_URL,
        DEFAULT_GENERAL_AGENT_TEMPLATE_NAME,
        ConfigTemplateCreate,
        build_default_general_agent_template,
    )
    from api.services.chain_contracts import assert_no_plaintext_secrets
    from api.services.code_repo_sync import validate_release_tag_format

    built = build_default_general_agent_template()
    assert built["name"] == DEFAULT_GENERAL_AGENT_TEMPLATE_NAME
    assert built["harness_type"] == "dsh"
    assert built["tags"] == ["通用"]
    assert_no_plaintext_secrets(built, "default_general_agent_template")

    # Release tag complies with SIT release-tag admission naming rules even if strict mode is enabled
    node0 = built["pipeline_config"]["nodes"][0]
    assert node0["code"]["repo_url"] == DEFAULT_GENERAL_AGENT_REPO_URL
    assert node0["code"]["tag"] == DEFAULT_GENERAL_AGENT_RELEASE_TAG
    assert node0["code"]["subdir"] == DEFAULT_GENERAL_AGENT_BATCH_SUBDIR
    assert node0["entrypoint"] == DEFAULT_GENERAL_AGENT_BATCH_ENTRYPOINT
    assert ".." not in node0["code"]["subdir"]
    assert ".." not in node0["entrypoint"]
    tag_ok, _pat = validate_release_tag_format(
        {"repo_url": node0["code"]["repo_url"], "release_tag": node0["code"]["tag"], "require_release_tag": True}
    )
    assert tag_ok == DEFAULT_GENERAL_AGENT_RELEASE_TAG

    qc = built["qc_config"]
    assert qc["enabled"] is True
    assert qc["repo_url"] == DEFAULT_GENERAL_AGENT_REPO_URL
    assert qc["tag"] == DEFAULT_GENERAL_AGENT_RELEASE_TAG
    assert qc["subdir"] == DEFAULT_GENERAL_AGENT_QC_SUBDIR
    assert qc["entrypoint"] == ""
    qc_tag_ok, _ = validate_release_tag_format(
        {"repo_url": qc["repo_url"], "release_tag": qc["tag"], "require_release_tag": True}
    )
    assert qc_tag_ok == DEFAULT_GENERAL_AGENT_RELEASE_TAG

    # Strict mode build also passes all validators
    built_strict = build_default_general_agent_template(require_release_tag=True)
    assert built_strict["qc_config"]["require_release_tag"] is True
    assert built_strict["pipeline_config"]["nodes"][0]["code"]["require_release_tag"] is True

    # Directly accepted by ConfigTemplateCreate and POST /api/config-templates
    parsed = ConfigTemplateCreate(**built)
    assert parsed.models_config is not None
    assert parsed.models_config["main"]["model_name"] == built["model_config"]["main"]["model_name"]
    assert parsed.models_config["evaluator"]["model_name"] == built["model_config"]["evaluator"]["model_name"]
    assert parsed.models_config["user"]["model_name"] == built["model_config"]["user"]["model_name"]

    r_create = tpl_env["client"].post("/api/config-templates", json=built, headers=tpl_env["auth"]("alice"))
    assert r_create.status_code == 200, r_create.text
    created = r_create.json()
    assert created["name"] == DEFAULT_GENERAL_AGENT_TEMPLATE_NAME
    assert created["qc_config"]["tag"] == DEFAULT_GENERAL_AGENT_RELEASE_TAG
    assert created["model_config"]["main"]["invite_code"] == "self_host"


def test_ensure_default_template_env_detection_idempotent_and_no_overwrite(tpl_env):
    client = tpl_env["client"]
    auth_admin = tpl_env["auth"]("admin")
    auth_bob = tpl_env["auth"]("bob")

    # Seed realistic environment assets matching hive-unified-1219
    with db.get_connection() as conn:
        conn.execute(
            """INSERT INTO images (id, name, address, harness_type, os, enabled, created_by)
               VALUES (1, '26.11.19-pi-vendor',
                       'swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.19-pi-vendor',
                       'dsh', 'linux', 1, 'admin')"""
        )
        conn.execute(
            "INSERT INTO image_harness_map (image_id, harness_type, is_default) VALUES (1, 'dsh', 1)"
        )
        conn.execute(
            """INSERT INTO harness_configs (id, name, harness_type, slug, harness_dir, is_default, created_by)
               VALUES (12, 'dsh_默认', 'dsh', '默认', 'harness/dsh/harness-12', 1, 'system')"""
        )
        conn.execute(
            """INSERT INTO harness_config_versions (id, config_id, version, status, created_by)
               VALUES (12, 12, '默认', 'published', 'system')"""
        )
        conn.execute(
            """INSERT INTO task_queues (id, name, max_concurrent, enabled, paused, created_by)
               VALUES ('hive1219-isolated-queue', 'HIVE-1219 隔离测试队列', 10, 1, 0, 'admin')"""
        )

    # 1. Read-only preset endpoint adapts to DB assets without mutating DB
    r_preset = client.get("/api/config-templates/default-preset/general-agent", headers=auth_admin)
    assert r_preset.status_code == 200, r_preset.text
    preset = r_preset.json()
    assert preset["harness_type"] == "dsh"
    assert preset["image_name"] == "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.19-pi-vendor"
    assert preset["harness_config"]["harness_config_id"] == 12
    assert preset["harness_config"]["harness_config_version_id"] == 12
    assert preset["harness_config"]["queue_id"] == "hive1219-isolated-queue"
    assert preset["pipeline_config"]["nodes"][0]["queue_id"] == "hive1219-isolated-queue"
    assert client.get("/api/config-templates", headers=auth_admin).json() == []

    # 2. First ensure-default creates the template and marks it default
    r_seed1 = client.post("/api/config-templates/ensure-default", json={}, headers=auth_admin)
    assert r_seed1.status_code == 200, r_seed1.text
    body1 = r_seed1.json()
    assert body1["created"] is True
    tpl1 = body1["template"]
    tid = tpl1["id"]
    assert tpl1["owner"] == "admin"
    assert tpl1["is_default"] == 1
    assert tpl1["harness_config"]["harness_config_id"] == 12
    assert tpl1["harness_config"]["queue_id"] == "hive1219-isolated-queue"
    assert tpl1["model_config"]["main"]["model_name"] == "deepseek-v4.1-flash-1017"

    # 3. User edits the seeded template; subsequent ensure-default & ensure_defaults MUST NOT overwrite it
    r_upd = client.put(
        f"/api/config-templates/{tid}",
        json={
            "description": "用户手工修改后的说明",
            "tags": ["代码", "自定义"],
            "model_config": {
                **tpl1["model_config"],
                "main": {
                    "model_name": "user-custom-main-v2",
                    "url": "http://llm-gateway.example.internal:8082/v1",
                    "invite_code": "pangu",
                },
            },
        },
        headers=auth_admin,
    )
    assert r_upd.status_code == 200, r_upd.text

    r_seed2 = client.post("/api/config-templates/ensure-default", json={}, headers=auth_admin)
    assert r_seed2.status_code == 200, r_seed2.text
    body2 = r_seed2.json()
    assert body2["created"] is False
    assert body2["template"]["id"] == tid
    assert body2["template"]["description"] == "用户手工修改后的说明"
    assert body2["template"]["tags"] == ["代码", "自定义"]
    assert body2["template"]["model_config"]["main"]["model_name"] == "user-custom-main-v2"

    # Startup ensure_defaults is also idempotent and preserves user modifications
    seeded_summary = ct_router.ensure_defaults()
    assert any(item["owner"] == "admin" and item["created"] is False and item["id"] == tid for item in seeded_summary)

    # 4. only_if_empty=True respects user's existing differently-named template without duplicating
    r_bob_custom = client.post(
        "/api/config-templates",
        json={"name": "Bob 自建模板", "harness_type": "openclaw", "tags": ["搜索"]},
        headers=auth_bob,
    )
    assert r_bob_custom.status_code == 200
    bob_custom_id = r_bob_custom.json()["id"]

    r_bob_empty = client.post(
        "/api/config-templates/ensure-default",
        json={"only_if_empty": True},
        headers=auth_bob,
    )
    assert r_bob_empty.status_code == 200
    assert r_bob_empty.json()["created"] is False
    assert r_bob_empty.json()["template"]["id"] == bob_custom_id
    assert len(client.get("/api/config-templates", headers=auth_bob).json()) == 1

    # Explicit ensure-default (only_if_empty=False) adds the general-agent template without stealing is_default
    r_bob_explicit = client.post(
        "/api/config-templates/ensure-default",
        json={"only_if_empty": False},
        headers=auth_bob,
    )
    assert r_bob_explicit.status_code == 200
    assert r_bob_explicit.json()["created"] is True
    assert r_bob_explicit.json()["template"]["is_default"] == 0
    assert len(client.get("/api/config-templates", headers=auth_bob).json()) == 2


def test_team338_plan_b_mutually_exclusive_payloads_save_and_compile(tpl_env):
    """TEAM-338 (Plan B): verify frontend mutually exclusive payloads (Mode A image_entrypoint
    vs Mode B registered code_repo) round-trip cleanly through API CRUD and native chain compilation.
    """
    from api.services.chain_template_compiler import compile_config_template_for_native_chain

    client = tpl_env["client"]
    auth_admin = tpl_env["auth"]("admin")

    payload = {
        "name": "TEAM-338 双模式互斥模板",
        "description": "节点1=镜像内置入口，节点2=挂载已登记Git仓，节点3=挂载已登记OBS仓",
        "harness_type": "dsh",
        "image_name": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03",
        "code_repo_id": None,
        "pipeline_config": {
            "enabled": True,
            "topology": "linear",
            "runner_mode": "hive_sandbox",
            "specialty": "general",
            "nodes": [
                {
                    "node_id": "stage-1-img-entry",
                    "name": "模式A-镜像内置入口",
                    "order": 0,
                    "execution_mode": "produce_only",
                    "harness_type": "dsh",
                    "image": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03",
                    "code": {},
                    "entrypoint": "harness_automation.py",
                    "queue_id": "",
                    "max_concurrency": 4,
                    "sandbox_config_id": None,
                    "qc_override": None,
                },
                {
                    "node_id": "stage-2-git-repo",
                    "name": "模式B-已登记Git仓",
                    "order": 1,
                    "execution_mode": "produce_only",
                    "harness_type": "dsh",
                    "image": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03",
                    "code": {
                        "source_type": "git",
                        "code_repo_id": 10,
                        "tag": "release-20261223",
                        "release_tag": "release-20261223",
                        "require_release_tag": True,
                    },
                    "entrypoint": "",
                    "queue_id": "",
                    "max_concurrency": 8,
                    "sandbox_config_id": None,
                    "qc_override": None,
                },
                {
                    "node_id": "stage-3-obs-repo",
                    "name": "模式B-已登记OBS仓",
                    "order": 2,
                    "execution_mode": "produce_only",
                    "harness_type": "openclaw",
                    "image": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03",
                    "code": {
                        "source_type": "obs",
                        "code_repo_id": 12,
                        "require_release_tag": False,
                    },
                    "entrypoint": "",
                    "queue_id": "",
                    "max_concurrency": 4,
                    "sandbox_config_id": None,
                    "qc_override": None,
                },
            ],
        },
        "qc_config": {},
        "tags": ["通用"],
        "model_config": {
            "main": {"model_name": "deepseek-v4.1-flash", "url": "http://m/v1", "invite_code": "self_host"},
            "evaluator": {"model_name": "", "url": "", "invite_code": ""},
            "user": {"model_name": "", "url": "", "invite_code": ""},
        },
        "harness_config": {"harness_type": "dsh"},
    }

    r_create = client.post("/api/config-templates", json=payload, headers=auth_admin)
    assert r_create.status_code == 200, r_create.text
    saved = r_create.json()
    nodes = saved["pipeline_config"]["nodes"]
    assert len(nodes) == 3

    # Mode A: code strictly empty, entrypoint preserved
    assert nodes[0]["code"] == {}
    assert nodes[0]["entrypoint"] == "harness_automation.py"

    # Mode B (Git + release_tag): entrypoint strictly empty, code_repo_id preserved
    assert nodes[1]["entrypoint"] == ""
    assert nodes[1]["code"]["code_repo_id"] == 10
    assert nodes[1]["code"]["require_release_tag"] is True
    assert "repo_url" not in nodes[1]["code"]

    # Mode B (OBS): entrypoint strictly empty, source_type=obs + code_repo_id preserved
    assert nodes[2]["entrypoint"] == ""
    assert nodes[2]["code"] == {"source_type": "obs", "code_repo_id": 12, "require_release_tag": False}

    # Native chain compiler compiles all 3 modes cleanly without error
    compiled = compile_config_template_for_native_chain(saved)
    stages = compiled["stages"]
    assert len(stages) == 3
    assert stages[0]["code_repo_id"] is None
    assert stages[0]["batch_code_source"] == {}
    assert stages[0]["stage_params"]["entrypoint"] == "harness_automation.py"

    assert stages[1]["code_repo_id"] == 10
    assert stages[1]["batch_code_source"]["code_repo_id"] == 10
    assert stages[1]["batch_code_source"]["require_release_tag"] is True
    assert "entrypoint" not in stages[1]["stage_params"]

    assert stages[2]["code_repo_id"] == 12
    assert stages[2]["batch_code_source"] == {}
    assert "entrypoint" not in stages[2]["stage_params"]

