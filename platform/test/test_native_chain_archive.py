# -*- coding: utf-8 -*-
"""TEAM-280: HIVE native chain final archive configuration, execution & API tests.

Covers:
1. Backward compatibility for legacy batches without archive_config
2. Final all-passed trajectory filtering (excludes reject/error/running/pending/skipped)
3. Canonical uuid_map + cross-node metadata generation aligned with TEAM-251
4. Auto micro-batch streaming archive + terminal flush in auto_streaming mode
5. Idempotent deduplication & incremental archive after targeted rerun (and attempt superseding)
6. Dynamic target_obs_path override on POST /api/chains/{batch_id}/archive & allow_override guard
7. Fail-Closed path traversal & whitelist prefix rejection on both batch creation and archive trigger
8. Per-normalized-target bucket lock concurrency safety (same path serialized, distinct paths parallel)
9. Manual trigger, mock OBS uploader, failure + secret scrubbing + retry recovery, OBS disable guard
10. RBAC enforcement (401 unauth, viewer 403 on POST / 200 on GET, operator & admin 200)
11. Batch list & detail archive_summary + chain_profiles archive_config persistence
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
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
from api.services import chain_archive  # noqa: E402
from api.services import chain_executor  # noqa: E402
from api.services import chain_scheduler  # noqa: E402


@pytest.fixture()
def archive_env(tmp_path: Path, monkeypatch):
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
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-280-test-secret-key-0123456789")
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    for _env_key in (
        "CHAIN_OBS_AK", "CHAIN_OBS_SK", "CHAIN_OBS_ENDPOINT", "CHAIN_OBSUTIL_CONFIG_PATH",
        "OBS_AK", "OBS_SK", "OBS_ENDPOINT", "OBSUTIL_CONFIG_PATH",
        "HIVE_OBS_AK", "HIVE_OBS_SK", "HIVE_OBS_ENDPOINT",
        "OBS_ACCESS_KEY_ID", "OBS_SECRET_ACCESS_KEY", "IK", "KK", "EK",
        "HIVE_CHAIN_ARCHIVE_OBS_UPLOAD", "HIVE_CHAIN_ARCHIVE_OBS_DOWNLOAD",
        "HIVE_CHAIN_ARCHIVE_ALLOWED_PREFIXES", "QC_ARCHIVE_ALLOWED_OBS_PREFIXES",
        "QC_ARCHIVE_ALLOWED_PREFIXES", "HIVE_CHAIN_ARCHIVE_OBS_DISABLE",
        "QC_ARCHIVE_OBS_DISABLE", "QC_STAGING",
    ):
        monkeypatch.delenv(_env_key, raising=False)
    monkeypatch.setattr(config_mod.settings, "IK", "")
    monkeypatch.setattr(config_mod.settings, "KK", "")
    monkeypatch.setattr(config_mod.settings, "EK", "")
    monkeypatch.setenv("CHAIN_RUNNER_MODE", "local_sandbox")

    security.invalidate_user_cache()
    chain_scheduler.set_stage_runner(None)
    chain_archive.set_obs_uploader(None)
    chain_archive.set_obs_downloader(None)

    db.init_db()
    # Second init_db verifies idempotent migration
    db.init_db()

    with db.get_connection() as conn:
        for uname, role in (("viewer1", "viewer"), ("operator1", "operator"), ("admin1", "admin")):
            conn.execute(
                "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
                (uname, security.get_password_hash("pass1234"), role),
            )

    app = FastAPI()
    app.include_router(chains_router.router)
    client = TestClient(app)

    tokens = {
        role: security.create_access_token({"sub": uname})
        for uname, role in (("viewer1", "viewer"), ("operator1", "operator"), ("admin1", "admin"))
    }

    def auth_headers(role: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {tokens[role]}"}

    yield {
        "client": client,
        "auth": auth_headers,
        "db_path": db_path,
        "inst_dir": inst_dir,
        "tmp_path": tmp_path,
    }
    chain_scheduler.wait_for_all_drivers(timeout=5.0)
    chain_scheduler.set_stage_runner(None)
    chain_archive.set_obs_uploader(None)
    chain_archive.set_obs_downloader(None)


def _wait_batch_status(
    client: TestClient,
    headers: dict[str, str],
    batch_id: str,
    targets=("completed", "failed", "cancelled"),
    timeout: float = 15.0,
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/chains/{batch_id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        if data["status"] in targets:
            return data
        time.sleep(0.05)
    raise AssertionError(f"Batch {batch_id} did not reach {targets} within {timeout}s")


def _two_stage_spec() -> list[dict]:
    return [
        {
            "node_id": "stage-1-produce",
            "name": "阶段1 生产+内联质检",
            "execution_mode": "produce_and_verify",
            "harness_type": "dsh",
            "max_concurrency": 4,
        },
        {
            "node_id": "stage-2-verify",
            "name": "阶段2 独立复检",
            "execution_mode": "verify_only",
            "harness_type": "dsh",
            "max_concurrency": 4,
        },
    ]


def _write_local_stage_trajectory(
    batch_id: str,
    case_id: str,
    node_id: str,
    attempt: int,
    *,
    rel_path: str = "trajectory.json",
    payload: dict | list | None = None,
) -> Path:
    mirror_root = chain_executor.chain_local_mirror_root(batch_id)
    dest = mirror_root / "tasks" / case_id / node_id / f"attempt-{int(attempt):03d}" / rel_path
    dest.parent.mkdir(parents=True, exist_ok=True)
    if payload is None:
        payload = {
            "format": "hive-chain-trajectory/v1",
            "case_id": case_id,
            "attempt": attempt,
            "messages": [
                {"role": "user", "content": f"solve {case_id} (attempt {attempt})"},
                {"role": "assistant", "content": f"done {case_id} v{attempt}", "weight": 1.0},
            ],
            "step_mask": [1],
            "meta_info": {
                "unique_info": {
                    "uuid": f"src-uuid-{case_id}-a{attempt}",
                    "path": f"/output/workspace/{batch_id}/{case_id}/session.json",
                }
            },
        }
    if rel_path.endswith(".jsonl"):
        rows = payload if isinstance(payload, list) else [payload]
        text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    dest.write_text(text, encoding="utf-8")
    return dest


def _make_fake_runner(outcomes_by_case_stage: dict[tuple[str, int, int], str], delays: dict[tuple[str, int], float] | None = None):
    delays = delays or {}

    async def _runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        delay = delays.get((ctx.case_id, ctx.stage_index), 0.0)
        if delay > 0:
            await asyncio.sleep(delay)
        verdict = outcomes_by_case_stage.get(
            (ctx.case_id, ctx.stage_index, ctx.attempt),
            outcomes_by_case_stage.get((ctx.case_id, ctx.stage_index, 0), "pass"),
        )
        now = chain_archive._utc_now()
        obs_base = ctx.stage_obs_uri.rstrip("/")
        if verdict == "pass":
            _write_local_stage_trajectory(
                ctx.batch_id,
                ctx.case_id,
                ctx.node_id,
                ctx.attempt,
                rel_path="trajectory.json",
            )
        receipt = {
            "decision": verdict,
            "outputs": {
                "workspace_obs_uri": f"{obs_base}/workspace",
                "trajectory_obs_uri": f"{obs_base}/trajectory.json",
            },
        }
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}-s{ctx.stage_index}-a{ctx.attempt}",
            sandbox_released=True,
            sandbox_released_at=now,
            status=verdict,
            verdict=verdict,
            obs_uri=obs_base + "/",
            traj_uuid=ctx.traj_uuid,
            receipt=receipt,
            error_code="" if verdict == "pass" else f"SIM_{verdict.upper()}",
            error_message="" if verdict == "pass" else f"simulated {verdict}",
        )

    return _runner


def test_legacy_batch_without_archive_config_and_final_all_passed_filtering(archive_env):
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")

    # c1, c2 pass both stages; c3 rejects stage 1; c4 rejects stage 2; c5 errors stage 1
    chain_scheduler.set_stage_runner(
        _make_fake_runner(
            {
                ("c1", 0, 1): "pass",
                ("c1", 1, 1): "pass",
                ("c2", 0, 1): "pass",
                ("c2", 1, 1): "pass",
                ("c3", 0, 1): "reject",
                ("c4", 0, 1): "pass",
                ("c4", 1, 1): "reject",
                ("c5", 0, 1): "error",
            }
        )
    )

    # Create WITHOUT archive_config -> 100% backward compatible
    resp = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "legacy-no-archive-cfg",
            "stages": _two_stage_spec(),
            "case_ids": ["c1", "c2", "c3", "c4", "c5"],
            "auto_start": True,
        },
    )
    assert resp.status_code == 200, resp.text
    created = resp.json()
    bid = created["id"]
    assert created["archive_config"]["enabled"] is False
    assert created["archive_config"]["mode"] == "manual"
    assert created["archive_summary"]["status"] == "idle"

    detail = _wait_batch_status(client, op_h, bid)
    assert detail["archive_summary"]["status"] == "idle"
    assert detail["archive_summary"]["eligible_count"] == 2
    assert detail["archive_summary"]["archived_count"] == 0
    assert detail["archive_summary"]["pending_count"] == 2

    # List endpoint also exposes archive_summary
    lst = client.get("/api/chains", headers=op_h)
    assert lst.status_code == 200
    found = next(x for x in lst.json()["items"] if x["id"] == bid)
    assert found["archive_summary"]["eligible_count"] == 2
    assert found["archive_summary"]["status"] == "idle"

    # Manual trigger archives ONLY final all-passed cases (c1, c2)
    trig = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={})
    assert trig.status_code == 200, trig.text
    body = trig.json()
    assert body["status"] == "completed"
    assert body["eligible_count"] == 2
    assert body["added_count"] == 2
    assert body["skipped_duplicates"] == 0
    assert body["excluded_count"] == 3
    assert set(body["excluded_reasons"].keys()) == {"c3", "c4", "c5"}

    # Verify canonical uuid_map files & cross-node metadata
    jsonl_path = Path(body["artifacts"]["uuid_map_jsonl_local_path"])
    json_path = Path(body["artifacts"]["uuid_map_json_local_path"])
    index_path = Path(body["artifacts"]["archive_index_local_path"])
    manifest_path = Path(body["artifacts"]["batch_manifest_local_path"])
    assert jsonl_path.is_file()
    assert json_path.is_file()
    assert index_path.is_file()
    assert manifest_path.is_file()

    lines = [json.loads(l) for l in jsonl_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 2
    assert {row["case_id"] for row in lines} == {"c1", "c2"}
    for row in lines:
        assert row["run_id"] == bid
        assert row["qc_status"] == "pass"
        assert row["final_status"] == "pass"
        assert row["terminal_node_id"] == "stage-2-verify"
        # workspace_obs points to produce stage (stage-1-produce) since stage-2 is verify_only
        assert "/stage-1-produce/attempt-001/workspace" in row["workspace_obs"]
        assert set(row["nodes"].keys()) == {"stage-1-produce", "stage-2-verify"}
        assert row["nodes"]["stage-1-produce"]["qc_status"] == "pass"
        assert row["nodes"]["stage-2-verify"]["qc_status"] == "pass"

    flat_map = json.loads(json_path.read_text(encoding="utf-8"))
    assert len(flat_map) == 2
    for row in lines:
        assert flat_map[row["traj_uuid"]]["case_id"] == row["case_id"]

    # Reject only_final_passed=False (Fail-Closed)
    bad = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={"only_final_passed": False})
    assert bad.status_code == 400


def test_auto_streaming_micro_batch_and_terminal_flush(archive_env):
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")

    # 5 cases: c1 & c2 fast pass, c3 rejects, c4 & c5 slower pass; micro_batch_size=2
    # Expect: micro-batch archives c1+c2 before batch finishes, then second micro-batch / flush archives c4+c5
    # plus add c6 slowest pass so 5 passed total -> 2 + 2 + 1 (final flush!)
    chain_scheduler.set_stage_runner(
        _make_fake_runner(
            {
                ("c1", 0, 1): "pass", ("c1", 1, 1): "pass",
                ("c2", 0, 1): "pass", ("c2", 1, 1): "pass",
                ("c3", 0, 1): "reject",
                ("c4", 0, 1): "pass", ("c4", 1, 1): "pass",
                ("c5", 0, 1): "pass", ("c5", 1, 1): "pass",
                ("c6", 0, 1): "pass", ("c6", 1, 1): "pass",
            },
            delays={
                ("c1", 0): 0.01, ("c1", 1): 0.01,
                ("c2", 0): 0.01, ("c2", 1): 0.01,
                ("c4", 0): 0.15, ("c4", 1): 0.05,
                ("c5", 0): 0.15, ("c5", 1): 0.05,
                ("c6", 0): 0.25, ("c6", 1): 0.10,
            },
        )
    )

    target_uri = "obs://test-chain-bucket/archive/261222/auto_stream_test"
    resp = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "auto-streaming-batch",
            "stages": _two_stage_spec(),
            "case_ids": ["c1", "c2", "c3", "c4", "c5", "c6"],
            "archive_config": {
                "enabled": True,
                "mode": "auto_streaming",
                "target_obs_path": target_uri + "/",  # trailing slash normalized
                "micro_batch_size": 2,
            },
            "auto_start": True,
        },
    )
    assert resp.status_code == 200, resp.text
    bid = resp.json()["id"]
    assert resp.json()["archive_config"]["target_obs_path"] == target_uri

    _wait_batch_status(client, op_h, bid)

    arch = client.get(f"/api/chains/{bid}/archive", headers=op_h).json()
    assert arch["status"] == "completed"
    assert arch["target_obs_path"] == target_uri
    assert arch["eligible_count"] == 5
    assert arch["archived_count"] == 5
    assert arch["pending_count"] == 0
    assert arch["failed_count"] == 0

    # Verify micro-batch streaming runs + final flush occurred
    sources = [r["trigger_source"] for r in arch["recent_runs"]]
    assert "auto_micro_batch" in sources
    assert len(arch["recent_runs"]) >= 2

    jsonl_path = Path(arch["artifacts"]["uuid_map_jsonl_local_path"])
    entries = [json.loads(l) for l in jsonl_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(entries) == 5
    assert {e["case_id"] for e in entries} == {"c1", "c2", "c4", "c5", "c6"}


def test_idempotent_dedup_and_targeted_rerun_incremental_archive(archive_env):
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")

    # Initially c1 passes, c2 fails at stage 1; on attempt 2, c2 passes both stages!
    # Also test rerunning already-passed c1 (attempt 2 passes) -> supersedes cleanly.
    chain_scheduler.set_stage_runner(
        _make_fake_runner(
            {
                ("c1", 0, 1): "pass", ("c1", 1, 1): "pass",
                ("c1", 0, 2): "pass", ("c1", 1, 2): "pass",
                ("c2", 0, 1): "reject",
                ("c2", 0, 2): "pass", ("c2", 1, 2): "pass",
            }
        )
    )

    resp = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "dedup-and-rerun-batch",
            "stages": _two_stage_spec(),
            "case_ids": ["c1", "c2"],
            "archive_config": {
                "enabled": True,
                "mode": "manual",
                "target_obs_path": "obs://test-chain-bucket/archive/rerun_demo",
            },
            "auto_start": True,
        },
    )
    assert resp.status_code == 200
    bid = resp.json()["id"]
    _wait_batch_status(client, op_h, bid)

    # First archive: c1 archived
    r1 = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert r1["added_count"] == 1
    assert r1["skipped_duplicates"] == 0
    assert r1["archive"]["archived_count"] == 1
    assert r1["archive"]["status"] == "completed"

    # Second identical archive: 0 added, 1 skipped duplicate, file has exactly 1 line
    r2 = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert r2["added_count"] == 0
    assert r2["skipped_duplicates"] == 1
    jsonl_path = Path(r2["artifacts"]["uuid_map_jsonl_local_path"])
    assert len([l for l in jsonl_path.read_text(encoding="utf-8").splitlines() if l.strip()]) == 1

    # Targeted rerun of failed c2 -> c2 now passes full chain!
    rr = client.post(
        f"/api/chains/{bid}/rerun",
        headers=op_h,
        json={"case_ids": ["c2"], "stage_index": 0, "continue_downstream": True},
    )
    assert rr.status_code == 200
    _wait_batch_status(client, op_h, bid)

    # Archive status transitions to partial (1 archived, 1 pending)
    st_mid = client.get(f"/api/chains/{bid}/archive", headers=op_h).json()
    assert st_mid["status"] == "partial"
    assert st_mid["eligible_count"] == 2
    assert st_mid["archived_count"] == 1
    assert st_mid["pending_count"] == 1

    # Incremental archive appends ONLY c2, skips c1
    r3 = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert r3["added_count"] == 1
    assert r3["skipped_duplicates"] == 1
    assert r3["archive"]["status"] == "completed"
    assert r3["archive"]["archived_count"] == 2
    assert r3["archive"]["pending_count"] == 0

    lines = [json.loads(l) for l in jsonl_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 2
    assert {x["case_id"] for x in lines} == {"c1", "c2"}
    c1_old_uuid = next(x["traj_uuid"] for x in lines if x["case_id"] == "c1")

    # Rerun already-passed c1 -> attempt 2 passes -> supersedes c1 cleanly without duplicating
    rr2 = client.post(
        f"/api/chains/{bid}/rerun",
        headers=op_h,
        json={"case_ids": ["c1"], "stage_index": 0, "continue_downstream": True},
    )
    assert rr2.status_code == 200
    _wait_batch_status(client, op_h, bid)

    r4 = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert r4["updated_count"] == 1
    assert r4["skipped_duplicates"] == 1
    lines_after = [json.loads(l) for l in jsonl_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines_after) == 2
    c1_new = next(x for x in lines_after if x["case_id"] == "c1")
    assert c1_new["attempt"] == 2
    assert c1_new["traj_uuid"] != c1_old_uuid


def test_dynamic_target_override_and_whitelist_security_boundaries(archive_env, monkeypatch):
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")
    chain_scheduler.set_stage_runner(_make_fake_runner({}))

    # 1. Fail-Closed validation at batch creation for illegal/unauthorized paths
    illegal_paths = [
        "../escape",
        "/etc/passwd",
        "obs://test-chain-bucket/archive/../task_data",
        "obs://test-chain-bucket/archive//double",
        "obs://test-chain-bucket",
        "http://example.com/archive/x",
        "obs://test-chain-bucket/archive/a\\b",
        "obs://test-chain-bucket/archive/a%2e%2e/b",
        "obs://unauthorized-bucket/archive/steal",
        "obs://test-chain-bucket/task_data/forbidden_dir",
    ]
    for bad_path in illegal_paths:
        res = client.post(
            "/api/chains",
            headers=op_h,
            json={
                "name": "bad-archive-path",
                "stages": _two_stage_spec(),
                "case_ids": ["c1"],
                "archive_config": {
                    "enabled": True,
                    "mode": "manual",
                    "target_obs_path": bad_path,
                },
            },
        )
        assert res.status_code == 400, f"Expected 400 for {bad_path!r}, got {res.status_code}: {res.text}"

    # Invalid mode / micro_batch_size / plaintext secret rejected
    for bad_cfg in (
        {"enabled": True, "mode": "bogus"},
        {"enabled": True, "micro_batch_size": 0},
        {"enabled": True, "micro_batch_size": True},
        {"enabled": True, "only_final_passed": False},
        {"enabled": True, "api_key": "leaked-key"},
    ):
        res = client.post(
            "/api/chains",
            headers=op_h,
            json={
                "name": "bad-cfg",
                "stages": _two_stage_spec(),
                "case_ids": ["c1"],
                "archive_config": bad_cfg,
            },
        )
        assert res.status_code == 400, f"Expected 400 for {bad_cfg!r}, got {res.status_code}"

    # 2. Valid batch with allow_override_at_archive=True supports dynamic target override
    res_ok = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "override-allowed",
            "stages": _two_stage_spec(),
            "case_ids": ["c1"],
            "archive_config": {
                "enabled": True,
                "mode": "manual",
                "target_obs_path": "obs://test-chain-bucket/archive/initial_dir",
                "allow_override_at_archive": True,
            },
            "auto_start": True,
        },
    )
    assert res_ok.status_code == 200
    bid = res_ok.json()["id"]
    _wait_batch_status(client, op_h, bid)

    # Dynamic override with illegal path rejected with 400
    bad_ovr = client.post(
        f"/api/chains/{bid}/archive",
        headers=op_h,
        json={"target_obs_path": "obs://evil-bucket/archive/x"},
    )
    assert bad_ovr.status_code == 400

    # Dynamic override with whitelisted path succeeds
    ovr = client.post(
        f"/api/chains/{bid}/archive",
        headers=op_h,
        json={"target_obs_path": "obs://test-chain-bucket/wanyi/archive/custom_override_dir/"},
    )
    assert ovr.status_code == 200, ovr.text
    ovr_data = ovr.json()
    assert ovr_data["target_obs_path"] == "obs://test-chain-bucket/wanyi/archive/custom_override_dir"
    assert ovr_data["target_source"] == "request_override"
    assert ovr_data["added_count"] == 1
    assert Path(ovr_data["artifacts"]["uuid_map_jsonl_local_path"]).is_file()

    # Subsequent GET /archive remembers the overridden target
    arch_get = client.get(f"/api/chains/{bid}/archive", headers=op_h).json()
    assert arch_get["target_obs_path"] == "obs://test-chain-bucket/wanyi/archive/custom_override_dir"
    assert arch_get["archived_count"] == 1

    # 3. Batch with allow_override_at_archive=False blocks override to a different target
    res_locked = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "override-locked",
            "stages": _two_stage_spec(),
            "case_ids": ["c1"],
            "archive_config": {
                "enabled": True,
                "mode": "manual",
                "target_obs_path": "obs://test-chain-bucket/archive/locked_dir",
                "allow_override_at_archive": False,
            },
            "auto_start": True,
        },
    )
    assert res_locked.status_code == 200
    bid_locked = res_locked.json()["id"]
    _wait_batch_status(client, op_h, bid_locked)

    denied_ovr = client.post(
        f"/api/chains/{bid_locked}/archive",
        headers=op_h,
        json={"target_obs_path": "obs://test-chain-bucket/archive/other_dir"},
    )
    assert denied_ovr.status_code == 400

    # 4. Explicit env whitelist strictly overrides defaults
    monkeypatch.setenv("HIVE_CHAIN_ARCHIVE_ALLOWED_PREFIXES", "obs://custom-only-bucket/approved")
    res_env_denied = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "env-denied",
            "stages": _two_stage_spec(),
            "case_ids": ["c1"],
            "archive_config": {
                "enabled": True,
                "target_obs_path": "obs://test-chain-bucket/archive/nope",
            },
        },
    )
    assert res_env_denied.status_code == 400
    res_env_ok = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "env-ok",
            "stages": _two_stage_spec(),
            "case_ids": ["c1"],
            "archive_config": {
                "enabled": True,
                "target_obs_path": "obs://custom-only-bucket/approved/batch_1",
            },
        },
    )
    assert res_env_ok.status_code == 200


def test_bucket_lock_concurrency_same_target_serialized_different_targets_parallel(archive_env):
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")
    chain_scheduler.set_stage_runner(_make_fake_runner({}))

    # Create 4 batches (b1 & b2 share same target; b3 & b4 use distinct targets)
    bids = []
    for i in range(4):
        resp = client.post(
            "/api/chains",
            headers=op_h,
            json={
                "name": f"conc-batch-{i}",
                "stages": _two_stage_spec(),
                "case_ids": [f"b{i}-c1", f"b{i}-c2"],
                "auto_start": True,
            },
        )
        assert resp.status_code == 200
        bid = resp.json()["id"]
        _wait_batch_status(client, op_h, bid)
        bids.append(bid)

    # A. Same normalized target path (one with trailing slash, one without) -> strictly serialized, zero overlap
    same_target = "obs://test-chain-bucket/archive/shared_bucket"
    in_critical = 0
    max_concurrent_same = 0
    guard = threading.Lock()

    def _slow_uploader_same(file_pairs, target_obs_path):
        nonlocal in_critical, max_concurrent_same
        with guard:
            in_critical += 1
            max_concurrent_same = max(max_concurrent_same, in_critical)
        time.sleep(0.08)
        with guard:
            in_critical -= 1
        return {"uploaded": True, "status": "uploaded", "files": [u for _, u in file_pairs]}

    chain_archive.set_obs_uploader(_slow_uploader_same)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(chain_archive.archive_chain_batch, bids[0], target_obs_path=same_target)
        f2 = pool.submit(chain_archive.archive_chain_batch, bids[1], target_obs_path=same_target + "/")
        r1 = f1.result()
        r2 = f2.result()

    assert max_concurrent_same == 1, "Same normalized target bucket MUST serialize strictly"
    assert r1["status"] == "completed" and r2["status"] == "completed"
    jsonl_path = Path(r1["artifacts"]["uuid_map_jsonl_local_path"])
    merged = [json.loads(l) for l in jsonl_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(merged) == 4
    assert {x["run_id"] for x in merged} == {bids[0], bids[1]}
    idx_doc = json.loads(Path(r1["artifacts"]["archive_index_local_path"]).read_text(encoding="utf-8"))
    assert idx_doc["entries_count"] == 4
    assert set(idx_doc["runs"].keys()) == {bids[0], bids[1]}

    # B. Different target paths -> execute genuinely in parallel (barrier releases only when BOTH enter concurrently)
    barrier = threading.Barrier(2, timeout=3.0)

    def _parallel_uploader(file_pairs, target_obs_path):
        barrier.wait()
        return {"uploaded": True, "status": "uploaded", "files": [u for _, u in file_pairs]}

    chain_archive.set_obs_uploader(_parallel_uploader)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f3 = pool.submit(
            chain_archive.archive_chain_batch,
            bids[2],
            target_obs_path="obs://test-chain-bucket/archive/dir_alpha",
        )
        f4 = pool.submit(
            chain_archive.archive_chain_batch,
            bids[3],
            target_obs_path="obs://test-chain-bucket/archive/dir_beta",
        )
        r3 = f3.result()
        r4 = f4.result()

    assert r3["status"] == "completed" and r4["status"] == "completed"
    assert r3["target_obs_path"] != r4["target_obs_path"]


def test_obs_upload_mock_failure_retry_and_disable_guard(archive_env, monkeypatch):
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")
    chain_scheduler.set_stage_runner(_make_fake_runner({}))

    resp = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "obs-retry-batch",
            "stages": _two_stage_spec(),
            "case_ids": ["c1", "c2"],
            "archive_config": {
                "enabled": True,
                "mode": "manual",
                "target_obs_path": "obs://test-chain-bucket/archive/retry_target",
            },
            "auto_start": True,
        },
    )
    bid = resp.json()["id"]
    _wait_batch_status(client, op_h, bid)

    # 1. Simulate OBS upload failure containing an accidental secret token -> must scrub & mark failed
    def _failing_uploader(file_pairs, target_obs_path):
        raise RuntimeError("OBS 503 failed with sk-secret1234567890abcdef123456")

    chain_archive.set_obs_uploader(_failing_uploader)
    fail_res = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={})
    assert fail_res.status_code == 200
    fdata = fail_res.json()
    assert fdata["status"] == "failed"
    assert fdata["obs_upload_status"] == "failed"
    assert fdata["failed_count"] >= 2
    assert "sk-secret1234567890abcdef123456" not in fdata["error_message"]
    assert "[REDACTED]" in fdata["error_message"]

    st_fail = client.get(f"/api/chains/{bid}/archive", headers=op_h).json()
    assert st_fail["status"] == "failed"
    assert st_fail["failed_count"] >= 2
    assert "[REDACTED]" in st_fail["last_error"]

    # 2. Retry with succeeding mock uploader -> uploads 5 artifacts and recovers to completed
    uploaded_calls: list[list[str]] = []

    def _ok_uploader(file_pairs, target_obs_path):
        uris = [u for _, u in file_pairs]
        uploaded_calls.append(uris)
        return {"uploaded": True, "status": "uploaded", "files": uris}

    chain_archive.set_obs_uploader(_ok_uploader)
    retry_res = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={"retry_failed": True})
    assert retry_res.status_code == 200
    rdata = retry_res.json()
    assert rdata["status"] == "completed"
    assert rdata["obs_uploaded"] is True
    assert rdata["obs_upload_status"] == "uploaded"
    assert rdata["failed_count"] == 0
    assert rdata["error_message"] == ""
    assert len(uploaded_calls) == 1
    assert any(u.endswith("/archive.uuid_map.jsonl") for u in uploaded_calls[0])
    assert any(u.endswith("/uuid_map.json") for u in uploaded_calls[0])
    assert any(u.endswith("/archive_index.json") for u in uploaded_calls[0])

    st_ok = client.get(f"/api/chains/{bid}/archive", headers=op_h).json()
    assert st_ok["status"] == "completed"
    assert st_ok["archived_count"] == 2
    assert st_ok["failed_count"] == 0
    assert st_ok["last_error"] == ""

    # 3. Default uploader obeys HIVE_CHAIN_ARCHIVE_OBS_DISABLE=1
    chain_archive.set_obs_uploader(None)
    monkeypatch.setenv("HIVE_CHAIN_ARCHIVE_OBS_DISABLE", "1")
    dis_res = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert dis_res["obs_uploaded"] is False
    assert dis_res["obs_upload_status"] == "disabled"


def test_archive_rbac_and_profile_persistence(archive_env):
    client = archive_env["client"]
    viewer_h = archive_env["auth"]("viewer")
    op_h = archive_env["auth"]("operator")
    admin_h = archive_env["auth"]("admin")
    chain_scheduler.set_stage_runner(_make_fake_runner({}))

    # TEAM-286: chain_profiles writes are deprecated (410); archive_config now lives on config_templates
    dep_resp = client.post(
        "/api/chains/profiles",
        headers=op_h,
        json={"name": "deprecated", "stages": _two_stage_spec()},
    )
    assert dep_resp.status_code == 410

    # Seed config_template with archive_config and compile batch via config_template_id
    with db.get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO config_templates
               (name, owner, harness_type, pipeline_config_json, archive_config_json)
               VALUES (?, 'operator1', 'dsh', ?, ?)""",
            (
                "归档标准配置模板",
                json.dumps(
                    {
                        "enabled": True,
                        "topology": "linear",
                        "runner_mode": "local_sandbox",
                        "specialty": "general",
                        "nodes": [
                            {"node_id": "stage-1-produce", "name": "s1", "execution_mode": "produce_and_verify", "harness_type": "dsh", "queue_id": "", "max_concurrency": 4},
                            {"node_id": "stage-2-verify", "name": "s2", "execution_mode": "verify_only", "harness_type": "dsh", "queue_id": "", "max_concurrency": 2},
                        ],
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "enabled": True,
                        "mode": "manual",
                        "target_obs_path": "obs://test-chain-bucket/archive/from_template",
                        "micro_batch_size": 15,
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        tpl_id = int(cur.lastrowid)

    # Create batch inheriting archive_config from config_template_id
    create_resp = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "from-template-batch",
            "config_template_id": tpl_id,
            "case_ids": ["c1"],
            "auto_start": True,
        },
    )
    assert create_resp.status_code == 200, create_resp.text
    bid = create_resp.json()["id"]
    assert create_resp.json()["archive_config"]["target_obs_path"] == "obs://test-chain-bucket/archive/from_template"
    assert create_resp.json()["archive_config"]["micro_batch_size"] == 15
    _wait_batch_status(client, op_h, bid)

    # Unauthenticated -> 401
    assert client.get(f"/api/chains/{bid}/archive").status_code == 401
    assert client.post(f"/api/chains/{bid}/archive", json={}).status_code == 401

    # viewer -> GET 200, POST 403
    assert client.get(f"/api/chains/{bid}/archive", headers=viewer_h).status_code == 200
    assert client.post(f"/api/chains/{bid}/archive", headers=viewer_h, json={}).status_code == 403

    # operator -> POST 200
    assert client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).status_code == 200

    # admin -> POST 200 & DELETE cleans up archive tables too
    assert client.post(f"/api/chains/{bid}/archive", headers=admin_h, json={}).status_code == 200
    assert client.delete(f"/api/chains/{bid}", headers=admin_h).status_code == 200
    assert client.get(f"/api/chains/{bid}/archive", headers=admin_h).status_code == 404

    # Options exposes default_archive_prefix and allowed_archive_prefixes
    opts = client.get("/api/chains/options", headers=viewer_h).json()
    assert opts["default_archive_prefix"] == "obs://test-chain-bucket/archive"
    assert "obs://test-chain-bucket/archive" in opts["allowed_archive_prefixes"]
    assert len(opts["archive_modes"]) == 2


