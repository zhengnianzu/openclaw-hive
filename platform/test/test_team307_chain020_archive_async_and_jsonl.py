# -*- coding: utf-8 -*-
"""TEAM-307 (Chain-20261223-020): Regression tests for async archiving, live progress,
concurrency lock, JSONL Unicode line-separator safety, obsutil -u -f, and accurate failure counts.

Covers:
1. Exact reproduction of Chain-20261223-020 line-71 failure:
   - Source trajectories containing legal Unicode line separators (``U+2028``, ``U+2029``,
     ``U+0085``) are escaped cleanly on write so downstream ``splitlines()`` consumers never fail.
   - Pre-existing legacy ``archive.jsonl`` files on disk containing raw unescaped UTF-8
     ``U+2028`` / ``U+0085`` are parsed strictly by ``\\n`` without false corruption errors,
     merged incrementally, and self-healed on rewrite.
2. Genuine corrupted ``archive.jsonl`` Fail-Closed protection & accurate ``failed_count``:
   - Never overwrites or drops existing valid trajectories when a line is truly truncated.
   - Sets ``failed_count`` to the actual pending unarchived count (e.g., 1 when 2/3 are already
     archived) instead of inflating to total ``eligible_count`` (3).
3. Async background archiving (``async_mode=True``) + live progress reporting:
   - ``POST /api/chains/{id}/archive`` returns immediately (<1s) with ``status='running'``
     and live ``progress`` metadata instead of blocking until Axios 30s timeout.
   - ``GET /api/chains/{id}/archive`` and ``GET /api/chains/{id}`` expose real-time phase,
     percentage, processed case count, and per-file upload progress.
4. Anti-reentrancy / concurrency lock:
   - Duplicate async request on the same normalized target idempotently attaches
     (``already_running=True``, identical ``archive_run_id``, zero duplicate DB rows).
   - Concurrent async request targeting a DIFFERENT path on the same batch returns HTTP 409.
   - Concurrent sync request on the same active batch returns HTTP 409.
5. ``obsutil cp`` upload/download commands strictly include ``-u`` and ``-f`` (zero argv secrets):
   - ``chain_archive._default_obs_uploader`` (all 7 archive files + per-file progress + custom timeout)
   - ``chain_archive._default_obs_downloader``
   - ``chain_obs_uploader.upload_stage_artifacts_to_obs`` (stage dir ``-r -u -f`` & ``case_index.json`` ``-u -f``)
6. Pre-upload integrity validation and startup ``recover_orphan_archive_runs()``.
"""

from __future__ import annotations

import asyncio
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
from api.services import chain_archive  # noqa: E402
from api.services import chain_executor  # noqa: E402
from api.services import chain_obs_uploader  # noqa: E402
from api.services import chain_scheduler  # noqa: E402


@pytest.fixture()
def chain020_env(tmp_path: Path, monkeypatch):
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
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-307-chain020-secret-key-0123456789")
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    for _env_key in (
        "HIVE_CHAIN_ARCHIVE_LOCAL_ROOT",
        "HIVE_CHAIN_ARCHIVE_OBS_DISABLE",
        "QC_ARCHIVE_OBS_DISABLE",
        "QC_STAGING",
        "CHAIN_ARCHIVE_OBS_UPLOAD_TIMEOUT",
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
            ("op1", security.get_password_hash("pass1234"), "operator"),
        )

    app = FastAPI()
    app.include_router(chains_router.router)
    client = TestClient(app)
    token = security.create_access_token({"sub": "op1"})
    headers = {"Authorization": f"Bearer {token}"}

    yield {
        "client": client,
        "headers": headers,
        "tmp_path": tmp_path,
    }
    chain_archive.wait_for_all_archive_tasks(timeout=5.0)
    chain_scheduler.wait_for_all_drivers(timeout=5.0)
    chain_scheduler.set_stage_runner(None)
    chain_archive.set_obs_uploader(None)
    chain_archive.set_obs_downloader(None)


def _write_case_traj(
    batch_id: str,
    case_id: str,
    node_id: str,
    *,
    content: str,
    attempt: int = 1,
    raw_unescaped: bool = False,
) -> Path:
    mirror_root = chain_executor.chain_local_mirror_root(batch_id)
    dest = mirror_root / "tasks" / case_id / node_id / f"attempt-{attempt:03d}" / "rollout" / "verified_trajectory.jsonl"
    dest.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "case_id": case_id,
        "attempt": attempt,
        "messages": [
            {"role": "user", "content": f"task {case_id}"},
            {"role": "assistant", "content": content, "weight": 1.0},
        ],
        "step_mask": [1],
        "meta_info": {"unique_info": {"uuid": f"u-{case_id}-a{attempt}"}},
    }
    line = json.dumps(rec, ensure_ascii=not raw_unescaped)
    dest.write_text(line + "\n", encoding="utf-8")
    return dest


