# -*- coding: utf-8 -*-
"""TEAM-312 regression tests:
1. Startup orphan recovery + automatic scheduler resumption for running chain batches
2. Cross-harness harness_config_id isolation in template compiler & sandbox bundle loader
3. O(max_concurrency) stage claiming, SQL-aggregated funnel, and lightweight archive summary
"""

from __future__ import annotations

import asyncio
import json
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
from api.services import (  # noqa: E402
    chain_archive,
    chain_executor,
    chain_hive_sandbox,
    chain_scheduler,
)
from api.services.chain_template_compiler import (  # noqa: E402
    compile_config_template_for_native_chain,
)


@pytest.fixture()
def t312_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "platform.db"
    inst_dir = tmp_path / "instances"
    harness_dir = tmp_path / "harness_root"
    archive_dir = tmp_path / "archive_mirror"
    monkeypatch.setattr(config_mod.settings, "DB_PATH", str(db_path))
    monkeypatch.setattr(config_mod.settings, "INSTANCE_DIR", str(inst_dir))
    monkeypatch.setattr(config_mod.settings, "HARNESS_DIR", str(harness_dir))
    monkeypatch.setattr(config_mod.settings, "SETTINGS_DIR", str(tmp_path / "flat_settings"))
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-312-test-secret-0123456789")
    monkeypatch.setattr(config_mod.settings, "OBS_BUCKET", "obs://test-chain-bucket")
    monkeypatch.setenv("HIVE_CHAIN_ARCHIVE_LOCAL_ROOT", str(archive_dir))
    monkeypatch.setenv("HIVE_CHAIN_ARCHIVE_OBS_DISABLE", "1")

    security.invalidate_user_cache()
    db.init_db()

    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
            ("admin", security.get_password_hash("pass1234"), "admin"),
        )
        conn.execute(
            """INSERT INTO task_queues (id, name, max_concurrent, specialty, max_concurrency, enabled, paused, created_by)
               VALUES ('q-iso', '隔离队列', 64, 'general', 64, 1, 0, 'admin')"""
        )

    app = FastAPI()
    app.include_router(chains_router.router)
    client = TestClient(app)
    token = security.create_access_token({"sub": "admin"})
    headers = {"Authorization": f"Bearer {token}"}

    chain_scheduler.set_stage_runner(None)
    chain_archive.set_obs_uploader(None)
    yield {
        "client": client,
        "headers": headers,
        "db_path": db_path,
        "harness_dir": harness_dir,
    }
    chain_scheduler.wait_for_all_drivers(timeout=5.0)
    chain_scheduler.set_stage_runner(None)
    chain_archive.set_obs_uploader(None)


def test_recover_orphan_running_and_resume_running_batches(t312_env):
    """Startup recovery resets interrupted running runs AND restarts drivers ONLY for running batches."""
    client = t312_env["client"]
    headers = t312_env["headers"]

    executed_cases: list[str] = []

    async def fake_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        executed_cases.append(f"{ctx.batch_id}:{ctx.case_id}")
        await asyncio.sleep(0.01)
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}",
            sandbox_released=True,
            status="pass",
            verdict="pass",
            obs_uri=ctx.stage_obs_uri,
            traj_uuid=ctx.traj_uuid,
            receipt={"status": "ok", "decision": "pass"},
            logs_text="ok",
        )

    chain_scheduler.set_stage_runner(fake_runner)

    def _create_batch(name: str, case_ids: list[str]) -> str:
        r = client.post(
            "/api/chains",
            json={
                "name": name,
                "obs_root": f"obs://test-chain-bucket/runs/{name}",
                "stages": [{"node_id": "s1", "execution_mode": "produce_only", "queue_id": "q-iso", "max_concurrency": 2}],
                "case_ids": case_ids,
                "auto_start": False,
            },
            headers=headers,
        )
        assert r.status_code == 200, r.text
        return r.json()["id"]

    bid_running = _create_batch("restart-running", ["c-interrupted", "c-queued"])
    bid_paused = _create_batch("restart-paused", ["c-paused"])
    bid_cancelled = _create_batch("restart-cancelled", ["c-cancelled"])

    with db.get_connection() as conn:
        # Simulate abrupt restart mid-flight: 1 running + 1 queued on running batch
        conn.execute("UPDATE chain_batches SET status='running' WHERE id=?", (bid_running,))
        conn.execute("UPDATE chain_cases SET status='running' WHERE batch_id=?", (bid_running,))
        conn.execute(
            """INSERT INTO chain_case_stage_runs
               (batch_id, case_id, stage_index, node_id, attempt, execution_mode, status, queue_id, obs_uri, traj_uuid)
               VALUES (?, 'c-interrupted', 0, 's1', 1, 'produce_only', 'running', 'q-iso', 'obs://test-chain-bucket/r/1', 'u-1'),
                      (?, 'c-queued', 0, 's1', 1, 'produce_only', 'queued', 'q-iso', 'obs://test-chain-bucket/r/2', 'u-2')""",
            (bid_running, bid_running),
        )
        conn.execute("UPDATE chain_batches SET status='paused' WHERE id=?", (bid_paused,))
        conn.execute("UPDATE chain_batches SET status='cancelled' WHERE id=?", (bid_cancelled,))

    recovered = chain_scheduler.recover_orphan_running()
    assert recovered == 1

    resumed = chain_scheduler.resume_running_batches()
    assert resumed == 1

    # Wait for resumed running batch to complete automatically
    deadline = time.monotonic() + 10.0
    final_status = ""
    while time.monotonic() < deadline:
        det = client.get(f"/api/chains/{bid_running}", headers=headers).json()
        final_status = det["status"]
        if final_status == "completed":
            break
        time.sleep(0.05)

    assert final_status == "completed"
    assert set(executed_cases) == {f"{bid_running}:c-interrupted", f"{bid_running}:c-queued"}
    # Paused & cancelled batches were NOT touched
    assert client.get(f"/api/chains/{bid_paused}", headers=headers).json()["status"] == "paused"
    assert client.get(f"/api/chains/{bid_cancelled}", headers=headers).json()["status"] == "cancelled"