def test_auto_streaming_rerun_auto_flush_and_default_obsutil_subprocess_mock(archive_env, monkeypatch, tmp_path):
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")

    # c1 passes initially; c2 rejects at stage 1, then passes on attempt 2 -> auto_streaming must auto-archive c2!
    chain_scheduler.set_stage_runner(
        _make_fake_runner(
            {
                ("c1", 0, 1): "pass", ("c1", 1, 1): "pass",
                ("c2", 0, 1): "reject",
                ("c2", 0, 2): "pass", ("c2", 1, 2): "pass",
            }
        )
    )

    resp = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "auto-stream-rerun-flush",
            "stages": _two_stage_spec(),
            "case_ids": ["c1", "c2"],
            "archive_config": {
                "enabled": True,
                "mode": "auto_streaming",
                "target_obs_path": "obs://test-chain-bucket/archive/auto_rerun",
                "micro_batch_size": 5,
            },
            "auto_start": True,
        },
    )
    assert resp.status_code == 200
    bid = resp.json()["id"]
    _wait_batch_status(client, op_h, bid)

    arch1 = client.get(f"/api/chains/{bid}/archive", headers=op_h).json()
    assert arch1["status"] == "completed"
    assert arch1["archived_count"] == 1

    # Targeted rerun on c2 -> auto_final_flush automatically archives c2 with zero manual click
    rr = client.post(
        f"/api/chains/{bid}/rerun",
        headers=op_h,
        json={"case_ids": ["c2"], "stage_index": 0, "continue_downstream": True},
    )
    assert rr.status_code == 200
    _wait_batch_status(client, op_h, bid)

    arch2 = client.get(f"/api/chains/{bid}/archive", headers=op_h).json()
    assert arch2["status"] == "completed"
    assert arch2["eligible_count"] == 2
    assert arch2["archived_count"] == 2
    assert arch2["pending_count"] == 0

    # Verify _default_obs_uploader invokes obsutil with runtime env creds and scrubs them on error
    fake_bin = tmp_path / "fake_obsutil"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setattr(config_mod.settings, "OBSUTIL_PATH", str(fake_bin))
    monkeypatch.setenv("OBS_ACCESS_KEY_ID", "TEST_RUNTIME_AK_9999")
    monkeypatch.setenv("OBS_SECRET_ACCESS_KEY", "TEST_RUNTIME_SK_8888")
    monkeypatch.setenv("OBS_ENDPOINT", "https://obs.mock.local")

    invoked_cmds: list[list[str]] = []

    class _FakeProc:
        def __init__(self, rc: int, stderr: str = ""):
            self.returncode = rc
            self.stdout = ""
            self.stderr = stderr

    def _fake_subproc_ok(cmd, **kwargs):
        invoked_cmds.append(list(cmd))
        return _FakeProc(0)

    monkeypatch.setattr(chain_archive.subprocess, "run", _fake_subproc_ok)
    chain_archive.set_obs_uploader(None)

    ok_res = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert ok_res["status"] == "completed"
    assert ok_res["obs_uploaded"] is True
    assert ok_res["obs_upload_status"] == "uploaded"
    assert len(invoked_cmds) == 7
    assert invoked_cmds[0][0] == str(fake_bin)
    assert invoked_cmds[0][1] == "cp"
    # Verify AK/SK are never passed on CLI argv (uses 0600 ephemeral -config file)
    joined_argv = " ".join(" ".join(c) for c in invoked_cmds)
    assert "TEST_RUNTIME_AK_9999" not in joined_argv
    assert "TEST_RUNTIME_SK_8888" not in joined_argv
    assert any(c[3].endswith(f"/runs/{bid}/{bid}.jsonl") for c in invoked_cmds)
    assert any(c[3].endswith("/archive.jsonl") for c in invoked_cmds)

    def _fake_subproc_fail(cmd, **kwargs):
        return _FakeProc(1, stderr="auth fail for TEST_RUNTIME_AK_9999 / TEST_RUNTIME_SK_8888")

    monkeypatch.setattr(chain_archive.subprocess, "run", _fake_subproc_fail)
    fail_res = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert fail_res["status"] == "failed"
    assert "TEST_RUNTIME_AK_9999" not in fail_res["error_message"]
    assert "TEST_RUNTIME_SK_8888" not in fail_res["error_message"]
    assert "[REDACTED]" in fail_res["error_message"]