def _create_completed_batch(
    client: TestClient,
    headers: dict[str, str],
    *,
    name: str,
    case_contents: dict[str, tuple[str, bool]],
    target_obs_path: str,
    upload_to_obs: bool = False,
) -> str:
    async def _runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
        text, raw_flag = case_contents[ctx.case_id]
        _write_case_traj(ctx.batch_id, ctx.case_id, ctx.node_id, content=text, attempt=ctx.attempt, raw_unescaped=raw_flag)
        return chain_executor.StageExecutionResult(
            sandbox_id=f"sbx-{ctx.case_id}",
            sandbox_released=True,
            sandbox_released_at="2026-12-23T17:55:00+00:00",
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

    chain_scheduler.set_stage_runner(_runner)
    resp = client.post(
        "/api/chains",
        headers=headers,
        json={
            "name": name,
            "obs_root": f"obs://test-chain-bucket/chains/{name}",
            "stages": [
                {
                    "node_id": "stage-1-produce",
                    "name": "生产+质检",
                    "execution_mode": "produce_and_verify",
                    "harness_type": "claude-code",
                    "max_concurrency": 4,
                }
            ],
            "case_ids": list(case_contents.keys()),
            "archive_config": {
                "enabled": False,
                "mode": "manual",
                "target_obs_path": target_obs_path,
                "upload_to_obs": upload_to_obs,
            },
            "auto_start": True,
        },
    )
    assert resp.status_code == 200, resp.text
    bid = resp.json()["id"]
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if client.get(f"/api/chains/{bid}", headers=headers).json()["status"] == "completed":
            break
        time.sleep(0.05)
    assert client.get(f"/api/chains/{bid}", headers=headers).json()["status"] == "completed"
    return bid


def test_unicode_line_separators_escaped_and_legacy_archive_self_heals(chain020_env):
    """Exact Chain-20261223-020 repro: U+2028/U+2029/U+0085 never break JSONL parsing or repeat archiving."""
    client = chain020_env["client"]
    headers = chain020_env["headers"]

    f1_text = "Download the Official F1 AppYour ultimate companion into\u2028the world of Formula 1\u2029next\u0085line"
    target = "obs://test-chain-bucket/archive/chain020-unicode-safe"

    bid = _create_completed_batch(
        client,
        headers,
        name="chain020-unicode",
        case_contents={
            "lite_app_1201_129_q1": (f1_text, True),  # raw unescaped U+2028/U+2029/U+0085 in source .jsonl
            "lite_app_1201_190_q1": ("segment\u0085with\u0085nel", False),  # escaped in source .jsonl
        },
        target_obs_path=target,
        upload_to_obs=False,
    )

    # 1. First archive writes archive.jsonl with U+2028/U+2029/U+0085 escaped
    r1 = client.post(f"/api/chains/{bid}/archive", headers=headers, json={"case_ids": ["lite_app_1201_129_q1"]})
    assert r1.status_code == 200, r1.text
    b1 = r1.json()
    assert b1["status"] == "completed", b1
    assert b1["added_count"] == 1

    arch_path = Path(b1["artifacts"]["archive_jsonl_local_path"])
    raw_written = arch_path.read_text(encoding="utf-8")
    assert "\u2028" not in raw_written
    assert "\u2029" not in raw_written
    assert "\u0085" not in raw_written
    # Even naive str.splitlines() sees exact 1 valid JSON line
    assert len(raw_written.splitlines()) == 1
    parsed1 = json.loads(raw_written.splitlines()[0])
    assert parsed1["messages"][1]["content"] == f1_text

    # 2. Simulate pre-fix hive-1219 archive.jsonl on disk containing RAW unescaped U+2028 & U+0085
    legacy_raw_line = json.dumps(parsed1, ensure_ascii=False) + "\n"
    assert "\u2028" in legacy_raw_line
    assert len(legacy_raw_line.splitlines()) > 1  # old str.splitlines() would crash here!
    arch_path.write_text(legacy_raw_line, encoding="utf-8")

    # 3. Second incremental archive MUST read legacy raw U+2028 file cleanly, append case 2, and self-heal
    r2 = client.post(f"/api/chains/{bid}/archive", headers=headers, json={})
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["status"] == "completed", b2
    assert b2["added_count"] == 1
    assert b2["skipped_duplicates"] == 1
    assert b2["archive_jsonl_lines"] == 2

    healed_text = arch_path.read_text(encoding="utf-8")
    assert "\u2028" not in healed_text
    assert "\u2029" not in healed_text
    assert "\u0085" not in healed_text
    rows = [json.loads(ln) for ln in healed_text.splitlines() if ln.strip()]
    assert len(rows) == 2
    assert rows[0]["messages"][1]["content"] == f1_text
    assert rows[1]["messages"][1]["content"] == "segment\u0085with\u0085nel"


def test_corrupt_archive_jsonl_fails_closed_with_accurate_pending_failed_count(chain020_env):
    """When 2/3 cases are already archived and archive.jsonl is genuinely truncated, failed_count == 1 (not 3)."""
    client = chain020_env["client"]
    headers = chain020_env["headers"]
    target = "obs://test-chain-bucket/archive/corrupt-count-check"

    bid = _create_completed_batch(
        client,
        headers,
        name="corrupt-count",
        case_contents={
            "c1": ("ok 1", False),
            "c2": ("ok 2", False),
            "c3": ("ok 3", False),
        },
        target_obs_path=target,
        upload_to_obs=False,
    )

    # Archive c1 & c2 first -> archived=2, pending=1
    r1 = client.post(f"/api/chains/{bid}/archive", headers=headers, json={"case_ids": ["c1", "c2"]})
    assert r1.status_code == 200 and r1.json()["status"] == "completed"
    arch_path = Path(r1.json()["artifacts"]["archive_jsonl_local_path"])
    original_lines = arch_path.read_text(encoding="utf-8")

    # Simulate genuinely truncated JSON line on disk
    corrupted = original_lines + '{"case_id": "broken", "messages": "unterminated'
    arch_path.write_text(corrupted, encoding="utf-8")

    # Full incremental trigger fails closed without overwriting archive.jsonl and reports failed_count == 1
    r_fail = client.post(f"/api/chains/{bid}/archive", headers=headers, json={})
    assert r_fail.status_code == 200
    body = r_fail.json()
    assert body["status"] == "failed"
    assert body["error_code"] == "ARCHIVE_EXISTING_JSONL_CORRUPT"
    assert "保护已有有效轨迹" in body["error_message"]
    assert body["eligible_count"] == 3
    assert body["archive"]["archived_count"] == 2
    assert body["archive"]["pending_count"] == 1
    assert body["failed_count"] == 1
    assert body["archive"]["failed_count"] == 1
    # Existing file untouched
    assert arch_path.read_text(encoding="utf-8") == corrupted


def test_async_archive_progress_and_concurrency_idempotency_guard(chain020_env):
    """async_mode=True returns immediately, streams live progress, idempotently attaches same target, and 409s conflicts."""
    client = chain020_env["client"]
    headers = chain020_env["headers"]
    target_a = "obs://test-chain-bucket/archive/async-target-a"
    target_b = "obs://test-chain-bucket/archive/async-target-b"

    bid = _create_completed_batch(
        client,
        headers,
        name="async-progress-batch",
        case_contents={
            "c1": ("alpha", False),
            "c2": ("beta", False),
        },
        target_obs_path=target_a,
        upload_to_obs=True,
    )

    upload_entered = threading.Event()
    release_upload = threading.Event()

    def _gated_uploader(file_pairs, target_obs_path):
        upload_entered.set()
        assert release_upload.wait(timeout=8.0), "timed out waiting for release_upload"
        return {"uploaded": True, "status": "uploaded", "files": [u for _, u in file_pairs]}

    chain_archive.set_obs_uploader(_gated_uploader)

    t0 = time.monotonic()
    r_start = client.post(
        f"/api/chains/{bid}/archive",
        headers=headers,
        json={"target_obs_path": target_a, "async_mode": True},
    )
    elapsed = time.monotonic() - t0
    assert r_start.status_code == 200, r_start.text
    assert elapsed < 2.0, f"async trigger blocked unexpectedly ({elapsed:.2f}s)"
    sbody = r_start.json()
    assert sbody["status"] == "running"
    assert sbody["accepted"] is True
    assert sbody["async_mode"] is True
    assert sbody["already_running"] is False
    run_id = sbody["archive_run_id"]
    assert run_id

    assert upload_entered.wait(timeout=5.0), "background archive should reach uploading_obs phase"

    # Poll GET /archive & GET /chains/{id} while upload is in-flight -> live progress visible
    st = client.get(f"/api/chains/{bid}/archive", headers=headers).json()
    assert st["status"] == "running"
    assert st["is_running"] is True
    assert st["active_run_id"] == run_id
    assert st["progress"]["phase"] == "uploading_obs"
    assert 80 <= st["progress"]["percent"] <= 95
    assert st["progress"]["processed_cases"] == 2
    assert st["progress"]["total_cases"] == 2

    batch_summary = client.get(f"/api/chains/{bid}", headers=headers).json()["archive_summary"]
    assert batch_summary["status"] == "running"
    assert batch_summary["is_running"] is True
    assert batch_summary["progress"]["phase"] == "uploading_obs"

    # Duplicate async click on SAME target (even with trailing slash) -> idempotent attach, NO duplicate run
    r_dup = client.post(
        f"/api/chains/{bid}/archive",
        headers=headers,
        json={"target_obs_path": target_a + "/", "async_mode": True},
    )
    assert r_dup.status_code == 200, r_dup.text
    dbody = r_dup.json()
    assert dbody["already_running"] is True
    assert dbody["archive_run_id"] == run_id
    assert dbody["status"] == "running"

    # Concurrent async click on DIFFERENT target for same batch -> HTTP 409 Conflict
    r_conflict_diff = client.post(
        f"/api/chains/{bid}/archive",
        headers=headers,
        json={"target_obs_path": target_b, "async_mode": True},
    )
    assert r_conflict_diff.status_code == 409

    # Concurrent sync call on same active batch -> HTTP 409 Conflict
    r_conflict_sync = client.post(
        f"/api/chains/{bid}/archive",
        headers=headers,
        json={"target_obs_path": target_a, "async_mode": False},
    )
    assert r_conflict_sync.status_code == 409

    # Release uploader -> background run finishes cleanly with 100% progress & only 1 DB row
    release_upload.set()
    deadline = time.monotonic() + 8.0
    final_st = None
    while time.monotonic() < deadline:
        final_st = client.get(f"/api/chains/{bid}/archive", headers=headers).json()
        if not final_st["is_running"]:
            break
        time.sleep(0.05)
    assert final_st is not None
    assert final_st["status"] == "completed"
    assert final_st["is_running"] is False
    assert final_st["archived_count"] == 2
    assert final_st["progress"]["percent"] == 100
    assert final_st["progress"]["phase"] == "completed"
    assert len(final_st["recent_runs"]) == 1
    assert final_st["recent_runs"][0]["id"] == run_id
    assert final_st["recent_runs"][0]["obs_uploaded"] is True


def test_obsutil_commands_enforce_u_and_f_flags_and_per_file_progress(chain020_env, monkeypatch, tmp_path):
    """Both chain_archive (upload & download) and chain_obs_uploader must pass -u and -f to obsutil cp."""
    client = chain020_env["client"]
    headers = chain020_env["headers"]
    target = "obs://test-chain-bucket/archive/obsutil-uf-check"

    bid = _create_completed_batch(
        client,
        headers,
        name="obsutil-uf-batch",
        case_contents={"c1": ("hello", False)},
        target_obs_path=target,
        upload_to_obs=True,
    )

    fake_bin = tmp_path / "fake_obsutil_uf"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    monkeypatch.setattr(config_mod.settings, "OBSUTIL_PATH", str(fake_bin))
    monkeypatch.setenv("OBS_ACCESS_KEY_ID", "TEST_UF_AK_12345")
    monkeypatch.setenv("OBS_SECRET_ACCESS_KEY", "TEST_UF_SK_67890")
    monkeypatch.setenv("OBS_ENDPOINT", "https://obs.mock.local")
    monkeypatch.setenv("CHAIN_ARCHIVE_OBS_UPLOAD_TIMEOUT", "720")

    invoked_cmds: list[tuple[list[str], int]] = []

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd, **kwargs):
        invoked_cmds.append((list(cmd), int(kwargs.get("timeout") or 0)))
        return _Proc()

    monkeypatch.setattr(chain_archive.subprocess, "run", _fake_run)
    chain_archive.set_obs_uploader(None)

    res = client.post(f"/api/chains/{bid}/archive", headers=headers, json={}).json()
    assert res["status"] == "completed", res
    assert res["obs_uploaded"] is True
    assert len(invoked_cmds) == 7
    for cmd, timeout_val in invoked_cmds:
        assert cmd[0] == str(fake_bin)
        assert cmd[1] == "cp"
        assert "-u" in cmd, f"missing -u flag in obsutil upload cmd: {cmd}"
        assert "-f" in cmd, f"missing -f flag in obsutil upload cmd: {cmd}"
        assert timeout_val == 720
        assert "TEST_UF_AK_12345" not in " ".join(cmd)
        assert "TEST_UF_SK_67890" not in " ".join(cmd)

    # Also verify chain_obs_uploader uses -u -f for stage dir and case_index.json
    stage_dir = tmp_path / "stage_up" / "attempt-001"
    stage_dir.mkdir(parents=True)
    (stage_dir / "result.json").write_text('{"decision": "pass"}\n', encoding="utf-8")
    case_idx = tmp_path / "stage_up" / "case_index.json"
    case_idx.write_text('{"final_status": "pass"}\n', encoding="utf-8")

    stage_cp_cmds: list[list[str]] = []

    async def _stage_runner(args, timeout):
        arg_list = list(args)
        if arg_list[0] == "cp":
            stage_cp_cmds.append(arg_list)
            return 0, "ok", ""
        return 0, "obs://test-chain-bucket/chains/B/tasks/c1/s1/attempt-001/result.json\n", ""

    rep = asyncio.run(
        chain_obs_uploader.upload_stage_artifacts_to_obs(
            stage_artifact_dir=stage_dir,
            stage_obs_uri="obs://test-chain-bucket/chains/B/tasks/c1/s1/attempt-001/",
            case_index_local_path=case_idx,
            case_index_obs_uri="obs://test-chain-bucket/chains/B/tasks/c1/case_index.json",
            upload_mode="required",
            runner=_stage_runner,
        )
    )
    assert rep.status == "succeeded"
    assert len(stage_cp_cmds) == 2
    assert "-r" in stage_cp_cmds[0] and "-u" in stage_cp_cmds[0] and "-f" in stage_cp_cmds[0]
    assert "-u" in stage_cp_cmds[1] and "-f" in stage_cp_cmds[1]