def test_cross_harness_template_does_not_leak_dsh_harness_config_id_to_cc_node():
    """Template with top-level dsh harness_config_id=12 must NOT leak id=12 onto a claude-code node."""
    tpl = {
        "id": 8,
        "name": "前端-CC-任务模板",
        "owner": "admin",
        "harness_type": "dsh",
        "image_name": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03-dsh-subagent-2522",
        "pipeline_config": {
            "enabled": True,
            "topology": "linear",
            "runner_mode": "auto",
            "specialty": "general",
            "nodes": [
                {
                    "node_id": "stage-1-cc",
                    "name": "阶段 1：CC",
                    "order": 0,
                    "execution_mode": "produce_and_verify",
                    "harness_type": "claude-code",
                    "image": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
                    "queue_id": "q-iso",
                    "max_concurrency": 4,
                    "produce_driver": "claude-code",
                },
                {
                    "node_id": "stage-2-dsh",
                    "name": "阶段 2：DSH",
                    "order": 1,
                    "execution_mode": "produce_only",
                    "harness_type": "dsh",
                    "queue_id": "q-iso",
                    "max_concurrency": 4,
                },
                {
                    "node_id": "stage-3-cc-explicit",
                    "name": "阶段 3：CC 显式方案",
                    "order": 2,
                    "execution_mode": "produce_only",
                    "harness_type": "claude-code",
                    "harness_config_id": 4,
                    "queue_id": "q-iso",
                    "max_concurrency": 4,
                },
            ],
        },
        "harness_config": {
            "harness_type": "dsh",
            "harness_config_id": 12,
            "harness_config_version_id": 12,
            "model_api_type": "openai-completions",
            "queue_id": "q-iso",
            "concurrent_num": 4,
        },
    }

    compiled = compile_config_template_for_native_chain(tpl)
    s0, s1, s2 = compiled["stages"]
    # Cross-harness CC node does NOT inherit DSH harness_config_id=12
    assert "harness_config_id" not in s0["stage_params"]
    assert "harness_config_version_id" not in s0["stage_params"]
    # Same-harness DSH node DOES inherit template default harness_config_id=12 & version 12
    assert s1["stage_params"]["harness_config_id"] == 12
    assert s1["stage_params"]["harness_config_version_id"] == 12
    # Explicit node harness_config_id=4 is preserved without leaking DSH version_id=12
    assert s2["stage_params"]["harness_config_id"] == 4
    assert "harness_config_version_id" not in s2["stage_params"]


def test_load_db_harness_files_rejects_cross_harness_id_and_falls_back_to_cc_default(t312_env):
    """Runtime loader ignores mismatched dsh harness_config_id=12 on a claude-code stage."""
    hroot: Path = t312_env["harness_dir"]
    dsh_dir = hroot / "harness" / "dsh" / "harness-12" / "默认"
    cc_dir = hroot / "harness" / "claude-code" / "harness-4" / "默认"
    dsh_dir.mkdir(parents=True, exist_ok=True)
    cc_dir.mkdir(parents=True, exist_ok=True)

    (dsh_dir / "dsh_settings.yaml").write_text("agent-default-model:\n  model: dsh-only-model\n", encoding="utf-8")
    (cc_dir / "cc_settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_MODEL": "cc-default-marker"}}),
        encoding="utf-8",
    )

    with db.get_connection() as conn:
        conn.execute(
            """INSERT INTO harness_configs (id, name, harness_type, slug, harness_dir, is_default)
               VALUES (12, 'dsh_默认', 'dsh', '默认', 'harness/dsh/harness-12', 1),
                      (4, 'claude-code_默认', 'claude-code', '默认', 'harness/claude-code/harness-4', 1)"""
        )
        conn.execute(
            """INSERT INTO harness_config_versions (id, config_id, version, status)
               VALUES (12, 12, '默认', 'published'),
                      (4, 4, '默认', 'published')"""
        )

    # With fallback_to_default=True, mismatched DSH id=12 resolves CC default id=4 cleanly
    loaded = chain_hive_sandbox._load_db_harness_files(
        "claude-code",
        harness_config_id=12,
        harness_config_version_id=12,
        fallback_to_default=True,
    )
    assert loaded.get("cc_settings", {}).get("env", {}).get("ANTHROPIC_MODEL") == "cc-default-marker"
    assert "dsh_settings" not in loaded
    assert loaded["_meta"]["harness_config_id"] == 4
    assert loaded["_meta"]["source"] == "db_default"

    # With fallback_to_default=False, mismatched DSH id=12 returns empty instead of leaking DSH settings
    loaded_no_fb = chain_hive_sandbox._load_db_harness_files(
        "claude-code",
        harness_config_id=12,
        harness_config_version_id=12,
        fallback_to_default=False,
    )
    assert loaded_no_fb == {}