def test_partial_status_when_archiving_while_pending_cases_remain(archive_env):
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")

    # Create paused/in-progress state directly via controlled runner + pause
    started_c2 = threading.Event()
    release_c2 = threading.Event()

    async def _blocking_runner(ctx: chain_executor.StageExecutionContext):
        if ctx.case_id == "c2" and ctx.stage_index == 0:
            started_c2.set()
            await asyncio.to_thread(release_c2.wait, 5.0)
        now = chain_archive._utc_now()
        obs_base = ctx.stage_obs_uri.rstrip("/")
        _write_local_stage_trajectory(
            ctx.batch_id,
            ctx.case_id,
            ctx.node_id,
            ctx.attempt,
            rel_path="rollout/trajectory.json",
        )
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}-{ctx.stage_index}",
            sandbox_released=True,
            sandbox_released_at=now,
            status="pass",
            verdict="pass",
            obs_uri=obs_base + "/",
            traj_uuid=ctx.traj_uuid,
            receipt={
                "decision": "pass",
                "outputs": {
                    "rollout": {
                        "uri": f"{obs_base}/rollout/trajectory.json",
                        "workspace_uri": f"{obs_base}/rollout/workspace/",
                    }
                },
            },
        )

    chain_scheduler.set_stage_runner(_blocking_runner)
    resp = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "partial-mid-run",
            "stages": _two_stage_spec(),
            "case_ids": ["c1", "c2"],
            "auto_start": True,
        },
    )
    bid = resp.json()["id"]
    assert started_c2.wait(timeout=5.0)

    # Wait for c1 to pass both stages while c2 is still running
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        st = client.get(f"/api/chains/{bid}/archive", headers=op_h).json()
        if st["eligible_count"] == 1:
            break
        time.sleep(0.05)

    try:
        mid = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
        assert mid["added_count"] == 1
        assert mid["excluded_count"] == 1
        assert mid["excluded_reasons"]["c2"].startswith("case_status:")
        assert mid["archive"]["status"] == "partial"
        assert mid["archive"]["archived_count"] == 1
    finally:
        release_c2.set()

    _wait_batch_status(client, op_h, bid)
    # After c2 finishes, pending_count becomes 1 -> still partial until archived
    after_run = client.get(f"/api/chains/{bid}/archive", headers=op_h).json()
    assert after_run["status"] == "partial"
    assert after_run["eligible_count"] == 2
    assert after_run["pending_count"] == 1

    fin = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert fin["added_count"] == 1
    assert fin["skipped_duplicates"] == 1
    assert fin["archive"]["status"] == "completed"
    assert fin["archive"]["archived_count"] == 2
    assert fin["archive"]["pending_count"] == 0
    assert fin["run_jsonl_lines"] == 2
    assert fin["run_jsonl_bytes"] > 0


