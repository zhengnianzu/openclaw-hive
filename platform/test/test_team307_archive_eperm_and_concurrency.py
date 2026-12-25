# -*- coding: utf-8 -*-
"""TEAM-307: Regression tests for SFS Turbo archive EPERM fallback & queue concurrency fixes.

Covers:
1. ``chain_archive._atomic_write_text`` & full ``archive_chain_batch`` under NFSv3 / SFS Turbo
   ``os.replace`` raising ``PermissionError(errno.EPERM, "Operation not permitted")``:
   - writes all 7 artifacts cleanly via verified in-place fallback under bucket lock,
   - leaves zero ``.tmp`` orphan files,
   - uploads all 7 files to OBS uploader,
   - stays 100% idempotent on repeat runs and rerun superseding,
   - remains Fail-Closed on non-rename write errors (e.g. ``ENOSPC``) and still unlinks ``.tmp``.
2. ``resume_locator.write_manifest_atomic`` under ``os.replace`` raising ``EPERM``.
3. ``cancel_chain_batch`` immediately cancels in-flight stage tasks, runs sandbox ``finally:``
   cleanup, transitions ``chain_case_stage_runs`` to ``cancelled`` (``sandbox_released=1``),
   and frees shared queue concurrency slots for another waiting batch.
4. ``cancel_chain_batch`` without a live driver (orphan ``running`` rows) & ``recover_orphan_running``
   for cancelled batches finalize orphan ``running`` rows as ``cancelled`` (never ``queued``).
5. Queue concurrency visibility & dynamic unblock:
   - ``GET /api/chains/{batch_id}`` & ``/funnel`` expose ``queue_max_concurrency``,
     ``effective_max_concurrency``, ``queue_capped``, ``queue_throttled``, ``queue_throttle_reason``,
   - ``GET /api/queues`` includes active/queued native-chain stage runs in ``active_concurrency``
     and ``available_concurrency``,
   - ``PATCH /api/queues/{id}`` raising ``max_concurrency`` wakes running chain batches dynamically.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
from pathlib import Path
import sys
import threading
import time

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
from api.routers import queues as queues_router  # noqa: E402
from api.services import chain_archive  # noqa: E402
from api.services import chain_executor  # noqa: E402
from api.services import chain_scheduler  # noqa: E402
from api.services import resume_locator  # noqa: E402


@pytest.fixture()
def t307_env(tmp_path: Path, monkeypatch):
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
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-307-test-secret-key-0123456789")
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    for _env_key in (
        "HIVE_CHAIN_ARCHIVE_LOCAL_ROOT",
        "HIVE_CHAIN_ARCHIVE_OBS_DISABLE",
        "QC_ARCHIVE_OBS_DISABLE",
        "QC_STAGING",
    ):
        monkeypatch.delenv(_env_key, raising=False)
    monkeypatch.setenv("CHAIN_RUNNER_MODE", "local_sandbox")

    security.invalidate_user_cache()
    chain_scheduler.set_stage_runner(None)
    chain_archive.set_obs_uploader(None)
    chain_archive.set_obs_downloader(None)

    db.init_db()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
            ("admin1", security.get_password_hash("pass1234"), "admin"),
        )
        conn.execute(
            """INSERT INTO task_queues
               (id, name, max_concurrent, specialty, specialties_json, max_concurrency, enabled, paused, created_by)
               VALUES ('q-cap-2', '生产默认队列', 99, 'general', '["general"]', 2, 1, 0, 'admin1')"""
        )

    app = FastAPI()
    app.include_router(chains_router.router)
    app.include_router(queues_router.router)
    client = TestClient(app)
    token = security.create_access_token({"sub": "admin1"})
    headers = {"Authorization": f"Bearer {token}"}

    yield {
        "client": client,
        "headers": headers,
        "db_path": db_path,
        "inst_dir": inst_dir,
        "tmp_path": tmp_path,
    }
    chain_scheduler.wait_for_all_drivers(timeout=5.0)
    chain_scheduler.set_stage_runner(None)
    chain_archive.set_obs_uploader(None)
    chain_archive.set_obs_downloader(None)


def _write_local_traj(batch_id: str, case_id: str, node_id: str, attempt: int = 1) -> Path:
    mirror_root = chain_executor.chain_local_mirror_root(batch_id)
    dest = mirror_root / "tasks" / case_id / node_id / f"attempt-{attempt:03d}" / "rollout" / "verified_trajectory.jsonl"
    dest.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "case_id": case_id,
        "attempt": attempt,
        "messages": [
            {"role": "user", "content": f"task {case_id}"},
            {"role": "assistant", "content": f"solved {case_id}", "weight": 1.0},
        ],
        "step_mask": [1],
        "meta_info": {"unique_info": {"uuid": f"u-{case_id}-a{attempt}"}},
    }
    dest.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    return dest


def test_archive_chain_batch_succeeds_under_sfs_turbo_eperm_and_leaves_no_tmp(t307_env, monkeypatch):
    """When SFS Turbo NFSv3 rejects os.replace with EPERM, archiving falls back cleanly with zero .tmp residue."""
    client = t307_env["client"]
    headers = t307_env["headers"]

    async def pass_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        _write_local_traj(ctx.batch_id, ctx.case_id, ctx.node_id, ctx.attempt)
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}",
            sandbox_released=True,
            sandbox_released_at="2026-12-23T17:00:00+00:00",
            status="pass",
            verdict="pass",
            obs_uri=ctx.stage_obs_uri,
            traj_uuid=ctx.traj_uuid,
            receipt={
                "status": "ok",
                "decision": "pass",
                "outputs": {
                    "verified_trajectory_obs_uri": f"{ctx.stage_obs_uri.rstrip('/')}/rollout/verified_trajectory.jsonl",
                    "workspace_obs_uri": f"{ctx.stage_obs_uri.rstrip('/')}/rollout/workspace",
                },
            },
        )

    chain_scheduler.set_stage_runner(pass_runner)

    resp = client.post(
        "/api/chains",
        json={
            "name": "sfs-turbo-archive-test",
            "obs_root": "obs://test-chain-bucket/chains/sfs-archive",
            "stages": [
                {
                    "node_id": "stage-1-produce",
                    "name": "生产+质检",
                    "execution_mode": "produce_and_verify",
                    "harness_type": "dsh",
                    "max_concurrency": 4,
                }
            ],
            "case_ids": ["case-001", "case-002"],
            "archive_config": {
                "enabled": False,
                "mode": "manual",
                "target_obs_path": "obs://test-chain-bucket/archive/sfs-target",
                "upload_to_obs": True,
            },
            "auto_start": True,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    batch_id = resp.json()["id"]

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if client.get(f"/api/chains/{batch_id}", headers=headers).json()["status"] == "completed":
            break
        time.sleep(0.05)
    assert client.get(f"/api/chains/{batch_id}", headers=headers).json()["status"] == "completed"

    # Simulate Huawei SFS Turbo NFSv3: os.replace ALWAYS raises PermissionError(EPERM)
    replace_calls: list[tuple[str, str]] = []

    def _sfs_turbo_eperm_replace(src, dst):
        replace_calls.append((str(src), str(dst)))
        raise PermissionError(errno.EPERM, "Operation not permitted", str(src), None, str(dst))

    monkeypatch.setattr(chain_archive.os, "replace", _sfs_turbo_eperm_replace)

    uploaded_pairs: list[tuple[str, str]] = []

    def _mock_uploader(file_pairs, target_obs_path):
        for local_fp, obs_uri in file_pairs:
            assert local_fp.is_file(), f"missing file before upload: {local_fp}"
            assert local_fp.stat().st_size > 0
            uploaded_pairs.append((local_fp.name, obs_uri))
        return {"uploaded": True, "status": "uploaded", "files": [u for _, u in file_pairs]}

    chain_archive.set_obs_uploader(_mock_uploader)

    # First archive run
    ar1 = client.post(
        f"/api/chains/{batch_id}/archive",
        json={"target_obs_path": "obs://test-chain-bucket/archive/sfs-target"},
        headers=headers,
    )
    assert ar1.status_code == 200, ar1.text
    body1 = ar1.json()
    assert body1["status"] == "completed", body1
    assert body1["obs_uploaded"] is True
    assert body1["added_count"] == 2
    assert body1["run_jsonl_lines"] == 2
    assert body1["archive_jsonl_lines"] == 2
    assert len(uploaded_pairs) == 7
    # Per-run rename_state detects EPERM on first file and skips redundant .tmp writes on files 2..7
    assert len(replace_calls) == 1

    # Verify zero leftover .tmp files anywhere under archive local_dir
    local_dir = Path(body1["archive"]["local_dir"])
    leftover_tmps = list(local_dir.rglob("*.tmp"))
    assert leftover_tmps == [], f"Unexpected leftover .tmp files: {leftover_tmps}"

    # Verify all 7 persisted files are valid JSON/JSONL with expected 2 entries
    run_jsonl = Path(body1["artifacts"]["run_jsonl_local_path"])
    arch_jsonl = Path(body1["artifacts"]["archive_jsonl_local_path"])
    umap_jsonl = Path(body1["artifacts"]["uuid_map_jsonl_local_path"])
    umap_json = Path(body1["artifacts"]["uuid_map_json_local_path"])
    manifest = Path(body1["artifacts"]["batch_manifest_local_path"])
    index_fp = Path(body1["artifacts"]["archive_index_local_path"])

    assert len([ln for ln in run_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]) == 2
    assert len([ln for ln in arch_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]) == 2
    assert len([ln for ln in umap_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]) == 2
    assert len(json.loads(umap_json.read_text(encoding="utf-8"))) == 2
    assert json.loads(manifest.read_text(encoding="utf-8"))["total_archived_entries"] == 2
    assert json.loads(index_fp.read_text(encoding="utf-8"))["entries_count"] == 2

    # Second (idempotent) archive run under EPERM: 0 added, 2 skipped_duplicates, still succeeds
    ar2 = client.post(
        f"/api/chains/{batch_id}/archive",
        json={"target_obs_path": "obs://test-chain-bucket/archive/sfs-target"},
        headers=headers,
    )
    assert ar2.status_code == 200
    body2 = ar2.json()
    assert body2["status"] == "completed"
    assert body2["added_count"] == 0
    assert body2["skipped_duplicates"] == 2
    assert list(local_dir.rglob("*.tmp")) == []


def test_atomic_write_text_fail_closed_on_non_rename_error(tmp_path: Path, monkeypatch):
    """Non-rename OSError (e.g. ENOSPC) must still raise and clean up the .tmp file."""
    target = tmp_path / "out.jsonl"

    def _enospc_replace(src, dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(chain_archive.os, "replace", _enospc_replace)
    with pytest.raises(OSError) as ei:
        chain_archive._atomic_write_text(target, '{"ok": true}\n')
    assert ei.value.errno == errno.ENOSPC
    assert not target.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_resume_locator_write_manifest_atomic_handles_sfs_turbo_eperm(tmp_path: Path, monkeypatch):
    """resume_locator.write_manifest_atomic also survives SFS Turbo EPERM with zero .tmp residue."""
    manifest_path = tmp_path / "resume.json"

    def _eperm_replace(src, dst):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(resume_locator.os, "replace", _eperm_replace)
    resume_locator.write_manifest_atomic(str(manifest_path), {"t1.json": {"run_id": "R1", "resume_from_turn": 3}})
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["t1.json"]["resume_from_turn"] == 3
    assert list(tmp_path.glob("*.tmp")) == []


def test_cancel_chain_batch_cancels_in_flight_tasks_and_frees_queue_quota(t307_env):
    """Cancelling batch A immediately cancels in-flight sandboxes and releases shared queue slots to batch B."""
    client = t307_env["client"]
    headers = t307_env["headers"]

    b1_started = threading.Event()
    b1_cancelled_ids: list[str] = []
    b1_started_count = 0
    b2_started_ids: list[str] = []
    b2_all_started = threading.Event()
    lock = threading.Lock()

    async def blocking_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        nonlocal b1_started_count
        if ctx.batch_id == b1_id:
            with lock:
                b1_started_count += 1
                if b1_started_count >= 2:
                    b1_started.set()
            try:
                await asyncio.sleep(60.0)
            except asyncio.CancelledError:
                with lock:
                    b1_cancelled_ids.append(ctx.case_id)
                raise
        else:
            with lock:
                b2_started_ids.append(ctx.case_id)
                if len(b2_started_ids) >= 2:
                    b2_all_started.set()
            await asyncio.sleep(0.05)
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}",
            sandbox_released=True,
            sandbox_released_at="2026-12-23T17:00:00+00:00",
            status="pass",
            verdict="pass",
            obs_uri=ctx.stage_obs_uri,
            traj_uuid=ctx.traj_uuid,
            receipt={"status": "ok", "decision": "pass"},
        )

    chain_scheduler.set_stage_runner(blocking_runner)

    r1 = client.post(
        "/api/chains",
        json={
            "name": "batch-to-cancel",
            "obs_root": "obs://test-chain-bucket/chains/b1",
            "stages": [{"node_id": "s1", "execution_mode": "produce_only", "queue_id": "q-cap-2", "max_concurrency": 1000}],
            "case_ids": ["a-1", "a-2", "a-3"],
            "auto_start": True,
        },
        headers=headers,
    )
    assert r1.status_code == 200, r1.text
    b1_id = r1.json()["id"]
    assert b1_started.wait(timeout=5.0), "Batch 1 should occupy all 2 queue slots"

    # Check queue visibility & throttling while Batch 1 holds 2/2 slots on q-cap-2
    q_info = client.get("/api/queues/q-cap-2", headers=headers).json()
    assert q_info["max_concurrency"] == 2
    assert q_info["active_concurrency"] == 2
    assert q_info["available_concurrency"] == 0

    b1_detail = client.get(f"/api/chains/{b1_id}", headers=headers).json()
    assert b1_detail["max_concurrency"] == 1000
    assert b1_detail["queue_max_concurrency"] == 2
    assert b1_detail["effective_max_concurrency"] == 2
    assert b1_detail["queue_capped"] is True
    assert b1_detail["queue_throttled"] is True
    assert "q-cap-2" in b1_detail["queue_throttle_reason"]
    assert "1000" in b1_detail["queue_throttle_reason"]

    # Start Batch 2 on the same queue (initially blocked at 0/2 available)
    r2 = client.post(
        "/api/chains",
        json={
            "name": "batch-waiting-quota",
            "obs_root": "obs://test-chain-bucket/chains/b2",
            "stages": [{"node_id": "s1", "execution_mode": "produce_only", "queue_id": "q-cap-2", "max_concurrency": 1000}],
            "case_ids": ["b-1", "b-2"],
            "auto_start": True,
        },
        headers=headers,
    )
    assert r2.status_code == 200, r2.text
    b2_id = r2.json()["id"]
    time.sleep(0.15)
    assert len(b2_started_ids) == 0, "Batch 2 must wait while Batch 1 occupies 2/2 slots"

    # Cancel Batch 1 -> in-flight tasks must be cancelled immediately & Batch 2 must get all 2 slots and complete!
    cancel_resp = client.post(f"/api/chains/{b1_id}/cancel", headers=headers)
    assert cancel_resp.status_code == 200, cancel_resp.text
    assert cancel_resp.json()["status"] == "cancelled"

    assert b2_all_started.wait(timeout=5.0), "Batch 2 must immediately reclaim freed queue slots"

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if client.get(f"/api/chains/{b2_id}", headers=headers).json()["status"] == "completed":
            break
        time.sleep(0.05)
    assert client.get(f"/api/chains/{b2_id}", headers=headers).json()["status"] == "completed"
    assert sorted(b1_cancelled_ids) == ["a-1", "a-2"]

    with db.get_connection() as conn:
        still_running = conn.execute(
            "SELECT COUNT(*) AS c FROM chain_case_stage_runs WHERE batch_id=? AND status='running'",
            (b1_id,),
        ).fetchone()["c"]
        assert still_running == 0


def test_recover_orphan_running_finalizes_cancelled_batch_runs_and_queue_patch_unblocks(t307_env):
    """1) recover_orphan_running marks cancelled batch's running rows as cancelled;
    2) PATCH /api/queues/{id} increasing max_concurrency dynamically unblocks a running batch."""
    client = t307_env["client"]
    headers = t307_env["headers"]

    # 1. Cancelled batch with orphan running stage_run row (mimics pre-fix production Chain-20261224-001)
    r_old = client.post(
        "/api/chains",
        json={
            "name": "cancelled-orphan",
            "obs_root": "obs://test-chain-bucket/chains/old",
            "stages": [{"node_id": "s1", "execution_mode": "produce_only", "queue_id": "q-cap-2", "max_concurrency": 4}],
            "case_ids": ["old-1"],
            "auto_start": False,
        },
        headers=headers,
    )
    assert r_old.status_code == 200
    old_id = r_old.json()["id"]
    with db.get_connection() as conn:
        conn.execute("UPDATE chain_batches SET status='cancelled' WHERE id=?", (old_id,))
        conn.execute(
            """INSERT INTO chain_case_stage_runs
               (batch_id, case_id, stage_index, node_id, attempt, execution_mode, status, queue_id, obs_uri, traj_uuid)
               VALUES (?, 'old-1', 0, 's1', 1, 'produce_only', 'running', 'q-cap-2', 'obs://test-chain-bucket/o/1', 'u-o1')""",
            (old_id,),
        )

    recovered = chain_scheduler.recover_orphan_running()
    assert recovered == 1
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT status, sandbox_released FROM chain_case_stage_runs WHERE batch_id=? AND case_id='old-1'",
            (old_id,),
        ).fetchone()
        assert row["status"] == "cancelled"
        assert row["sandbox_released"] == 1

    # 2. Raising queue max_concurrency via PATCH /api/queues/q-cap-2 dynamically expands live concurrency 2 -> 4
    active_lock = threading.Lock()
    active_now = 0
    peak_active = 0
    reached_2 = threading.Event()
    reached_4 = threading.Event()
    release_all = threading.Event()

    async def hold_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        nonlocal active_now, peak_active
        with active_lock:
            active_now += 1
            peak_active = max(peak_active, active_now)
            if active_now >= 2:
                reached_2.set()
            if active_now >= 4:
                reached_4.set()
        try:
            while not release_all.is_set():
                await asyncio.sleep(0.02)
        finally:
            with active_lock:
                active_now -= 1
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}",
            sandbox_released=True,
            sandbox_released_at="2026-12-23T17:00:00+00:00",
            status="pass",
            verdict="pass",
            obs_uri=ctx.stage_obs_uri,
            traj_uuid=ctx.traj_uuid,
            receipt={"status": "ok", "decision": "pass"},
        )

    chain_scheduler.set_stage_runner(hold_runner)
    r_live = client.post(
        "/api/chains",
        json={
            "name": "live-scale-up",
            "obs_root": "obs://test-chain-bucket/chains/scale",
            "stages": [{"node_id": "s1", "execution_mode": "produce_only", "queue_id": "q-cap-2", "max_concurrency": 1000}],
            "case_ids": ["s-1", "s-2", "s-3", "s-4"],
            "auto_start": True,
        },
        headers=headers,
    )
    assert r_live.status_code == 200
    live_id = r_live.json()["id"]
    assert reached_2.wait(timeout=5.0)
    time.sleep(0.15)
    assert peak_active == 2

    # Hot-update queue quota from 2 -> 4 without restarting
    patch_resp = client.patch("/api/queues/q-cap-2", json={"max_concurrency": 4}, headers=headers)
    assert patch_resp.status_code == 200, patch_resp.text
    assert patch_resp.json()["max_concurrency"] == 4

    assert reached_4.wait(timeout=5.0), "Raising queue max_concurrency must expand running batch immediately"
    assert peak_active == 4

    release_all.set()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if client.get(f"/api/chains/{live_id}", headers=headers).json()["status"] == "completed":
            break
        time.sleep(0.05)
    assert client.get(f"/api/chains/{live_id}", headers=headers).json()["status"] == "completed"