def test_large_batch_claim_funnel_and_archive_summary_accuracy(t312_env):
    """Verify O(max_concurrency) claiming, SQL funnel aggregation, and lightweight archive summary."""
    client = t312_env["client"]
    headers = t312_env["headers"]

    n_cases = 200
    case_ids = [f"case_{i:04d}" for i in range(n_cases)]
    r = client.post(
        "/api/chains",
        json={
            "name": "large-batch-perf-check",
            "obs_root": "obs://test-chain-bucket/runs/large-perf",
            "stages": [
                {"node_id": "s0", "execution_mode": "produce_and_verify", "queue_id": "q-iso", "max_concurrency": 3},
                {"node_id": "s1", "execution_mode": "verify_only", "queue_id": "q-iso", "max_concurrency": 2},
            ],
            "case_ids": case_ids,
            "auto_start": False,
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    bid = r.json()["id"]

    with db.get_connection() as conn:
        conn.execute("UPDATE chain_batches SET status='running' WHERE id=?", (bid,))
        # Seed mixed states:
        # - 0..4 (5 cases): s0 failed attempt 1, then passed attempt 2; s1 passed attempt 1 -> fully passed
        # - 5..7 (3 cases): s0 running (fills s0 max_concurrency=3!)
        # - 8..9 (2 cases): s0 passed, s1 queued (2 open slots on s1!)
        # - 10..19 (10 cases): s0 error with bulky logs, s1 skipped
        # - 20..189 (170 cases): s0 queued
        # - 190..199 (10 cases): pending (no stage run rows yet)
        bulky_log = "X" * 16000
        for i in range(5):
            cid = case_ids[i]
            conn.execute(
                "UPDATE chain_cases SET status='completed', final_verdict='pass', current_stage_index=1 WHERE batch_id=? AND case_id=?",
                (bid, cid),
            )
            conn.execute(
                """INSERT INTO chain_case_stage_runs
                   (batch_id, case_id, stage_index, node_id, attempt, execution_mode, status, verdict, queue_id, obs_uri, traj_uuid, logs_text)
                   VALUES (?, ?, 0, 's0', 1, 'produce_and_verify', 'error', 'error', 'q-iso', 'obs://b/a1', ?, ?),
                          (?, ?, 0, 's0', 2, 'produce_and_verify', 'pass', 'pass', 'q-iso', 'obs://b/a2', ?, 'ok'),
                          (?, ?, 1, 's1', 1, 'verify_only', 'pass', 'pass', 'q-iso', 'obs://b/s1', ?, 'ok')""",
                (bid, cid, f"u-0a1-{i}", bulky_log, bid, cid, f"u-0a2-{i}", bid, cid, f"u-1a1-{i}"),
            )
        for i in range(5, 8):
            cid = case_ids[i]
            conn.execute("UPDATE chain_cases SET status='running' WHERE batch_id=? AND case_id=?", (bid, cid))
            conn.execute(
                """INSERT INTO chain_case_stage_runs
                   (batch_id, case_id, stage_index, node_id, attempt, execution_mode, status, queue_id, obs_uri, traj_uuid)
                   VALUES (?, ?, 0, 's0', 1, 'produce_and_verify', 'running', 'q-iso', 'obs://b/run', ?)""",
                (bid, cid, f"u-run-{i}"),
            )
        for i in range(8, 10):
            cid = case_ids[i]
            conn.execute("UPDATE chain_cases SET status='running', current_stage_index=1 WHERE batch_id=? AND case_id=?", (bid, cid))
            conn.execute(
                """INSERT INTO chain_case_stage_runs
                   (batch_id, case_id, stage_index, node_id, attempt, execution_mode, status, verdict, queue_id, obs_uri, traj_uuid)
                   VALUES (?, ?, 0, 's0', 1, 'produce_and_verify', 'pass', 'pass', 'q-iso', 'obs://b/p0', ?),
                          (?, ?, 1, 's1', 1, 'verify_only', 'queued', '', 'q-iso', 'obs://b/q1', ?)""",
                (bid, cid, f"u-p0-{i}", bid, cid, f"u-q1-{i}"),
            )
        for i in range(10, 20):
            cid = case_ids[i]
            conn.execute("UPDATE chain_cases SET status='failed', final_verdict='error' WHERE batch_id=? AND case_id=?", (bid, cid))
            conn.execute(
                """INSERT INTO chain_case_stage_runs
                   (batch_id, case_id, stage_index, node_id, attempt, execution_mode, status, verdict, queue_id, obs_uri, traj_uuid, logs_text)
                   VALUES (?, ?, 0, 's0', 1, 'produce_and_verify', 'error', 'error', 'q-iso', 'obs://b/e0', ?, ?),
                          (?, ?, 1, 's1', 1, 'verify_only', 'skipped', '', 'q-iso', 'obs://b/sk1', ?, '')""",
                (bid, cid, f"u-e0-{i}", bulky_log, bid, cid, f"u-sk1-{i}"),
            )
        for i in range(20, 190):
            cid = case_ids[i]
            conn.execute("UPDATE chain_cases SET status='running' WHERE batch_id=? AND case_id=?", (bid, cid))
            conn.execute(
                """INSERT INTO chain_case_stage_runs
                   (batch_id, case_id, stage_index, node_id, attempt, execution_mode, status, queue_id, obs_uri, traj_uuid)
                   VALUES (?, ?, 0, 's0', 1, 'produce_and_verify', 'queued', 'q-iso', 'obs://b/q0', ?)""",
                (bid, cid, f"u-q0-{i}"),
            )

    # 1. Verify funnel SQL aggregation counts every status accurately (including multi-attempt latest & missing pending)
    funnel_resp = client.get(f"/api/chains/{bid}/funnel", headers=headers)
    assert funnel_resp.status_code == 200, funnel_resp.text
    f0, f1 = funnel_resp.json()["funnel"]
    assert f0["pass_count"] == 7      # 0..4 + 8..9
    assert f0["running"] == 3         # 5..7
    assert f0["error_count"] == 10    # 10..19 (NOT 15; attempt-1 errors on 0..4 superseded by attempt-2 pass!)
    assert f0["queued"] == 170        # 20..189
    assert f0["pending"] == 10        # 190..199
    assert f1["pass_count"] == 5      # 0..4
    assert f1["queued"] == 2          # 8..9
    assert f1["skipped_count"] == 10  # 10..19
    assert f1["pending"] == 183       # 200 - (5 + 2 + 10)

    # 2. Verify lightweight archive summary reports exact 5 eligible cases + in_flight=True
    arch_resp = client.get(f"/api/chains/{bid}/archive", headers=headers)
    assert arch_resp.status_code == 200, arch_resp.text
    arch = arch_resp.json()
    assert arch["eligible_count"] == 5
    assert arch["pending_count"] == 5
    assert arch["archived_count"] == 0

    # 3. Verify _claim_dispatchable_runs claims ONLY s1's 2 open slots (s0 is full at 3/3)
    claimed = chain_scheduler._claim_dispatchable_runs(bid)
    assert len(claimed) == 2
    assert all(ctx.stage_index == 1 for _, ctx in claimed)
    # Subsequent call when both s0 (3/3) and s1 (2/2) are full claims 0 immediately
    assert chain_scheduler._claim_dispatchable_runs(bid) == []


def test_chain_stage_glue_invokes_legacy_4arg_harness_automation_and_harvests_trajectory(tmp_path: Path, monkeypatch):
    """Compat test for OBS openclaw-task code repos (e.g. code_repo_id=55) whose main() omits run_id."""
    task_root = tmp_path / "legacy_openclaw_task"
    task_root.mkdir(parents=True, exist_ok=True)
    # Seed a stale trajectory file from an older run to ensure only the newly produced file is harvested
    stale_dir = task_root / "logs" / "trajectories" / "20261201T000000"
    stale_dir.mkdir(parents=True, exist_ok=True)
    (stale_dir / "old_session.json").write_text(
        json.dumps({"turns": [{"user_input": "stale", "agent_content": "stale"}]}),
        encoding="utf-8",
    )

    # Legacy 4-arg harness_automation.py (no run_id parameter, module-level _RUN_ID)
    (task_root / "harness_automation.py").write_text(
        "import json\n"
        "from pathlib import Path\n"
        "_RUN_ID = '20261223T090000'\n"
        "async def main(config_file=None, config_dict=None, harness_type=None, traj_stats_result=None):\n"
        "    out_dir = Path('logs') / 'trajectories' / _RUN_ID\n"
        "    out_dir.mkdir(parents=True, exist_ok=True)\n"
        "    (out_dir / 'query1.json').write_text(json.dumps({\n"
        "        'turns': [{'turn': 1, 'user_input': 'build alarm app', 'agent_content': 'done building alarm app'}],\n"
        "        'outcome': 'completed',\n"
        "    }), encoding='utf-8')\n"
        "    if traj_stats_result:\n"
        "        Path(traj_stats_result).write_text(json.dumps({'ok': True}), encoding='utf-8')\n"
        "    return {'result_main': {'content': 'done building alarm app'}}\n",
        encoding="utf-8",
    )

    cfg_file = tmp_path / "task_config.json"
    cfg_file.write_text(
        json.dumps({
            "input_dir": {"user_dir": {"path": "environments/demo"}},
            "agents": [{"name": "main", "skills": []}],
            "queries": [{"agent_name": "main", "text": "build alarm app", "use_simulator": False}],
        }),
        encoding="utf-8",
    )

    import importlib.util

    glue_file = PLATFORM_DIR.parent.parent / "openclaw-task" / "src" / "chain_stage_glue.py"
    spec_mod = importlib.util.spec_from_file_location("team312_chain_stage_glue", glue_file)
    assert spec_mod is not None and spec_mod.loader is not None
    chain_stage_glue = importlib.util.module_from_spec(spec_mod)
    monkeypatch.setitem(sys.modules, "team312_chain_stage_glue", chain_stage_glue)
    spec_mod.loader.exec_module(chain_stage_glue)

    # Isolate HOME so _harvest_real_production_artifacts never scans the host user's ~/.claude
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))

    # Ensure fresh import of our temporary harness_automation module
    monkeypatch.delitem(sys.modules, "harness_automation", raising=False)
    monkeypatch.setenv("BATCH_CODE_DIR", str(task_root))
    monkeypatch.syspath_prepend(str(task_root))

    stage_art_dir = tmp_path / "stage_art"
    sbx_ws = tmp_path / "sbx_ws"
    stage_art_dir.mkdir(parents=True, exist_ok=True)
    sbx_ws.mkdir(parents=True, exist_ok=True)

    log_lines: list[str] = []
    spec = {
        "batch_id": "Chain-20261223-015",
        "case_id": "lite_app_1201_100_q1",
        "node_id": "stage-1-produce",
        "attempt": 1,
        "harness_type": "claude-code",
        "stage_obs_uri": "obs://test-chain-bucket/runs/t312/tasks/lite_app_1201_100_q1/stage-1-produce/attempt-001/",
        "stage_params": {
            "produce_driver": "claude-code",
            "execution_backend": "hive_sandbox",
            "task_config_path": str(cfg_file),
        },
        "input_spec": {},
        "model_slots": {},
        "verifier_config": {},
    }

    ckpt = chain_stage_glue._run_production_step(
        spec,
        sandbox_workspace=sbx_ws,
        stage_artifact_dir=stage_art_dir,
        log_lines=log_lines,
    )
    assert ckpt["status"] == "succeeded"
    traj = json.loads((stage_art_dir / "rollout" / "trajectory.json").read_text(encoding="utf-8"))
    assert len(traj["messages"]) == 2
    assert traj["messages"][0]["content"] == "build alarm app"
    assert traj["messages"][1]["content"] == "done building alarm app"
    assert any("omits run_id parameter" in ln for ln in log_lines)