# ── TEAM-295: outputs.rollout URI resolution + paired training .jsonl export ─────────────


def test_rollout_nested_uri_precedence_and_fallback_alignment(archive_env):
    """Verify strict URI precedence across outputs/rollout/top-level and /rollout/workspace fallback."""
    obs_base = "obs://test-chain-bucket/runs/b1/tasks/c1/stage-1/attempt-001"

    def _entry_for_receipt(receipt: dict) -> dict:
        batch = {"id": "Chain-URI-001", "name": "uri-test", "obs_root": "obs://test-chain-bucket/runs/b1"}
        stages = [{"stage_index": 0, "node_id": "stage-1", "execution_mode": "produce_and_verify", "harness_type": "claude-code"}]
        case_row = {"case_id": "c1", "case_obs_root": "obs://test-chain-bucket/runs/b1/tasks/c1", "case_index_obs_uri": "", "input_spec_json": "{}"}
        case_runs = {
            0: {
                "attempt": 1,
                "traj_uuid": "uuid-c1-a1",
                "obs_uri": obs_base + "/",
                "execution_mode": "produce_and_verify",
                "receipt_json": json.dumps(receipt, ensure_ascii=False),
            }
        }
        return chain_archive._build_uuid_map_entry(
            batch, stages, case_row, case_runs,
            microbatch_id=None, archive_format="uuid_map_v1", archived_at="2026-12-22T00:00:00+00:00",
        )

    # 1. Highest priority: outputs.verified_trajectory_obs_uri & outputs.workspace_obs_uri + raw + qc_pipeline_summary
    e1 = _entry_for_receipt({
        "trajectory_obs_uri": f"{obs_base}/top_traj.json",
        "workspace_obs_uri": f"{obs_base}/top_ws",
        "outputs": {
            "verified_trajectory_obs_uri": f"{obs_base}/rollout/verified_trajectory.jsonl",
            "trajectory_obs_uri": f"{obs_base}/rollout/mid_traj.jsonl",
            "workspace_obs_uri": f"{obs_base}/rollout/workspace/",
            "rollout": {
                "verified_uri": f"{obs_base}/rollout/nested_verified.jsonl",
                "uri": f"{obs_base}/rollout/trajectory.json",
                "workspace_uri": f"{obs_base}/rollout/nested_ws/",
            },
            "qc_report": {"uri": f"{obs_base}/qc_report.json"},
            "qc_pipeline_summary": {"rules": "pass", "model_qc": "pass", "step_mask": "pass"},
        },
    })
    assert e1["trajectory_obs_uri"] == f"{obs_base}/rollout/verified_trajectory.jsonl"
    assert e1["raw_trajectory_obs_uri"] == f"{obs_base}/rollout/trajectory.json"
    assert e1["workspace_obs"] == f"{obs_base}/rollout/workspace"
    assert e1["workspace_obs_uri"] == f"{obs_base}/rollout/workspace"
    assert e1["nodes"]["stage-1"]["qc_report_obs_uri"] == f"{obs_base}/qc_report.json"
    assert e1["qc_pipeline_summary"] == {"rules": "pass", "model_qc": "pass", "step_mask": "pass"}
    assert e1["nodes"]["stage-1"]["qc_pipeline_summary"] == {"rules": "pass", "model_qc": "pass", "step_mask": "pass"}

    # 2. Priority 2: outputs.trajectory_obs_uri > outputs.rollout.verified_uri
    e2 = _entry_for_receipt({
        "trajectory_obs_uri": f"{obs_base}/top_traj.json",
        "outputs": {
            "trajectory_obs_uri": f"{obs_base}/rollout/out_traj.jsonl",
            "rollout": {
                "verified_uri": f"{obs_base}/rollout/nested_verified.jsonl",
                "uri": f"{obs_base}/rollout/trajectory.json",
                "workspace_uri": f"{obs_base}/rollout/workspace/",
            },
        },
    })
    assert e2["trajectory_obs_uri"] == f"{obs_base}/rollout/out_traj.jsonl"
    assert e2["workspace_obs"] == f"{obs_base}/rollout/workspace"
    assert e2["raw_trajectory_obs_uri"] == f"{obs_base}/rollout/trajectory.json"

    # 3. Priority 3: outputs.rollout.verified_uri > outputs.rollout.uri
    e3 = _entry_for_receipt({
        "trajectory_obs_uri": f"{obs_base}/top_traj.json",
        "workspace_obs_uri": f"{obs_base}/top_ws",
        "outputs": {
            "rollout": {
                "verified_uri": f"{obs_base}/rollout/nested_verified.jsonl",
                "uri": f"{obs_base}/rollout/trajectory.json",
                "workspace_uri": f"{obs_base}/rollout/workspace/",
            },
        },
    })
    assert e3["trajectory_obs_uri"] == f"{obs_base}/rollout/nested_verified.jsonl"
    assert e3["workspace_obs"] == f"{obs_base}/rollout/workspace"

    # 4. Priority 4 (current chain_stage_glue.py shape): outputs.rollout.uri & outputs.rollout.workspace_uri (no null!)
    e4 = _entry_for_receipt({
        "outputs": {
            "rollout": {
                "uri": f"{obs_base}/rollout/trajectory.json",
                "workspace_uri": f"{obs_base}/rollout/workspace/",
            },
        },
    })
    assert e4["trajectory_obs_uri"] == f"{obs_base}/rollout/trajectory.json"
    assert e4["workspace_obs"] == f"{obs_base}/rollout/workspace"
    assert not e4["workspace_obs"].endswith("/attempt-001/workspace")

    # 5. Priority 5 & fallback: top-level receipt.trajectory_obs_uri / receipt.workspace_obs_uri, then <obs_uri>/rollout/workspace
    e5 = _entry_for_receipt({
        "trajectory_obs_uri": f"{obs_base}/top_traj.json",
        "workspace_obs_uri": f"{obs_base}/top_ws/",
        "outputs": {},
    })
    assert e5["trajectory_obs_uri"] == f"{obs_base}/top_traj.json"
    assert e5["workspace_obs"] == f"{obs_base}/top_ws"

    e6 = _entry_for_receipt({"outputs": {}})
    assert e6["trajectory_obs_uri"] is None
    assert e6["workspace_obs"] == f"{obs_base}/rollout/workspace"