def test_pre_upload_validation_and_orphan_running_recovery(chain020_env, tmp_path):
    """Verify pre-upload file validation fails closed on truncation and startup recovers orphan running runs."""
    client = chain020_env["client"]
    headers = chain020_env["headers"]

    # 1. Pre-upload check catches missing trailing newline & size mismatch
    bad_jsonl = tmp_path / "trunc.jsonl"
    bad_jsonl.write_bytes(b'{"a": 1}')  # missing trailing \n
    with pytest.raises(chain_archive.ArchiveTrajectoryError) as ei:
        chain_archive._validate_local_archive_files_before_upload(
            [(bad_jsonl, "obs://test-chain-bucket/archive/x/trunc.jsonl")],
            {bad_jsonl: 8},
        )
    assert ei.value.error_code == "ARCHIVE_LOCAL_FILE_TRUNCATED"

    with pytest.raises(chain_archive.ArchiveTrajectoryError) as ei2:
        chain_archive._validate_local_archive_files_before_upload(
            [(bad_jsonl, "obs://test-chain-bucket/archive/x/trunc.jsonl")],
            {bad_jsonl: 999},
        )
    assert ei2.value.error_code == "ARCHIVE_LOCAL_FILE_SIZE_MISMATCH"

    # 2. Orphan 'running' archive run left after restart is recovered to 'failed'
    bid = _create_completed_batch(
        client,
        headers,
        name="orphan-archive-recover",
        case_contents={"c1": ("ok", False)},
        target_obs_path="obs://test-chain-bucket/archive/orphan-recover",
        upload_to_obs=False,
    )
    with db.get_connection() as conn:
        conn.execute(
            """INSERT INTO chain_archive_runs
               (id, batch_id, trigger_source, mode, target_obs_path, normalized_target_key,
                target_source, status, started_at)
               VALUES ('arch-orphan-01', ?, 'manual', 'incremental',
                       'obs://test-chain-bucket/archive/orphan-recover',
                       'obs://test-chain-bucket/archive/orphan-recover',
                       'batch_config', 'running', '2026-12-23T17:00:00+00:00')""",
            (bid,),
        )
    recovered = chain_archive.recover_orphan_archive_runs()
    assert recovered == 1

    st = client.get(f"/api/chains/{bid}/archive", headers=headers).json()
    assert st["is_running"] is False
    assert st["status"] == "failed"
    assert "服务重启中断" in st["last_error"]