def test_template_default_dsh_rule_filter_adapts_for_cc_and_oc_nodes():
    """Template-default DSH rule_filter_v4 auto-adapts for CC/OC nodes; explicit qc_override is respected."""
    tpl = {
        "id": 8,
        "name": "前端-CC-任务模板",
        "owner": "admin",
        "harness_type": "dsh",
        "pipeline_config": {
            "enabled": True,
            "topology": "linear",
            "nodes": [
                {
                    "node_id": "stage-1-cc",
                    "order": 0,
                    "execution_mode": "produce_and_verify",
                    "harness_type": "claude-code",
                    "image": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
                    "queue_id": "q-iso",
                    "max_concurrency": 4,
                    "qc_override": None,
                },
            ],
        },
        "qc_config": {
            "enabled": True,
            "repo_url": "https://git.example.com/team/general-agent.git",
            "tag": "release-20261217",
            "subdir": "modules/03-trajectory-qa/qc_scripts",
            "entrypoint": "dsh_scripts@20261112/rule_filter_v4_dsh_general.py",
            "enable_rules": True,
        },
    }
    compiled = compile_config_template_for_native_chain(tpl)
    assert (
        compiled["stages"][0]["verifier_config"]["verifier_script_ref"]
        == "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py"
    )

    # Explicit per-node qc_override is NOT rewritten
    tpl_explicit = json.loads(json.dumps(tpl))
    tpl_explicit["pipeline_config"]["nodes"][0]["qc_override"] = {
        "enabled": True,
        "repo_url": "https://git.example.com/team/general-agent.git",
        "tag": "release-20261217",
        "subdir": "modules/03-trajectory-qa/qc_scripts",
        "entrypoint": "dsh_scripts@20261112/rule_filter_v4_dsh_general.py",
        "enable_rules": True,
    }
    compiled_explicit = compile_config_template_for_native_chain(tpl_explicit)
    assert (
        compiled_explicit["stages"][0]["verifier_config"]["verifier_script_ref"]
        == "dsh_scripts@20261112/rule_filter_v4_dsh_general.py"
    )