def test_export_jsonl_and_legacy_json_preserve_fields_and_align_uuid_map(archive_env):
    """Verify mixed TEAM-296 .jsonl (1-line + multi-line) and legacy .json trajectories merge cleanly with full metadata."""
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")

    async def _mixed_format_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        now = chain_archive._utc_now()
        obs_base = ctx.stage_obs_uri.rstrip("/")
        if ctx.stage_index == 0:
            if ctx.case_id == "c_jsonl_1":
                _write_local_stage_trajectory(
                    ctx.batch_id, ctx.case_id, ctx.node_id, ctx.attempt,
                    rel_path="rollout/verified_trajectory.jsonl",
                    payload=[{
                        "messages": [
                            {"role": "user", "content": "build dashboard"},
                            {"role": "assistant", "content": "built index.html", "weight": 1.0},
                        ],
                        "step_mask": [1],
                        "tools": [{"name": "Write"}],
                        "custom_tag": "team296-verified",
                        "meta_info": {"unique_info": {"uuid": "orig-pgml-uuid-1", "path": "/out/c_jsonl_1/session.json"}},
                    }],
                )
                receipt = {
                    "decision": "pass",
                    "outputs": {
                        "verified_trajectory_obs_uri": f"{obs_base}/rollout/verified_trajectory.jsonl",
                        "trajectory_obs_uri": f"{obs_base}/rollout/verified_trajectory.jsonl",
                        "workspace_obs_uri": f"{obs_base}/rollout/workspace/",
                        "rollout": {
                            "uri": f"{obs_base}/rollout/trajectory.json",
                            "verified_uri": f"{obs_base}/rollout/verified_trajectory.jsonl",
                            "workspace_uri": f"{obs_base}/rollout/workspace/",
                        },
                        "qc_pipeline_summary": {"rules": "pass", "frontend_qc": "pass", "model_qc": "pass", "step_mask": "pass"},
                    },
                }
            elif ctx.case_id == "c_jsonl_multi":
                _write_local_stage_trajectory(
                    ctx.batch_id, ctx.case_id, ctx.node_id, ctx.attempt,
                    rel_path="rollout/verified_trajectory.jsonl",
                    payload=[
                        {
                            "messages": [
                                {"role": "user", "content": "long reasoning part 1"},
                                {"role": "assistant", "content": "step 1", "weight": 0.5},
                            ],
                            "step_mask": [0, 1],
                            "part": 1,
                        },
                        {
                            "messages": [
                                {"role": "user", "content": "long reasoning part 2"},
                                {"role": "assistant", "content": "step 2", "weight": 1.0},
                            ],
                            "step_mask": [1, 1],
                            "part": 2,
                        },
                    ],
                )
                receipt = {
                    "decision": "pass",
                    "outputs": {
                        "rollout": {
                            "verified_uri": f"{obs_base}/rollout/verified_trajectory.jsonl",
                            "uri": f"{obs_base}/rollout/trajectory.json",
                            "workspace_uri": f"{obs_base}/rollout/workspace/",
                        },
                    },
                }
            else:
                # Legacy single-object .json via nested outputs.rollout.uri only
                _write_local_stage_trajectory(
                    ctx.batch_id, ctx.case_id, ctx.node_id, ctx.attempt,
                    rel_path="rollout/trajectory.json",
                    payload={
                        "format": "hive-chain-trajectory/v1",
                        "case_id": ctx.case_id,
                        "messages": [
                            {"role": "user", "content": "legacy task"},
                            {"role": "assistant", "content": "legacy answer", "weight": 1.0},
                        ],
                        "evaluations": [{"inclination": "accept"}],
                    },
                )
                receipt = {
                    "decision": "pass",
                    "outputs": {
                        "rollout": {
                            "uri": f"{obs_base}/rollout/trajectory.json",
                            "workspace_uri": f"{obs_base}/rollout/workspace/",
                        },
                        "qc_report": {"uri": f"{obs_base}/qc_report.json"},
                    },
                }
        else:
            # Stage 2 verify_only does not produce a new rollout; archiver must inherit stage-1 rollout URI & workspace
            receipt = {
                "decision": "pass",
                "outputs": {"qc_report": {"uri": f"{obs_base}/qc_report.json"}},
            }
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}-s{ctx.stage_index}",
            sandbox_released=True,
            sandbox_released_at=now,
            status="pass",
            verdict="pass",
            obs_uri=obs_base + "/",
            traj_uuid=ctx.traj_uuid,
            receipt=receipt,
        )

    chain_scheduler.set_stage_runner(_mixed_format_runner)
    target_uri = "obs://test-chain-bucket/archive/team295_mixed_formats"
    resp = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "team295-mixed-jsonl-json",
            "stages": _two_stage_spec(),
            "case_ids": ["c_jsonl_1", "c_jsonl_multi", "c_legacy_json"],
            "archive_config": {
                "enabled": True,
                "mode": "manual",
                "target_obs_path": target_uri,
                "upload_to_obs": False,
            },
            "auto_start": True,
        },
    )
    assert resp.status_code == 200, resp.text
    bid = resp.json()["id"]
    _wait_batch_status(client, op_h, bid)

    arch_resp = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={})
    assert arch_resp.status_code == 200, arch_resp.text
    data = arch_resp.json()
    assert data["status"] == "completed"
    assert data["eligible_count"] == 3
    assert data["added_count"] == 3
    # 1 + 2 + 1 = 4 training trajectory lines
    assert data["run_jsonl_lines"] == 4
    assert data["archive_jsonl_lines"] == 4
    assert data["trajectory_lines"] == 4
    assert data["run_jsonl_obs_uri"] == f"{target_uri}/runs/{bid}/{bid}.jsonl"
    assert data["archive_jsonl_obs_uri"] == f"{target_uri}/archive.jsonl"

    run_jsonl_path = Path(data["artifacts"]["run_jsonl_local_path"])
    archive_jsonl_path = Path(data["artifacts"]["archive_jsonl_local_path"])
    uuid_map_jsonl_path = Path(data["artifacts"]["uuid_map_jsonl_local_path"])
    manifest_path = Path(data["artifacts"]["batch_manifest_local_path"])
    index_path = Path(data["artifacts"]["archive_index_local_path"])

    assert run_jsonl_path.is_file()
    assert archive_jsonl_path.is_file()
    exact_bytes = run_jsonl_path.stat().st_size
    assert exact_bytes > 0
    assert data["run_jsonl_bytes"] == exact_bytes
    assert data["archive_jsonl_bytes"] == exact_bytes
    assert data["trajectory_bytes"] == exact_bytes

    # Inspect uuid_map entries: zero null trajectory_obs_uri, zero mis-joined /attempt-001/workspace
    umap_rows = [json.loads(ln) for ln in uuid_map_jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(umap_rows) == 3
    umap_by_case = {r["case_id"]: r for r in umap_rows}
    assert umap_by_case["c_jsonl_1"]["trajectory_obs_uri"].endswith("/stage-1-produce/attempt-001/rollout/verified_trajectory.jsonl")
    assert umap_by_case["c_jsonl_1"]["raw_trajectory_obs_uri"].endswith("/stage-1-produce/attempt-001/rollout/trajectory.json")
    assert umap_by_case["c_jsonl_1"]["workspace_obs"].endswith("/stage-1-produce/attempt-001/rollout/workspace")
    assert umap_by_case["c_jsonl_1"]["qc_pipeline_summary"]["step_mask"] == "pass"
    assert umap_by_case["c_jsonl_multi"]["trajectory_obs_uri"].endswith("/stage-1-produce/attempt-001/rollout/verified_trajectory.jsonl")
    assert umap_by_case["c_jsonl_multi"]["trajectory_record_count"] == 2
    assert umap_by_case["c_legacy_json"]["trajectory_obs_uri"].endswith("/stage-1-produce/attempt-001/rollout/trajectory.json")
    assert umap_by_case["c_legacy_json"]["workspace_obs"].endswith("/stage-1-produce/attempt-001/rollout/workspace")

    # Inspect merged training .jsonl: preserves all fields & aligns traj_uuid 1:1 with uuid_map
    traj_rows = [json.loads(ln) for ln in archive_jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(traj_rows) == 4
    assert [r["traj_uuid"] for r in traj_rows] == [
        umap_by_case["c_jsonl_1"]["traj_uuid"],
        umap_by_case["c_jsonl_multi"]["traj_uuid"],
        umap_by_case["c_jsonl_multi"]["traj_uuid"],
        umap_by_case["c_legacy_json"]["traj_uuid"],
    ]
    # c_jsonl_1 preserves original messages, weight, step_mask, tools, custom_tag, and original unique_info.uuid
    r0 = traj_rows[0]
    assert r0["messages"][1]["weight"] == 1.0
    assert r0["step_mask"] == [1]
    assert r0["tools"] == [{"name": "Write"}]
    assert r0["custom_tag"] == "team296-verified"
    assert r0["meta_info"]["unique_info"]["uuid"] == "orig-pgml-uuid-1"
    assert r0["meta_info"]["unique_info"]["traj_uuid"] == umap_by_case["c_jsonl_1"]["traj_uuid"]
    # c_jsonl_multi keeps both segments in order
    assert traj_rows[1]["part"] == 1 and traj_rows[1]["meta_info"]["unique_info"]["segment_index"] == 0
    assert traj_rows[2]["part"] == 2 and traj_rows[2]["meta_info"]["unique_info"]["segment_index"] == 1
    # c_legacy_json keeps legacy fields intact
    assert traj_rows[3]["evaluations"] == [{"inclination": "accept"}]
    assert traj_rows[3]["meta_info"]["unique_info"]["traj_uuid"] == umap_by_case["c_legacy_json"]["traj_uuid"]

    # Verify manifest, archive_index, GET /archive, and SQLite chain_archive_runs audit all agree
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["run_jsonl_uri"] == f"{target_uri}/runs/{bid}/{bid}.jsonl"
    assert manifest["archive_jsonl_uri"] == f"{target_uri}/archive.jsonl"
    assert manifest["run_jsonl_lines"] == 4
    assert manifest["run_jsonl_bytes"] == exact_bytes

    idx_doc = json.loads(index_path.read_text(encoding="utf-8"))
    assert idx_doc["files"]["archive_jsonl"] == f"{target_uri}/archive.jsonl"
    assert idx_doc["trajectory_lines"] == 4
    assert idx_doc["trajectory_bytes"] == exact_bytes
    assert idx_doc["runs"][bid]["run_jsonl_uri"] == f"{target_uri}/runs/{bid}/{bid}.jsonl"
    assert idx_doc["runs"][bid]["run_jsonl_lines"] == 4
    assert idx_doc["runs"][bid]["run_jsonl_bytes"] == exact_bytes

    get_arch = client.get(f"/api/chains/{bid}/archive", headers=op_h).json()
    assert get_arch["run_jsonl_obs_uri"] == f"{target_uri}/runs/{bid}/{bid}.jsonl"
    assert get_arch["archive_jsonl_obs_uri"] == f"{target_uri}/archive.jsonl"
    assert get_arch["run_jsonl_lines"] == 4
    assert get_arch["run_jsonl_bytes"] == exact_bytes
    assert get_arch["last_run"]["run_jsonl_lines"] == 4
    assert get_arch["last_run"]["run_jsonl_bytes"] == exact_bytes
    assert get_arch["last_run"]["archive_jsonl_obs_uri"] == f"{target_uri}/archive.jsonl"


def test_auto_streaming_and_rerun_replace_keeps_archive_jsonl_and_uuid_map_strictly_synced(archive_env):
    """Verify multi-batch + auto_streaming (micro-batch + flush) + higher-attempt rerun replaces old .jsonl & uuid_map rows."""
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")
    shared_target = "obs://test-chain-bucket/archive/team295_sync_replace"

    async def _versioned_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        now = chain_archive._utc_now()
        obs_base = ctx.stage_obs_uri.rstrip("/")
        if ctx.stage_index == 0:
            _write_local_stage_trajectory(
                ctx.batch_id, ctx.case_id, ctx.node_id, ctx.attempt,
                rel_path="rollout/verified_trajectory.jsonl",
                payload=[{
                    "case_id": ctx.case_id,
                    "attempt_marker": f"{ctx.batch_id}:{ctx.case_id}:a{ctx.attempt}",
                    "messages": [
                        {"role": "user", "content": f"prompt {ctx.case_id}"},
                        {"role": "assistant", "content": f"answer v{ctx.attempt}", "weight": 1.0},
                    ],
                    "step_mask": [1],
                }],
            )
            receipt = {
                "decision": "pass",
                "outputs": {
                    "verified_trajectory_obs_uri": f"{obs_base}/rollout/verified_trajectory.jsonl",
                    "rollout": {
                        "uri": f"{obs_base}/rollout/trajectory.json",
                        "verified_uri": f"{obs_base}/rollout/verified_trajectory.jsonl",
                        "workspace_uri": f"{obs_base}/rollout/workspace/",
                    },
                },
            }
        else:
            receipt = {"decision": "pass", "outputs": {}}
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}-s{ctx.stage_index}-a{ctx.attempt}",
            sandbox_released=True,
            sandbox_released_at=now,
            status="pass",
            verdict="pass",
            obs_uri=obs_base + "/",
            traj_uuid=ctx.traj_uuid,
            receipt=receipt,
        )

    chain_scheduler.set_stage_runner(_versioned_runner)

    # Batch A (manual) archives 1 case into shared_target
    ra = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "batch-a",
            "stages": _two_stage_spec(),
            "case_ids": ["a1"],
            "archive_config": {"enabled": True, "mode": "manual", "target_obs_path": shared_target, "upload_to_obs": False},
            "auto_start": True,
        },
    )
    bid_a = ra.json()["id"]
    _wait_batch_status(client, op_h, bid_a)
    arch_a = client.post(f"/api/chains/{bid_a}/archive", headers=op_h, json={}).json()
    assert arch_a["status"] == "completed"
    assert arch_a["archive_jsonl_lines"] == 1

    # Batch B (auto_streaming, micro_batch_size=2, 3 cases -> micro-batch + terminal flush) shares shared_target
    rb = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "batch-b-streaming",
            "stages": _two_stage_spec(),
            "case_ids": ["b1", "b2", "b3"],
            "archive_config": {
                "enabled": True,
                "mode": "auto_streaming",
                "target_obs_path": shared_target,
                "micro_batch_size": 2,
                "upload_to_obs": False,
            },
            "auto_start": True,
        },
    )
    bid_b = rb.json()["id"]
    _wait_batch_status(client, op_h, bid_b)

    st_b1 = client.get(f"/api/chains/{bid_b}/archive", headers=op_h).json()
    assert st_b1["status"] == "completed"
    assert st_b1["run_jsonl_lines"] == 3
    assert st_b1["archive_jsonl_lines"] == 4  # a1 + b1 + b2 + b3

    archive_jsonl = Path(st_b1["artifacts"]["archive_jsonl_local_path"])
    archive_umap = Path(st_b1["artifacts"]["uuid_map_jsonl_local_path"])
    run_b_jsonl = Path(st_b1["artifacts"]["run_jsonl_local_path"])

    def _read_lines(p: Path) -> list[dict]:
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    um1 = _read_lines(archive_umap)
    tj1 = _read_lines(archive_jsonl)
    assert len(um1) == 4 and len(tj1) == 4
    assert [x["traj_uuid"] for x in um1] == [x["traj_uuid"] for x in tj1]
    b2_old_uuid = next(x["traj_uuid"] for x in um1 if x["case_id"] == "b2")
    b2_idx_before = next(i for i, x in enumerate(um1) if x["case_id"] == "b2")

    # Targeted rerun on b2 -> attempt 2 replaces old attempt 1 in BOTH archive.jsonl and archive.uuid_map.jsonl in place!
    rr = client.post(
        f"/api/chains/{bid_b}/rerun",
        headers=op_h,
        json={"case_ids": ["b2"], "stage_index": 0, "continue_downstream": True},
    )
    assert rr.status_code == 200
    _wait_batch_status(client, op_h, bid_b)

    um2 = _read_lines(archive_umap)
    tj2 = _read_lines(archive_jsonl)
    rb_tj2 = _read_lines(run_b_jsonl)
    assert len(um2) == 4 and len(tj2) == 4 and len(rb_tj2) == 3
    # Order & keys remain strictly identical between archive.jsonl and archive.uuid_map.jsonl
    assert [x["traj_uuid"] for x in um2] == [x["traj_uuid"] for x in tj2]
    assert um2[b2_idx_before]["case_id"] == "b2"
    assert um2[b2_idx_before]["attempt"] == 2
    assert um2[b2_idx_before]["traj_uuid"] != b2_old_uuid
    assert tj2[b2_idx_before]["attempt_marker"] == f"{bid_b}:b2:a2"
    assert tj2[b2_idx_before]["messages"][1]["content"] == "answer v2"
    # Old attempt-1 row is completely gone; batch A's row is untouched
    assert all(x["traj_uuid"] != b2_old_uuid for x in tj2)
    assert any(x["attempt_marker"] == f"{bid_a}:a1:a1" for x in tj2)


def test_obs_download_fallback_when_local_mirror_missing_and_obsutil_secret_scrub(archive_env, monkeypatch, tmp_path):
    """When local obs_mirror lacks trajectory, pull securely via obsutil (0600 config, zero argv secrets) and scrub errors."""
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")

    async def _remote_only_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        now = chain_archive._utc_now()
        obs_base = ctx.stage_obs_uri.rstrip("/")
        # Deliberately do NOT write local mirror trajectory -> forces OBS download path
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}-s{ctx.stage_index}",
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
                    "rollout": {
                        "uri": f"{obs_base}/rollout/trajectory.json",
                        "verified_uri": f"{obs_base}/rollout/verified_trajectory.jsonl",
                        "workspace_uri": f"{obs_base}/rollout/workspace/",
                    },
                },
            } if ctx.stage_index == 0 else {"decision": "pass", "outputs": {}},
        )

    chain_scheduler.set_stage_runner(_remote_only_runner)
    resp = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "obs-pull-fallback",
            "stages": _two_stage_spec(),
            "case_ids": ["c_remote"],
            "archive_config": {
                "enabled": True,
                "mode": "manual",
                "target_obs_path": "obs://test-chain-bucket/archive/obs_pull_test",
                "upload_to_obs": False,
            },
            "auto_start": True,
        },
    )
    bid = resp.json()["id"]
    _wait_batch_status(client, op_h, bid)

    fake_bin = tmp_path / "fake_obsutil_dl"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setattr(config_mod.settings, "OBSUTIL_PATH", str(fake_bin))
    monkeypatch.setenv("OBS_ACCESS_KEY_ID", "DL_SECRET_AK_7777")
    monkeypatch.setenv("OBS_SECRET_ACCESS_KEY", "DL_SECRET_SK_6666")
    monkeypatch.setenv("OBS_ENDPOINT", "https://obs.mock.local")

    dl_cmds: list[list[str]] = []

    class _FakeProc:
        def __init__(self, rc: int, stderr: str = ""):
            self.returncode = rc
            self.stdout = ""
            self.stderr = stderr

    # 1. Failing obsutil download must scrub AK/SK and fail closed with ARCHIVE_OBS_DOWNLOAD_FAILED
    def _subproc_dl_fail(cmd, **kwargs):
        dl_cmds.append(list(cmd))
        return _FakeProc(1, stderr="obs cp failed with DL_SECRET_AK_7777 and DL_SECRET_SK_6666")

    monkeypatch.setattr(chain_archive.subprocess, "run", _subproc_dl_fail)
    fail_res = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert fail_res["status"] == "failed"
    assert fail_res["error_code"] == "ARCHIVE_OBS_DOWNLOAD_FAILED"
    assert "DL_SECRET_AK_7777" not in fail_res["error_message"]
    assert "DL_SECRET_SK_6666" not in fail_res["error_message"]
    assert "[REDACTED]" in fail_res["error_message"]
    assert not Path(fail_res["artifacts"]["archive_jsonl_local_path"]).exists()
    assert len(dl_cmds) == 1
    assert "DL_SECRET_AK_7777" not in " ".join(dl_cmds[0])
    assert "DL_SECRET_SK_6666" not in " ".join(dl_cmds[0])
    assert any(arg.startswith("-config=") for arg in dl_cmds[0])

    # 2. Succeeding obsutil download materializes trajectory to temp file and completes archive cleanly
    def _subproc_dl_ok(cmd, **kwargs):
        dl_cmds.append(list(cmd))
        dest_file = Path(cmd[3])
        dest_file.write_text(
            json.dumps({
                "messages": [{"role": "user", "content": "from obs"}, {"role": "assistant", "content": "ok", "weight": 1.0}],
                "step_mask": [1],
                "source": "obs_downloaded",
            }) + "\n",
            encoding="utf-8",
        )
        return _FakeProc(0)

    monkeypatch.setattr(chain_archive.subprocess, "run", _subproc_dl_ok)
    ok_res = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={"retry_failed": True}).json()
    assert ok_res["status"] == "completed"
    assert ok_res["run_jsonl_lines"] == 1
    rows = [json.loads(ln) for ln in Path(ok_res["artifacts"]["archive_jsonl_local_path"]).read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) == 1 and rows[0]["source"] == "obs_downloaded"