def _load_glue_module(monkeypatch, mod_name: str = "team312_chain_stage_glue_extra"):
    import importlib.util

    glue_file = PLATFORM_DIR.parent.parent / "openclaw-task" / "src" / "chain_stage_glue.py"
    spec_mod = importlib.util.spec_from_file_location(mod_name, glue_file)
    assert spec_mod is not None and spec_mod.loader is not None
    mod = importlib.util.module_from_spec(spec_mod)
    monkeypatch.setitem(sys.modules, mod_name, mod)
    spec_mod.loader.exec_module(mod)
    return mod


def test_cc_runtime_guards_provision_claude_md_and_block_binary_read(tmp_path: Path, monkeypatch):
    """Verify CC runtime guards inject CLAUDE.md + PreToolUse binary Read blocker for main & evaluator."""
    import subprocess

    glue = _load_glue_module(monkeypatch, "team312_glue_cc_guards")
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("IMAGE_READING", "off")

    task_root = tmp_path / "batch_code"
    task_root.mkdir(parents=True, exist_ok=True)
    staged_cfg = tmp_path / "staged.json"
    staged_cfg.write_text(
        json.dumps(
            {
                "input_dir": {"agent_dir": "agents", "skill_dir": "skills"},
                "agents": [
                    {"name": "main", "skills": [], "config": ["TOOLS.md"]},
                    {"name": "evaluator", "skills": ["verify-frontend"], "config": ["TOOLS.md"]},
                ],
                "queries": [{"agent_name": "main", "text": "build app"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    log_lines: list[str] = []
    glue._prepare_claude_code_runtime_guards(
        staged_cfg,
        task_root=task_root,
        stage_params={},
        log_lines=log_lines,
    )

    # 1. Both main & evaluator agents now list CLAUDE.md, and agents/{CLAUDE,TOOLS}.md exist
    patched = json.loads(staged_cfg.read_text(encoding="utf-8"))
    for ag in patched["agents"]:
        assert "CLAUDE.md" in ag["config"]
    assert (task_root / "agents" / "CLAUDE.md").is_file()
    assert (task_root / "agents" / "TOOLS.md").is_file()
    assert "禁止使用 `Read` 直接读取" in (task_root / "agents" / "CLAUDE.md").read_text(encoding="utf-8")

    # 2. Both ~/.claude/workspace and ~/.claude/workspace-evaluator have CLAUDE.md + PreToolUse hook (NO env override)
    for ws in (fake_home / ".claude" / "workspace", fake_home / ".claude" / "workspace-evaluator"):
        assert (ws / "CLAUDE.md").is_file()
        settings_doc = json.loads((ws / ".claude" / "settings.json").read_text(encoding="utf-8"))
        assert "env" not in settings_doc
        pre_hooks = settings_doc["hooks"]["PreToolUse"]
        assert any(h.get("matcher") == "Read" for h in pre_hooks)
        hook_py = ws / ".claude" / "hooks" / "guard_binary_read.py"
        assert hook_py.is_file()

        # Execute the real hook script against blocked and allowed tool calls
        for blocked_path in ("/tmp/shot.png", "photo.JPG", "report.pdf", "preview.webp"):
            p = subprocess.run(
                [sys.executable, str(hook_py)],
                input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": blocked_path}}),
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert p.returncode == 2, f"expected exit 2 for {blocked_path}, got {p.returncode}"
            assert "Blocked:" in p.stderr
            assert "tool_not_found" not in p.stderr.lower()

        for allowed_payload in (
            {"tool_name": "Read", "tool_input": {"file_path": "index.html"}},
            {"tool_name": "Read", "tool_input": {"file_path": "app.py"}},
            {"tool_name": "Bash", "tool_input": {"command": "ls shot.png"}},
        ):
            p = subprocess.run(
                [sys.executable, str(hook_py)],
                input=json.dumps(allowed_payload),
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert p.returncode == 0, f"expected exit 0 for {allowed_payload}, got {p.returncode}: {p.stderr}"

    # 3. Verify custom agents/CLAUDE.md (e.g. from agents_obs) is preserved verbatim & cc_block_binary_read=False works
    task_root2 = tmp_path / "batch_code_custom"
    (task_root2 / "agents").mkdir(parents=True, exist_ok=True)
    custom_md = "# custom agents3 CLAUDE.md\n禁止直接读图\n"
    (task_root2 / "agents" / "CLAUDE.md").write_text(custom_md, encoding="utf-8")
    fake_home2 = tmp_path / "fake_home2"
    fake_home2.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home2))
    staged_cfg2 = tmp_path / "staged2.json"
    staged_cfg2.write_text(
        json.dumps({"input_dir": {"agent_dir": "agents"}, "agents": [{"name": "main", "config": ["TOOLS.md"]}]}),
        encoding="utf-8",
    )
    glue._prepare_claude_code_runtime_guards(
        staged_cfg2,
        task_root=task_root2,
        stage_params={"cc_block_binary_read": False},
        log_lines=[],
    )
    assert (fake_home2 / ".claude" / "workspace" / "CLAUDE.md").read_text(encoding="utf-8") == custom_md
    assert not (fake_home2 / ".claude" / "workspace" / ".claude" / "settings.json").exists()


def test_recover_orphan_running_clears_sandbox_released_on_reclaim(t312_env):
    """Re-claimed orphan-recovered runs must reset sandbox_released=0 so UI doesn't show stale released state."""
    client = t312_env["client"]
    headers = t312_env["headers"]
    r = client.post(
        "/api/chains",
        json={
            "name": "reclaim-sandbox-released-check",
            "obs_root": "obs://test-chain-bucket/runs/reclaim-sbx",
            "stages": [{"node_id": "s1", "execution_mode": "produce_only", "queue_id": "q-iso", "max_concurrency": 1}],
            "case_ids": ["c-reclaim"],
            "auto_start": False,
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    bid = r.json()["id"]

    with db.get_connection() as conn:
        conn.execute("UPDATE chain_batches SET status='running' WHERE id=?", (bid,))
        conn.execute("UPDATE chain_cases SET status='running' WHERE batch_id=?", (bid,))
        conn.execute(
            """INSERT INTO chain_case_stage_runs
               (batch_id, case_id, stage_index, node_id, attempt, execution_mode, status, queue_id, obs_uri, traj_uuid)
               VALUES (?, 'c-reclaim', 0, 's1', 1, 'produce_only', 'running', 'q-iso', 'obs://test-chain-bucket/r/1', 'u-r1')""",
            (bid,),
        )

    assert chain_scheduler.recover_orphan_running() == 1
    with db.get_connection() as conn:
        row_after_rec = conn.execute(
            "SELECT status, sandbox_released FROM chain_case_stage_runs WHERE batch_id=?", (bid,)
        ).fetchone()
        assert row_after_rec["status"] == "queued"
        assert row_after_rec["sandbox_released"] == 1

    claimed = chain_scheduler._claim_dispatchable_runs(bid)
    assert len(claimed) == 1
    with db.get_connection() as conn:
        row_after_claim = conn.execute(
            "SELECT status, sandbox_released, sandbox_released_at FROM chain_case_stage_runs WHERE batch_id=?",
            (bid,),
        ).fetchone()
        assert row_after_claim["status"] == "running"
        assert row_after_claim["sandbox_released"] == 0
        assert row_after_claim["sandbox_released_at"] is None


def test_model_key_gen_retries_502_and_sanitizes_http_errors():
    """request_api_key retries transient 502/503 and scrubs query tokens from UpstreamKeyError."""
    import httpx
    from api.services import model_key_gen as mkg

    cfg = {
        "default": {"base_url": "*", "method": "GET", "endpoint": "/api/invite", "response_key_field": "api_key"},
        "endpoints": [
            {"match": "llm-gateway.example.internal:8082", "method": "GET", "endpoint": "/api/invite", "params": {"token": "nap_secret_token_999999"}}
        ],
    }

    calls = {"n": 0}

    class _Flaky502Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None):
            calls["n"] += 1
            req = httpx.Request("GET", url, params=params)
            if calls["n"] == 1:
                return httpx.Response(502, text="<html>502 Bad Gateway</html>", request=req)
            return httpx.Response(200, json={"api_key": "sk-recovered-key-123456"}, request=req)

    key = asyncio.run(
        mkg.request_api_key(
            "http://llm-gateway.example.internal:8082/v1",
            "self_host",
            "team312-retry-test",
            cfg=cfg,
            http_client_factory=_Flaky502Client,
            max_retries_429=2,
            retry_base_delay=0.01,
        )
    )
    assert key == "sk-recovered-key-123456"
    assert calls["n"] == 2

    class _Always429Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None):
            req = httpx.Request("GET", url, params=params)
            return httpx.Response(429, text="", request=req)

    with pytest.raises(mkg.UpstreamKeyError) as exc_info:
        asyncio.run(
            mkg.request_api_key(
                "http://llm-gateway.example.internal:8082/v1",
                "self_host",
                "team312-429-test",
                cfg=cfg,
                http_client_factory=_Always429Client,
                max_retries_429=0,
            )
        )
    err_text = str(exc_info.value)
    assert "429" in err_text and "限流" in err_text
    assert "nap_secret_token_999999" not in err_text


def _load_inline_qc_pkg():
    repo_root = PLATFORM_DIR.parents[3] if len(PLATFORM_DIR.parents) > 3 else PLATFORM_DIR.parent
    runtime_dir = repo_root / "modules" / "03-trajectory-qa" / "orchestration" / "runtime"
    if str(runtime_dir) not in sys.path:
        sys.path.insert(0, str(runtime_dir))
    import inline_qc  # type: ignore

    return inline_qc, repo_root / "modules" / "03-trajectory-qa" / "qc_scripts"


def _make_cc_window_record(
    *,
    task_id: str,
    session_id: str,
    cw: int,
    cw_total: int,
    trailing_system: bool,
    inject_orphan_tool: bool = False,
    padding_chars: int = 8000,
) -> dict:
    """Build a realistic multi-turn Claude Code PGML2 compaction window record."""
    pad = "x" * padding_chars
    messages: list[dict] = [
        {"role": "system", "content": f"You are a Claude agent. {pad}"},
        {"role": "user", "content": f"Build the alarm web app for window {cw} of {cw_total}."},
    ]
    if inject_orphan_tool:
        messages.append(
            {
                "role": "tool",
                "tool_call_id": "call_orphan_001",
                "content": "<tool_use_error>InputValidationError: Write invalid JSON</tool_use_error>",
            }
        )
    for step in range(1, 5):
        tcid = f"call_w{cw}_s{step}"
        messages.append(
            {
                "role": "assistant",
                "content": f"Window {cw} step {step}: inspecting and updating project files.",
                "tool_calls": [
                    {
                        "id": tcid,
                        "type": "function",
                        "function": {"name": "Bash", "arguments": json.dumps({"command": f"echo w{cw}_s{step}"})},
                    }
                ],
            }
        )
        messages.append({"role": "tool", "tool_call_id": tcid, "content": f"ok w{cw}_s{step}"})
    if trailing_system:
        messages.append({"role": "system", "content": "<total_tokens>14000000 tokens left</total_tokens>"})
    else:
        messages.append(
            {
                "role": "assistant",
                "content": f"All alarm views, 6 verified photos, and Playwright checks passed for window {cw}.",
            }
        )
    return {
        "version": "2.1.0",
        "tools": [],
        "messages": messages,
        "meta_info": {
            "unique_info": {
                "eval_info": [{"completion": 1.0, "inclination": "accept", "notes": "e" * 5000}],
            },
            "task_id": task_id,
            "session_id": session_id,
            "branch": 1,
            "context_window": cw,
            "context_windows": cw_total,
        },
    }


def test_serialize_pgml_record_places_meta_info_window_keys_at_head():
    """serialize_pgml_record_bytes must place meta_info + window identity within the first 4096 bytes."""
    inline_qc, _ = _load_inline_qc_pkg()
    rec = _make_cc_window_record(
        task_id="lite_app_1201_100_q1",
        session_id="c4dd9204-633b-47a8-a882-48f82a7de501",
        cw=1,
        cw_total=3,
        trailing_system=True,
        padding_chars=20000,
    )
    raw = inline_qc.serialize_pgml_record_bytes(rec)
    head = raw[:4096].decode("utf-8", errors="ignore")
    assert head.startswith('{"meta_info":{')
    for token in (
        '"task_id":"lite_app_1201_100_q1"',
        '"session_id":"c4dd9204-633b-47a8-a882-48f82a7de501"',
        '"branch":1',
        '"context_window":1',
        '"context_windows":3',
    ):
        assert token in head
    assert json.loads(raw.decode("utf-8")) == rec


def test_inline_qc_multi_window_compaction_preserves_intermediate_windows(tmp_path: Path):
    """Real rule_filter_v4_1025_cc_general must keep ALL 3/3 compaction windows (no false model_unfinished)."""
    inline_qc, qc_scripts_dir = _load_inline_qc_pkg()
    recs = [
        _make_cc_window_record(task_id="case_017", session_id="sess-017", cw=1, cw_total=3, trailing_system=True),
        _make_cc_window_record(task_id="case_017", session_id="sess-017", cw=2, cw_total=3, trailing_system=True),
        _make_cc_window_record(task_id="case_017", session_id="sess-017", cw=3, cw_total=3, trailing_system=False),
    ]
    # Deliberately feed sort_keys=True bytes (messages before meta_info) to verify pipeline re-orders meta_info first
    legacy_sorted_bytes = b"".join(
        (json.dumps(r, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        for r in recs
    )
    cfg = inline_qc.InlineQcConfig(
        enable_rules=True,
        enable_model_qc=False,
        enable_step_mask=False,
        enable_format_filter=False,
        frontend=False,
        verifier_dir=str(qc_scripts_dir),
        verifier_script_ref="dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
    )
    res = inline_qc.run_inline_qc_local(
        case_id="case_017",
        harness="claude-code",
        work_dir=tmp_path / "run_017",
        config=cfg,
        panguml_bytes=legacy_sorted_bytes,
    )
    assert res.decision == "pass"
    rules_sum = res.pipeline_summary["rules"]
    assert rules_sum["status"] == "passed"
    assert rules_sum["input_count"] == 3
    assert rules_sum["passed_count"] == 3
    assert rules_sum["rejected_count"] == 0
    assert rules_sum["reject_reasons"] == []
    kept = [json.loads(line) for line in res.processed_bytes.splitlines() if line.strip()]
    assert [row["meta_info"]["context_window"] for row in kept] == [1, 2, 3]
    rule_checks = [c for c in res.checks if c.get("id") == "rules"]
    assert len(rule_checks) == 3
    assert all(c.get("passed") is True for c in rule_checks)
    assert rule_checks[0]["summary"].get("context_window_sessions") == 1


def test_inline_qc_multi_window_rejects_missing_successor_and_corrupt_window(tmp_path: Path):
    """Verify no false negatives (missing successor rejected) and mixed pass/reject attribution (like Chain-016)."""
    inline_qc, qc_scripts_dir = _load_inline_qc_pkg()
    cfg = inline_qc.InlineQcConfig(
        enable_rules=True,
        enable_model_qc=False,
        enable_step_mask=False,
        enable_format_filter=False,
        frontend=False,
        verifier_dir=str(qc_scripts_dir),
        verifier_script_ref="dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
    )

    # A) Crashed mid-compaction: cw=1/2 exists, cw=2/2 is MISSING -> must STILL be rejected as model_unfinished
    only_w1 = _make_cc_window_record(
        task_id="case_crashed", session_id="sess-crash", cw=1, cw_total=2, trailing_system=True
    )
    res_crashed = inline_qc.run_inline_qc_local(
        case_id="case_crashed",
        harness="claude-code",
        work_dir=tmp_path / "run_crashed",
        config=cfg,
        panguml_bytes=inline_qc.serialize_pgml_record_bytes(only_w1),
    )
    assert res_crashed.decision == "reject"
    assert "model_unfinished:last_role_not_assistant" in res_crashed.pipeline_summary["rules"]["reject_reasons"]

    # B) Mixed 2-window compaction (mirrors Chain-20261223-016):
    #    cw=1/2 is clean intermediate window -> PASS; cw=2/2 has orphan_tool_result -> REJECT
    w1 = _make_cc_window_record(task_id="case_016", session_id="sess-016", cw=1, cw_total=2, trailing_system=True)
    w2_bad = _make_cc_window_record(
        task_id="case_016",
        session_id="sess-016",
        cw=2,
        cw_total=2,
        trailing_system=False,
        inject_orphan_tool=True,
    )
    res_mixed = inline_qc.run_inline_qc_local(
        case_id="case_016",
        harness="claude-code",
        work_dir=tmp_path / "run_016",
        config=cfg,
        panguml_bytes=inline_qc.serialize_pgml_record_bytes(w1) + inline_qc.serialize_pgml_record_bytes(w2_bad),
    )
    assert res_mixed.decision == "pass"
    rules_sum = res_mixed.pipeline_summary["rules"]
    assert rules_sum["input_count"] == 2
    assert rules_sum["passed_count"] == 1
    assert rules_sum["rejected_count"] == 1
    assert any(r.startswith("orphan_tool_result") for r in rules_sum["reject_reasons"])
    assert "model_unfinished:last_role_not_assistant" not in rules_sum["reject_reasons"]
    kept = [json.loads(line) for line in res_mixed.processed_bytes.splitlines() if line.strip()]
    assert len(kept) == 1
    assert kept[0]["meta_info"]["context_window"] == 1


def test_inline_qc_panguml2_cc_collects_into_cc_rule_input(tmp_path: Path):
    """_run_panguml2_cc_cli must pass --out <target>/cc_rule_input to rule_collect_inputs_cc_general.py."""
    inline_qc, qc_scripts_dir = _load_inline_qc_pkg()
    from inline_qc import normalize as norm_mod  # type: ignore

    # Verify the real rule_collect_inputs_cc_general.py requires output.name == 'cc_rule_input'
    collect_script = (
        qc_scripts_dir
        / "dsh_posthandle"
        / "20261112"
        / "qc_convert_panguml_1102_cc_general"
        / "rule_collect_inputs_cc_general.py"
    )
    assert collect_script.is_file()
    assert 'output.name != "cc_rule_input"' in collect_script.read_text(encoding="utf-8")
    assert 'target / "cc_rule_input"' in Path(norm_mod.__file__).read_text(encoding="utf-8")