def test_fail_closed_on_missing_corrupt_or_traversal_trajectory_and_retry_recovery(archive_env):
    """Fail-Closed on missing/corrupt/empty/traversal trajectory without producing partial .jsonl; recover on retry."""
    client = archive_env["client"]
    op_h = archive_env["auth"]("operator")

    # 1. Missing trajectory + OBS disabled -> Fail-Closed ARCHIVE_TRAJECTORY_NOT_FOUND
    async def _missing_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        obs_base = ctx.stage_obs_uri.rstrip("/")
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}",
            sandbox_released=True,
            sandbox_released_at=chain_archive._utc_now(),
            status="pass",
            verdict="pass",
            obs_uri=obs_base + "/",
            traj_uuid=ctx.traj_uuid,
            receipt={
                "decision": "pass",
                "outputs": {
                    "rollout": {
                        "verified_uri": f"{obs_base}/rollout/verified_trajectory.jsonl",
                        "workspace_uri": f"{obs_base}/rollout/workspace/",
                    }
                },
            } if ctx.stage_index == 0 else {"decision": "pass", "outputs": {}},
        )

    chain_scheduler.set_stage_runner(_missing_runner)
    resp = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "fail-closed-traj",
            "stages": _two_stage_spec(),
            "case_ids": ["c1"],
            "archive_config": {
                "enabled": True,
                "mode": "manual",
                "target_obs_path": "obs://test-chain-bucket/archive/fail_closed_test",
                "upload_to_obs": False,
            },
            "auto_start": True,
        },
    )
    bid = resp.json()["id"]
    _wait_batch_status(client, op_h, bid)

    r_miss = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert r_miss["status"] == "failed"
    assert r_miss["error_code"] in {"ARCHIVE_TRAJECTORY_NOT_FOUND", "ARCHIVE_OBS_DOWNLOAD_FAILED"}
    assert not Path(r_miss["artifacts"]["archive_jsonl_local_path"]).exists()
    assert not Path(r_miss["artifacts"]["run_jsonl_local_path"]).exists()

    # 2. Corrupt JSONL on local mirror -> Fail-Closed ARCHIVE_TRAJECTORY_CORRUPT
    mirror_root = chain_executor.chain_local_mirror_root(bid)
    traj_file = mirror_root / "tasks" / "c1" / "stage-1-produce" / "attempt-001" / "rollout" / "verified_trajectory.jsonl"
    traj_file.parent.mkdir(parents=True, exist_ok=True)
    traj_file.write_text("{broken json line\n", encoding="utf-8")

    r_corrupt = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert r_corrupt["status"] == "failed"
    assert r_corrupt["error_code"] == "ARCHIVE_TRAJECTORY_CORRUPT"
    assert not Path(r_corrupt["artifacts"]["archive_jsonl_local_path"]).exists()

    # 3. Empty file -> Fail-Closed ARCHIVE_TRAJECTORY_EMPTY
    traj_file.write_text("   \n\n", encoding="utf-8")
    r_empty = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={}).json()
    assert r_empty["status"] == "failed"
    assert r_empty["error_code"] == "ARCHIVE_TRAJECTORY_EMPTY"

    # 4. Repair file and retry -> succeeds cleanly
    traj_file.write_text(
        json.dumps({"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "fixed", "weight": 1.0}]}) + "\n",
        encoding="utf-8",
    )
    r_ok = client.post(f"/api/chains/{bid}/archive", headers=op_h, json={"retry_failed": True}).json()
    assert r_ok["status"] == "completed"
    assert r_ok["run_jsonl_lines"] == 1
    assert Path(r_ok["artifacts"]["archive_jsonl_local_path"]).is_file()

    # 5. Path traversal trajectory_obs_uri in receipt -> Fail-Closed ARCHIVE_TRAJECTORY_URI_INVALID
    async def _traversal_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        obs_base = ctx.stage_obs_uri.rstrip("/")
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}",
            sandbox_released=True,
            sandbox_released_at=chain_archive._utc_now(),
            status="pass",
            verdict="pass",
            obs_uri=obs_base + "/",
            traj_uuid=ctx.traj_uuid,
            receipt={
                "decision": "pass",
                "outputs": {
                    "verified_trajectory_obs_uri": "obs://test-chain-bucket/runs/../etc/passwd.jsonl",
                    "workspace_obs_uri": f"{obs_base}/rollout/workspace",
                },
            } if ctx.stage_index == 0 else {"decision": "pass", "outputs": {}},
        )

    chain_scheduler.set_stage_runner(_traversal_runner)
    resp2 = client.post(
        "/api/chains",
        headers=op_h,
        json={
            "name": "traversal-traj-uri",
            "stages": _two_stage_spec(),
            "case_ids": ["c_bad"],
            "archive_config": {
                "enabled": True,
                "mode": "manual",
                "target_obs_path": "obs://test-chain-bucket/archive/traversal_guard_test",
                "upload_to_obs": False,
            },
            "auto_start": True,
        },
    )
    bid2 = resp2.json()["id"]
    _wait_batch_status(client, op_h, bid2)

    r_trav = client.post(f"/api/chains/{bid2}/archive", headers=op_h, json={}).json()
    assert r_trav["status"] == "failed"
    assert r_trav["error_code"] == "ARCHIVE_TRAJECTORY_URI_INVALID"
    assert not Path(r_trav["artifacts"]["archive_jsonl_local_path"]).exists()
