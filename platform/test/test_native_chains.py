# -*- coding: utf-8 -*-
"""TEAM-273: HIVE native per-case streaming multi-stage chain orchestration tests.

Covers:
- Idempotent DB migration & zero writes to task_instances (no top-level flooding)
- True per-case streaming progression (fast case enters Stage 2 before slow case exits Stage 1)
- All 3 execution modes (produce_and_verify / produce_only / verify_only) via real openclaw-task runner
- Heterogeneous stage configs (image, dual code source, model slots, TEAM-245 queue, max_concurrency)
- Immediate sandbox release before downstream enqueue
- Fail-fast short-circuit with upstream cross-cut OBS preservation (tasks/<case>/<node>/attempt-NNN/)
- Per-stage funnel statistics
- Targeted rerun by case/stage (attempt auto-increment + downstream streaming + upstream pass guard)
- Contract validations (linear-only topology, plaintext secret block, release-tag format, OBS traversal)
- Complete RBAC enforcement (unauthenticated 401 / viewer 403 / operator / admin)
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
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
from api.services import chain_executor  # noqa: E402
from api.services import chain_scheduler  # noqa: E402


@pytest.fixture()
def chain_env(tmp_path: Path, monkeypatch):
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
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-273-test-secret-key-0123456789")
    monkeypatch.setenv("CHAIN_RUNNER_MODE", "local_sandbox")
    security.invalidate_user_cache()
    chain_scheduler.set_stage_runner(None)

    db.init_db()
    # Second init_db verifies idempotent migration
    db.init_db()

    # Seed users for RBAC tests + specialty queues
    with db.get_connection() as conn:
        for uname, role in (("viewer1", "viewer"), ("operator1", "operator"), ("admin1", "admin")):
            conn.execute(
                "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
                (uname, security.get_password_hash("pass1234"), role),
            )
        conn.execute(
            """INSERT INTO task_queues (id, name, max_concurrent, specialty, specialties_json, max_concurrency, enabled, paused)
               VALUES ('q-gen', '通用队列', 4, 'general', '["general"]', 4, 1, 0)"""
        )
        conn.execute(
            """INSERT INTO task_queues (id, name, max_concurrent, specialty, specialties_json, max_concurrency, enabled, paused)
               VALUES ('q-fe', '前端专项队列', 2, 'frontend', '["frontend"]', 2, 1, 0)"""
        )
        conn.execute(
            """INSERT INTO task_queues (id, name, max_concurrent, specialty, specialties_json, max_concurrency, enabled, paused)
               VALUES ('q-paused', '暂停队列', 2, 'general', '["general"]', 2, 1, 1)"""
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


def _wait_batch_status(client: TestClient, headers: dict, batch_id: str, targets=("completed", "failed", "cancelled"), timeout=25.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/chains/{batch_id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        if data["status"] in targets:
            return data
        time.sleep(0.15)
    raise AssertionError(f"Batch {batch_id} did not reach {targets} within {timeout}s")


def _git_cmd(cwd: Path, *args: str) -> str:
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "GIT_AUTHOR_NAME": "ChainTest",
        "GIT_AUTHOR_EMAIL": "chain@test.local",
        "GIT_COMMITTER_NAME": "ChainTest",
        "GIT_COMMITTER_EMAIL": "chain@test.local",
    }
    proc = subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _write_test_rule_cli(path: Path, *, reject_keyword: str, marker: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "import argparse, json\n"
        "from pathlib import Path\n"
        "def main():\n"
        "    ap = argparse.ArgumentParser()\n"
        "    ap.add_argument('-i', required=True)\n"
        "    ap.add_argument('-o', required=True)\n"
        "    ap.add_argument('--checks', default='all')\n"
        "    ap.add_argument('--keep-empty-output', action='store_true')\n"
        "    ap.add_argument('--summary-output', required=True)\n"
        "    ap.add_argument('--rejected-output', required=True)\n"
        "    ap.add_argument('--workers', type=int, default=1)\n"
        "    args = ap.parse_args()\n"
        "    in_p = Path(args.i)\n"
        "    out_d = Path(args.o)\n"
        "    (out_d / 'passed').mkdir(parents=True, exist_ok=True)\n"
        "    (out_d / 'failed').mkdir(parents=True, exist_ok=True)\n"
        "    lines = [l for l in in_p.read_text(encoding='utf-8').splitlines() if l.strip()]\n"
        "    passed, rejected, rmap = [], [], {}\n"
        f"    kw = {reject_keyword!r}\n"
        "    for idx, line in enumerate(lines, 1):\n"
        "        obj = json.loads(line)\n"
        "        if kw and kw in line:\n"
        "            reason = f'tag_rule_hit:{kw}'\n"
        "            rmap[reason] = rmap.get(reason, 0) + 1\n"
        "            rejected.append({'line_no': idx, 'reject_reasons': [reason], 'record': obj})\n"
        "        else:\n"
        "            passed.append(line)\n"
        "    (out_d / 'passed' / in_p.name).write_text('\\n'.join(passed) + ('\\n' if passed else ''), encoding='utf-8')\n"
        "    (out_d / 'failed' / in_p.name).write_text('\\n'.join(json.dumps(r['record']) for r in rejected) + ('\\n' if rejected else ''), encoding='utf-8')\n"
        "    Path(args.rejected_output).write_text('\\n'.join(json.dumps(r, ensure_ascii=False) for r in rejected) + ('\\n' if rejected else ''), encoding='utf-8')\n"
        f"    Path(args.summary_output).write_text(json.dumps({{'marker': {marker!r}, 'stats': {{'records': len(lines), 'kept': len(passed), 'rejected': len(rejected)}}, 'reject_reasons': rmap}}), encoding='utf-8')\n"
        f"    print('VERIFIER_TAG_MARKER=' + {marker!r})\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )


@pytest.fixture()
def chain_bare_git_repo(tmp_path: Path):
    """Create a real local bare Git repo with two annotated release-tags & a branch-only ref."""
    bare = tmp_path / "general-agent-bare.git"
    work = tmp_path / "general-agent-work"
    bare.mkdir()
    work.mkdir()
    _git_cmd(bare, "init", "--bare")
    _git_cmd(work, "init")
    _git_cmd(work, "checkout", "-b", "develop-1219")

    # Commit 1: batch marker v1 + verifier rule rejecting TOKEN_V1
    batch_dir = work / "modules/02-batch-run/openclaw-task"
    batch_dir.mkdir(parents=True, exist_ok=True)
    (batch_dir / "batch_marker.txt").write_text("BATCH_TAG_V1\n", encoding="utf-8")

    qc_dir = work / "modules/03-trajectory-qa/qc_scripts"
    _write_test_rule_cli(
        qc_dir / "dsh_posthandle/20261220/rule_filter_v5_dsh_general.py",
        reject_keyword="TOKEN_V1",
        marker="verifier-release-v1",
    )
    (qc_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "scripts": {
                    "dsh_scripts": {
                        "default": "20261220",
                        "versions": {
                            "20261220": {
                                "path": "qc_scripts/dsh_posthandle/20261220",
                                "entry": "rule_filter_v5_dsh_general.py",
                            }
                        },
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    _git_cmd(work, "add", ".")
    _git_cmd(work, "commit", "-m", "v1 batch and verifier")
    c1 = _git_cmd(work, "rev-parse", "HEAD")
    _git_cmd(work, "tag", "-a", "release-20261220-v1", "-m", "SIT passed v1")

    # Commit 2: batch marker v2 + verifier rule updated to reject TOKEN_V2 (so TOKEN_V1 now passes!)
    (batch_dir / "batch_marker.txt").write_text("BATCH_TAG_V2\n", encoding="utf-8")
    _write_test_rule_cli(
        qc_dir / "dsh_posthandle/20261220/rule_filter_v5_dsh_general.py",
        reject_keyword="TOKEN_V2",
        marker="verifier-release-v2",
    )
    _git_cmd(work, "add", ".")
    _git_cmd(work, "commit", "-m", "v2 batch and verifier")
    c2 = _git_cmd(work, "rev-parse", "HEAD")
    _git_cmd(work, "tag", "-a", "release-20261221-v2", "-m", "SIT passed v2")

    # Branch matching release-* naming pattern, NOT a tag (for Fail-Closed admission testing)
    _git_cmd(work, "checkout", "-b", "release-branch-only")
    _git_cmd(work, "remote", "add", "origin", str(bare))
    _git_cmd(work, "push", "origin", "develop-1219", "release-branch-only", "--tags")

    return {
        "repo_url": bare.as_uri(),
        "c1": c1,
        "c2": c2,
    }


def _valid_dsh_messages() -> list[dict]:
    return [
        {"role": "user", "content": "Build landing page and verify."},
        {
            "role": "assistant",
            "content": "Checking files.",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "ok"},
        {
            "role": "assistant",
            "content": "Building page.",
            "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "write", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c2", "name": "write", "content": "written"},
        {"role": "assistant", "content": "Landing page completed cleanly."},
    ]


class TestNativeChainE2E:
    """Real subprocess execution against openclaw-task/chain_stage_runner.py."""

    def test_three_stage_heterogeneous_chain_short_circuit_funnel_and_targeted_rerun(self, chain_env, chain_bare_git_repo):
        client = chain_env["client"]
        op = chain_env["auth"]("operator")
        repo_url = chain_bare_git_repo["repo_url"]

        payload = {
            "name": "3阶段前端与质检链",
            "description": "produce_and_verify -> produce_only -> verify_only",
            "specialty": "frontend",
            "topology": "linear",
            "obs_root": "obs://test-chain-bucket/runs/e2e-001",
            "runner_mode": "local_sandbox",
            "auto_start": True,
            "stages": [
                {
                    "node_id": "stage-1-rollout",
                    "name": "阶段1 生产+内联质检",
                    "execution_mode": "produce_and_verify",
                    "harness_type": "dsh",
                    "image_name": "multiharness:dsh-v1",
                    "batch_code_source": {"source_type": "git", "repo_url": repo_url, "branch": "develop-1219", "subdir": "modules/02-batch-run/openclaw-task", "require_release_tag": False},
                    "model_slots": {"main": {"id": "deepseek-v3", "route": "template"}, "qc": {"id": "deepseek-qc", "route": "template"}},
                    "queue_id": "q-gen",
                    "max_concurrency": 3,
                    "verifier_config": {
                        "enable_rules": True,
                        "verifier_script_ref": "dsh_scripts@20261112/rule_filter_v4_dsh_general.py",
                    },
                },
                {
                    "node_id": "stage-2-fe-build",
                    "name": "阶段2 前端纯生产",
                    "execution_mode": "produce_only",
                    "harness_type": "claude-code",
                    "image_name": "frontend-builder:v2",
                    "batch_code_source": {"source_type": "git", "repo_url": repo_url, "tag": "release-20261221-v2", "subdir": "modules/02-batch-run/openclaw-task", "require_release_tag": True},
                    "model_slots": {"main": {"id": "claude-sonnet", "route": "template"}},
                    "queue_id": "q-fe",
                    "max_concurrency": 2,
                    "verifier_config": {"frontend": True},
                },
                {
                    "node_id": "stage-3-fe-verify",
                    "name": "阶段3 独立沙箱前端渲染质检",
                    "execution_mode": "verify_only",
                    "harness_type": "dsh",
                    "image_name": "playwright-verifier:v3",
                    "verifier_code_source": {"source_type": "git", "repo_url": repo_url, "release_tag": "release-20261221-v2", "subdir": "modules/03-trajectory-qa/qc_scripts", "require_release_tag": True},
                    "model_slots": {"qc": {"id": "vision-qc", "route": "template"}},
                    "queue_id": "q-fe",
                    "max_concurrency": 2,
                    "verifier_config": {"frontend": True, "verifier_script_ref": "dsh_scripts@20261220"},
                },
            ],
            "cases": [
                {"case_id": "case-001", "prompt": "Build landing page", "metadata": {"messages": _valid_dsh_messages()}},
                {
                    "case_id": "case-002",
                    "prompt": "Case rejected at stage 1 attempt 1, passes on rerun attempt 2",
                    "metadata": {"messages": _valid_dsh_messages()},
                    "simulate_by_stage": {
                        "stage-1-rollout": {
                            "by_attempt": {
                                "1": {"verifier_decision": "reject", "verifier_reason": "format violation", "error_code": "RULE_FMT"},
                                "2": {"verifier_decision": "pass", "verifier_reason": "fixed on rerun"},
                            }
                        }
                    },
                },
                {
                    "case_id": "case-003",
                    "prompt": "Case errors at stage 2",
                    "metadata": {"messages": _valid_dsh_messages()},
                    "simulate_by_stage": {
                        "stage-2-fe-build": {
                            "by_attempt": {
                                "1": {"produce_error": "npm build OOM", "error_code": "BUILD_OOM"},
                            }
                        }
                    },
                },
            ],
        }

        create_resp = client.post("/api/chains", json=payload, headers=op)
        assert create_resp.status_code == 200, create_resp.text
        batch = create_resp.json()
        batch_id = batch["id"]

        # Zero flooding of HIVE top-level task_instances table!
        with db.get_connection() as conn:
            inst_cnt = conn.execute("SELECT COUNT(*) AS c FROM task_instances").fetchone()["c"]
        assert inst_cnt == 0

        done = _wait_batch_status(client, op, batch_id)
        assert done["status"] == "completed"
        assert done["case_counts"]["completed"] == 1
        assert done["case_counts"]["rejected"] == 1
        assert done["case_counts"]["failed"] == 1

        # Verify per-stage funnel
        funnel_resp = client.get(f"/api/chains/{batch_id}/funnel", headers=op)
        assert funnel_resp.status_code == 200
        funnel = funnel_resp.json()["funnel"]
        assert len(funnel) == 3
        # Stage 0: case-001 pass, case-002 reject, case-003 pass
        assert funnel[0]["pass_count"] == 2
        assert funnel[0]["reject_count"] == 1
        assert funnel[0]["error_count"] == 0
        # Stage 1: case-001 pass, case-002 skipped (short-circuit!), case-003 error
        assert funnel[1]["pass_count"] == 1
        assert funnel[1]["skipped_count"] == 1
        assert funnel[1]["error_count"] == 1
        # Stage 2: case-001 pass, case-002 skipped, case-003 skipped
        assert funnel[2]["pass_count"] == 1
        assert funnel[2]["skipped_count"] == 2

        # Verify cases detail, distinct sandboxes, sandbox_released=True, cross-cut OBS paths
        cases_resp = client.get(f"/api/chains/{batch_id}/cases", headers=op)
        assert cases_resp.status_code == 200
        cases_by_id = {c["case_id"]: c for c in cases_resp.json()["items"]}

        c1 = cases_by_id["case-001"]
        assert c1["status"] == "completed"
        assert c1["final_verdict"] == "pass"
        s_ids = [s["sandbox_id"] for s in c1["stages"]]
        assert len(set(s_ids)) == 3  # 3 distinct sandboxes for 3 stages!
        assert all(s["sandbox_released"] for s in c1["stages"])
        assert c1["stages"][0]["obs_uri"] == "obs://test-chain-bucket/runs/e2e-001/tasks/case-001/stage-1-rollout/attempt-001/"
        assert c1["stages"][0]["obs_browser_url"].startswith("https://obs.example.test/#obs%3A%2F%2F")

        # Verify case-002 short-circuited at stage 0, upstream artifacts preserved
        c2 = cases_by_id["case-002"]
        assert c2["status"] == "rejected"
        assert c2["short_circuit_stage_index"] == 0
        assert c2["stages"][0]["status"] == "reject"
        assert c2["stages"][1]["status"] == "skipped"
        assert c2["stages"][2]["status"] == "skipped"
        # Check logs & preserved Checkpoint 1 artifacts for case-002 stage 0 attempt 1
        logs_resp = client.get(f"/api/chains/{batch_id}/cases/case-002/stages/0/logs", headers=op)
        assert logs_resp.status_code == 200
        log_data = logs_resp.json()
        assert log_data["run"]["verdict"] == "reject"
        assert log_data["run"]["receipt"]["verifier_provenance"]["manifest_format"] == "qc_scripts/manifest.json"
        artifact_paths = {a["path"] for a in log_data["artifacts"]}
        assert "checkpoint-rollout.json" in artifact_paths
        assert "rollout/trajectory.json" in artifact_paths
        assert "qc_report.json" in artifact_paths
        assert "result.json" in artifact_paths
        assert "node_meta.json" in artifact_paths

        # Guard: cannot rerun case-002 at stage 1 when stage 0 did not pass
        bad_rerun = client.post(
            f"/api/chains/{batch_id}/rerun",
            json={"case_ids": ["case-002"], "stage_index": 1},
            headers=op,
        )
        assert bad_rerun.status_code == 400

        # Targeted rerun of case-002 from stage 0 -> attempt-002 passes & flows through stage 1 & 2!
        rerun_resp = client.post(
            f"/api/chains/{batch_id}/rerun",
            json={"case_ids": ["case-002"], "stage_index": 0, "continue_downstream": True},
            headers=op,
        )
        assert rerun_resp.status_code == 200, rerun_resp.text
        rinfo = rerun_resp.json()
        assert rinfo["scheduled_count"] == 1
        assert rinfo["scheduled"][0]["attempt"] == 2
        assert rinfo["scheduled"][0]["obs_uri"].endswith("/tasks/case-002/stage-1-rollout/attempt-002/")

        done2 = _wait_batch_status(client, op, batch_id)
        assert done2["case_counts"]["completed"] == 2  # case-001 + rerun case-002
        assert done2["case_counts"]["rejected"] == 0
        assert done2["case_counts"]["failed"] == 1

        # Verify case-002 preserved BOTH attempt-001 (reject) AND attempt-002 (pass) in history
        c2_detail = client.get(f"/api/chains/{batch_id}/cases/case-002", headers=op).json()
        assert c2_detail["status"] == "completed"
        assert c2_detail["final_verdict"] == "pass"
        assert len(c2_detail["stages"][0]["attempts"]) == 2
        assert c2_detail["stages"][0]["attempts"][0]["verdict"] == "reject"
        assert c2_detail["stages"][0]["attempts"][1]["verdict"] == "pass"
        assert c2_detail["stages"][1]["verdict"] == "pass"
        assert c2_detail["stages"][2]["verdict"] == "pass"
        assert c2_detail["case_index"]["final_status"] == "pass"


class TestStreamingAndConcurrencySemantics:
    """Deterministic async verification of per-case streaming, sandbox release ordering, and concurrency caps."""

    def test_fast_case_streams_to_stage2_before_slow_case_exits_stage1(self, chain_env):
        events: list[tuple[str, str, int, str]] = []
        active_per_stage: dict[int, int] = {0: 0, 1: 0}
        peak_per_stage: dict[int, int] = {0: 0, 1: 0}
        stage0_released: set[str] = set()

        async def mock_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
            if ctx.stage_index == 1:
                # ASSERT: Stage 0 sandbox for THIS case MUST already be released before Stage 1 starts!
                assert ctx.case_id in stage0_released, f"{ctx.case_id} entered stage 1 before stage 0 sandbox released!"

            active_per_stage[ctx.stage_index] += 1
            peak_per_stage[ctx.stage_index] = max(peak_per_stage[ctx.stage_index], active_per_stage[ctx.stage_index])
            events.append(("start", ctx.case_id, ctx.stage_index, ctx.image_name))
            try:
                if ctx.case_id == "slow-case" and ctx.stage_index == 0:
                    await asyncio.sleep(0.35)
                else:
                    await asyncio.sleep(0.03)
            finally:
                # Immediate sandbox release BEFORE returning
                if ctx.stage_index == 0:
                    stage0_released.add(ctx.case_id)
                active_per_stage[ctx.stage_index] -= 1
                events.append(("release", ctx.case_id, ctx.stage_index, ctx.image_name))

            return chain_executor.StageExecutionResult(
                sandbox_id=f"sbx-{ctx.case_id}-s{ctx.stage_index}-a{ctx.attempt}",
                sandbox_released=True,
                sandbox_released_at=datetime.now().isoformat(),
                status="pass",
                verdict="pass",
                obs_uri=ctx.stage_obs_uri,
                traj_uuid=ctx.traj_uuid,
                receipt={"decision": "pass", "image": ctx.image_name, "queue": ctx.queue_id},
            )

        chain_scheduler.set_stage_runner(mock_runner)
        client = chain_env["client"]
        op = chain_env["auth"]("operator")

        resp = client.post(
            "/api/chains",
            json={
                "name": "流式无攒批验证",
                "obs_root": "obs://test-chain-bucket/runs/stream-001",
                "auto_start": True,
                "stages": [
                    {"node_id": "s1", "execution_mode": "produce_and_verify", "image_name": "img-1", "queue_id": "q-gen", "max_concurrency": 2},
                    {"node_id": "s2", "execution_mode": "verify_only", "image_name": "img-2", "queue_id": "q-fe", "max_concurrency": 1},
                ],
                "case_ids": ["slow-case", "fast-case", "fast-case-2"],
            },
            headers=op,
        )
        assert resp.status_code == 200
        batch_id = resp.json()["id"]
        done = _wait_batch_status(client, op, batch_id, timeout=15.0)
        assert done["status"] == "completed"
        assert done["case_counts"]["completed"] == 3

        # Per-stage concurrency caps strictly respected
        assert peak_per_stage[0] <= 2
        assert peak_per_stage[1] <= 1

        # TRUE STREAMING PROOF: fast-case started Stage 1 BEFORE slow-case finished Stage 0!
        fast_s1_start = next(i for i, e in enumerate(events) if e[:3] == ("start", "fast-case", 1))
        slow_s0_release = next(i for i, e in enumerate(events) if e[:3] == ("release", "slow-case", 0))
        assert fast_s1_start < slow_s0_release, f"Expected streaming overlap, events={events}"

    def test_paused_hive_queue_blocks_stage_dispatch_until_resumed(self, chain_env):
        async def fast_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
            return chain_executor.StageExecutionResult(
                sandbox_id=f"sbx-{ctx.case_id}-s{ctx.stage_index}",
                sandbox_released=True,
                sandbox_released_at=datetime.now().isoformat(),
                status="pass",
                verdict="pass",
                obs_uri=ctx.stage_obs_uri,
                traj_uuid=ctx.traj_uuid,
            )

        chain_scheduler.set_stage_runner(fast_runner)
        client = chain_env["client"]
        op = chain_env["auth"]("operator")

        resp = client.post(
            "/api/chains",
            json={
                "name": "队列暂停阻塞测试",
                "obs_root": "obs://test-chain-bucket/runs/qpause-001",
                "auto_start": True,
                "stages": [
                    {"node_id": "s1", "execution_mode": "produce_only", "queue_id": "q-paused", "max_concurrency": 2},
                ],
                "case_ids": ["c1"],
            },
            headers=op,
        )
        assert resp.status_code == 200
        batch_id = resp.json()["id"]

        time.sleep(0.3)
        mid = client.get(f"/api/chains/{batch_id}", headers=op).json()
        assert mid["status"] == "running"
        assert mid["funnel"][0]["queued"] == 1
        assert mid["funnel"][0]["pass_count"] == 0

        # Unpause queue -> chain scheduler picks it up automatically!
        with db.get_connection() as conn:
            conn.execute("UPDATE task_queues SET paused = 0 WHERE id = 'q-paused'")

        done = _wait_batch_status(client, op, batch_id, timeout=10.0)
        assert done["status"] == "completed"
        assert done["funnel"][0]["pass_count"] == 1

    def test_pause_and_resume_chain_batch(self, chain_env):
        async def slow_runner(ctx: chain_executor.StageExecutionContext) -> chain_executor.StageExecutionResult:
            await asyncio.sleep(0.12)
            return chain_executor.StageExecutionResult(
                sandbox_id=f"sbx-{ctx.case_id}-s{ctx.stage_index}",
                sandbox_released=True,
                sandbox_released_at=datetime.now().isoformat(),
                status="pass",
                verdict="pass",
                obs_uri=ctx.stage_obs_uri,
                traj_uuid=ctx.traj_uuid,
            )

        chain_scheduler.set_stage_runner(slow_runner)
        client = chain_env["client"]
        op = chain_env["auth"]("operator")

        resp = client.post(
            "/api/chains",
            json={
                "name": "暂停恢复流转测试",
                "obs_root": "obs://test-chain-bucket/runs/pause-resume-001",
                "auto_start": True,
                "stages": [
                    {"node_id": "s1", "execution_mode": "produce_only", "max_concurrency": 1},
                    {"node_id": "s2", "execution_mode": "verify_only", "max_concurrency": 1},
                ],
                "case_ids": ["c1", "c2"],
            },
            headers=op,
        )
        assert resp.status_code == 200
        batch_id = resp.json()["id"]

        # Pause immediately while first case is running
        p_resp = client.post(f"/api/chains/{batch_id}/pause", headers=op)
        assert p_resp.status_code == 200
        assert p_resp.json()["status"] == "paused"

        # Wait briefly for in-flight stage to settle; remaining queued work must stay paused
        time.sleep(0.25)
        mid = client.get(f"/api/chains/{batch_id}", headers=op).json()
        assert mid["status"] == "paused"
        assert mid["case_counts"]["completed"] < 2

        # Resume via /resume -> completes all cases across both stages
        r_resp = client.post(f"/api/chains/{batch_id}/resume", headers=op)
        assert r_resp.status_code == 200
        assert r_resp.json()["status"] == "running"

        done = _wait_batch_status(client, op, batch_id, timeout=10.0)
        assert done["status"] == "completed"
        assert done["case_counts"]["completed"] == 2
        assert done["funnel"][1]["pass_count"] == 2


class TestValidationAndRBAC:
    """Validate contract guards and full 3-tier RBAC (viewer / operator / admin)."""

    def test_validation_guards(self, chain_env):
        client = chain_env["client"]
        op = chain_env["auth"]("operator")

        # 1. Reject fan-in topology in v1
        r_topo = client.post(
            "/api/chains",
            json={
                "name": "fan-in test",
                "topology": "fan_in",
                "obs_root": "obs://test-chain-bucket/runs/v1",
                "stages": [{"node_id": "s1", "execution_mode": "produce_only"}],
                "case_ids": ["c1"],
            },
            headers=op,
        )
        assert r_topo.status_code == 400
        assert "Fan-in" in r_topo.json()["detail"] or "线性" in r_topo.json()["detail"]

        # 2. Reject plaintext API keys
        r_sec = client.post(
            "/api/chains",
            json={
                "name": "secret leak test",
                "obs_root": "obs://test-chain-bucket/runs/v2",
                "stages": [
                    {
                        "node_id": "s1",
                        "execution_mode": "produce_only",
                        "model_slots": {"main": {"id": "m1", "api_key": "sk-1234567890abcdef123456"}},
                    }
                ],
                "case_ids": ["c1"],
            },
            headers=op,
        )
        assert r_sec.status_code == 400
        assert "明文" in r_sec.json()["detail"]

        # 3. Reject invalid release-tag format when require_release_tag=True
        r_tag = client.post(
            "/api/chains",
            json={
                "name": "bad release tag",
                "obs_root": "obs://test-chain-bucket/runs/v3",
                "stages": [
                    {
                        "node_id": "s1",
                        "execution_mode": "produce_only",
                        "batch_code_source": {
                            "source_type": "git",
                            "repo_url": "https://git.example.com/team/general-agent",
                            "branch": "feature-dev",
                            "require_release_tag": True,
                        },
                    }
                ],
                "case_ids": ["c1"],
            },
            headers=op,
        )
        assert r_tag.status_code == 400

        # 4. Reject path traversal in node_id / obs_root
        r_path = client.post(
            "/api/chains",
            json={
                "name": "path traversal",
                "obs_root": "obs://test-chain-bucket/../escape",
                "stages": [{"node_id": "s1", "execution_mode": "produce_only"}],
                "case_ids": ["c1"],
            },
            headers=op,
        )
        assert r_path.status_code == 400

    def test_rbac_matrix_unauth_viewer_operator_admin(self, chain_env):
        client = chain_env["client"]
        viewer = chain_env["auth"]("viewer")
        operator = chain_env["auth"]("operator")
        admin = chain_env["auth"]("admin")

        # Unauthenticated -> 401
        assert client.get("/api/chains").status_code == 401
        assert client.get("/api/chains/options").status_code == 401
        assert client.post("/api/chains", json={}).status_code == 401

        # Viewer can read options & list, cannot create
        assert client.get("/api/chains/options", headers=viewer).status_code == 200
        assert client.get("/api/chains", headers=viewer).status_code == 200
        create_body = {
            "name": "RBAC测试批次",
            "obs_root": "obs://test-chain-bucket/runs/rbac-001",
            "stages": [{"node_id": "s1", "execution_mode": "produce_only"}],
            "case_ids": ["case-001"],
            "auto_start": False,
        }
        assert client.post("/api/chains", json=create_body, headers=viewer).status_code == 403

        # Operator can create, start, pause, cancel, rerun; cannot delete
        r_create = client.post("/api/chains", json=create_body, headers=operator)
        assert r_create.status_code == 200
        bid = r_create.json()["id"]

        # Viewer can read detail, funnel, cases; cannot start/pause/cancel/rerun/delete
        assert client.get(f"/api/chains/{bid}", headers=viewer).status_code == 200
        assert client.get(f"/api/chains/{bid}/funnel", headers=viewer).status_code == 200
        assert client.get(f"/api/chains/{bid}/cases", headers=viewer).status_code == 200
        assert client.post(f"/api/chains/{bid}/start", headers=viewer).status_code == 403
        assert client.post(f"/api/chains/{bid}/pause", headers=viewer).status_code == 403
        assert client.post(f"/api/chains/{bid}/resume", headers=viewer).status_code == 403
        assert client.post(f"/api/chains/{bid}/cancel", headers=viewer).status_code == 403
        assert client.post(f"/api/chains/{bid}/rerun", json={"case_ids": ["case-001"]}, headers=viewer).status_code == 403
        assert client.delete(f"/api/chains/{bid}", headers=viewer).status_code == 403

        # Operator cannot delete (admin only)
        assert client.delete(f"/api/chains/{bid}", headers=operator).status_code == 403

        # Operator can cancel; Admin can delete
        assert client.post(f"/api/chains/{bid}/cancel", headers=operator).status_code == 200
        assert client.delete(f"/api/chains/{bid}", headers=admin).status_code == 200
        assert client.get(f"/api/chains/{bid}", headers=admin).status_code == 404

    def test_orphan_recovery_requeues_running_stage_runs(self, chain_env):
        client = chain_env["client"]
        op = chain_env["auth"]("operator")
        r = client.post(
            "/api/chains",
            json={
                "name": "孤儿恢复测试",
                "obs_root": "obs://test-chain-bucket/runs/orphan-001",
                "stages": [{"node_id": "s1", "execution_mode": "produce_only"}],
                "case_ids": ["case-001"],
                "auto_start": False,
            },
            headers=op,
        )
        bid = r.json()["id"]
        with db.get_connection() as conn:
            conn.execute(
                """INSERT INTO chain_case_stage_runs
                   (batch_id, case_id, stage_index, node_id, attempt, execution_mode, status)
                   VALUES (?, 'case-001', 0, 's1', 1, 'produce_only', 'running')""",
                (bid,),
            )
        recovered = chain_scheduler.recover_orphan_running()
        assert recovered == 1
        with db.get_connection() as conn:
            row = conn.execute(
                "SELECT status, sandbox_released FROM chain_case_stage_runs WHERE batch_id=?", (bid,)
            ).fetchone()
            assert row["status"] == "queued"
            assert row["sandbox_released"] == 1


class TestDualGitSourcesAndReleaseTagAdmission:
    """TEAM-255 P0: real dual Git source pull/mount, Fail-Closed sync, and remote release-tag admission."""

    def test_dual_git_sources_mount_batch_and_verifier_dirs_and_hot_swap_release_tags(
        self, chain_env, chain_bare_git_repo
    ):
        client = chain_env["client"]
        op = chain_env["auth"]("operator")
        url = chain_bare_git_repo["repo_url"]

        # Batch 1: verifier_code_source pinned to release-20261220-v1 (rejects TOKEN_V1),
        # batch_code_source pinned to release-20261220-v1 (verifies BATCH_CODE_DIR marker via produce_command!)
        produce_cmd = [
            sys.executable,
            "-c",
            (
                "import json, os; from pathlib import Path; "
                "bdir = Path(os.environ['BATCH_CODE_DIR']); "
                "vdir = Path(os.environ['VERIFIER_CODE_DIR']); "
                "marker = (bdir / 'batch_marker.txt').read_text().strip(); "
                "assert (vdir / 'manifest.json').is_file(); "
                "out = Path(os.environ['CHAIN_ROLLOUT_DIR']); "
                "out.mkdir(parents=True, exist_ok=True); "
                "(out / 'trajectory.json').write_text(json.dumps({'messages': ["
                "{'role': 'user', 'content': 'check TOKEN_V1'}, "
                "{'role': 'assistant', 'content': 'batch=' + marker}"
                "]}))"
            ),
        ]

        r1 = client.post(
            "/api/chains",
            json={
                "name": "双源挂载 v1 拒收短路验证",
                "obs_root": "obs://test-chain-bucket/runs/dual-v1",
                "runner_mode": "local_sandbox",
                "auto_start": True,
                "stages": [
                    {
                        "node_id": "s1-dual",
                        "execution_mode": "produce_and_verify",
                        "batch_code_source": {
                            "source_type": "git",
                            "repo_url": url,
                            "release_tag": "release-20261220-v1",
                            "subdir": "modules/02-batch-run/openclaw-task",
                            "require_release_tag": True,
                        },
                        "verifier_code_source": {
                            "source_type": "git",
                            "repo_url": url,
                            "release_tag": "release-20261220-v1",
                            "subdir": "modules/03-trajectory-qa/qc_scripts",
                            "require_release_tag": True,
                        },
                        "verifier_config": {"verifier_script_ref": "dsh_scripts@20261220"},
                        "stage_params": {"produce_command": produce_cmd},
                    },
                    {
                        "node_id": "s2-after",
                        "execution_mode": "produce_only",
                    },
                ],
                "case_ids": ["c-dual-1"],
            },
            headers=op,
        )
        assert r1.status_code == 200, r1.text
        b1_id = r1.json()["id"]
        done1 = _wait_batch_status(client, op, b1_id)
        assert done1["case_counts"]["rejected"] == 1
        assert done1["funnel"][1]["skipped_count"] == 1  # short-circuited by real unpacked rule CLI script!

        logs1 = client.get(f"/api/chains/{b1_id}/cases/c-dual-1/stages/0/logs", headers=op).json()
        receipt1 = logs1["run"]["receipt"]
        assert receipt1["code_sources_provenance"]["batch"]["commit"] == chain_bare_git_repo["c1"]
        assert receipt1["code_sources_provenance"]["verifier"]["commit"] == chain_bare_git_repo["c1"]
        assert "VERIFIER_TAG_MARKER=verifier-release-v1" in receipt1["outputs"]["verifier_artifacts"]["stdout_tail"]
        assert "tag_rule_hit:TOKEN_V1" in (receipt1["error_message"] or "")

        # Batch 2: switch BOTH sources to release-20261221-v2 -> same payload now PASSES & flows to s2-after!
        r2 = client.post(
            "/api/chains",
            json={
                "name": "双源挂载 v2 热切换通过验证",
                "obs_root": "obs://test-chain-bucket/runs/dual-v2",
                "runner_mode": "local_sandbox",
                "auto_start": True,
                "stages": [
                    {
                        "node_id": "s1-dual",
                        "execution_mode": "produce_and_verify",
                        "batch_code_source": {
                            "source_type": "git",
                            "repo_url": url,
                            "release_tag": "release-20261221-v2",
                            "subdir": "modules/02-batch-run/openclaw-task",
                            "require_release_tag": True,
                        },
                        "verifier_code_source": {
                            "source_type": "git",
                            "repo_url": url,
                            "release_tag": "release-20261221-v2",
                            "subdir": "modules/03-trajectory-qa/qc_scripts",
                            "require_release_tag": True,
                        },
                        "verifier_config": {"verifier_script_ref": "dsh_scripts@20261220"},
                        "stage_params": {"produce_command": produce_cmd},
                    },
                    {
                        "node_id": "s2-after",
                        "execution_mode": "produce_only",
                    },
                ],
                "case_ids": ["c-dual-2"],
            },
            headers=op,
        )
        assert r2.status_code == 200, r2.text
        b2_id = r2.json()["id"]
        done2 = _wait_batch_status(client, op, b2_id)
        assert done2["case_counts"]["completed"] == 1
        assert done2["funnel"][1]["pass_count"] == 1

        logs2 = client.get(f"/api/chains/{b2_id}/cases/c-dual-2/stages/0/logs", headers=op).json()
        receipt2 = logs2["run"]["receipt"]
        assert receipt2["code_sources_provenance"]["batch"]["commit"] == chain_bare_git_repo["c2"]
        assert receipt2["code_sources_provenance"]["verifier"]["commit"] == chain_bare_git_repo["c2"]
        assert "VERIFIER_TAG_MARKER=verifier-release-v2" in receipt2["outputs"]["verifier_artifacts"]["stdout_tail"]

    def test_executor_fail_closed_when_remote_source_fails_and_default_mode_fallback(
        self, chain_env, chain_bare_git_repo
    ):
        # 1. Explicit remote source pointing to nonexistent subdir -> MUST Fail-Closed (never fall back to host!)
        bad_ctx = chain_executor.StageExecutionContext(
            batch_id="Chain-fc-1",
            case_id="case-fc",
            stage_index=0,
            node_id="s1",
            attempt=1,
            execution_mode="produce_and_verify",
            harness_type="dsh",
            specialty="general",
            obs_root="obs://test-chain-bucket/runs/fc",
            stage_obs_uri="obs://test-chain-bucket/runs/fc/tasks/case-fc/s1/attempt-001/",
            traj_uuid="00000000-0000-0000-0000-000000000001",
            image_name="",
            sandbox_type="linux",
            sandbox_config_id=None,
            code_repo_id=None,
            batch_code_source={},
            verifier_code_source={
                "source_type": "git",
                "repo_url": chain_bare_git_repo["repo_url"],
                "release_tag": "release-20261221-v2",
                "subdir": "modules/nonexistent/qc_scripts",
                "require_release_tag": True,
            },
            model_slots={},
            queue_id="",
            verifier_config={},
            stage_params={},
            input_spec={"prompt": "test"},
            upstream_context={},
        )
        res_bad = asyncio.run(chain_executor.run_stage_in_local_sandbox(bad_ctx))
        assert res_bad.verdict == "error"
        assert res_bad.sandbox_released is True
        assert res_bad.error_code == "CODE_SOURCE_SYNC_FAILED"
        assert "不存在子目录" in res_bad.error_message

        # 2. Default local mode (no batch_code_source / verifier_code_source) falls back cleanly to local host
        local_ctx = chain_executor.StageExecutionContext(
            batch_id="Chain-local-1",
            case_id="case-local",
            stage_index=0,
            node_id="s1",
            attempt=1,
            execution_mode="produce_and_verify",
            harness_type="dsh",
            specialty="general",
            obs_root="obs://test-chain-bucket/runs/local",
            stage_obs_uri="obs://test-chain-bucket/runs/local/tasks/case-local/s1/attempt-001/",
            traj_uuid="00000000-0000-0000-0000-000000000002",
            image_name="",
            sandbox_type="linux",
            sandbox_config_id=None,
            code_repo_id=None,
            batch_code_source={},
            verifier_code_source={},
            model_slots={},
            queue_id="",
            verifier_config={},
            stage_params={},
            input_spec={"prompt": "default local mode"},
            upstream_context={},
        )
        res_ok = asyncio.run(chain_executor.run_stage_in_local_sandbox(local_ctx))
        assert res_ok.verdict == "pass"
        assert res_ok.sandbox_released is True

    def test_post_chains_and_precheck_endpoint_remote_release_tag_admission(
        self, chain_env, chain_bare_git_repo
    ):
        client = chain_env["client"]
        op = chain_env["auth"]("operator")
        viewer = chain_env["auth"]("viewer")
        url = chain_bare_git_repo["repo_url"]

        # Pre-check endpoint allows real remote annotated tag (viewer+ can call)
        ok_pre = client.post(
            "/api/chains/validate-release-tag",
            json={"repo_url": url, "tag": "release-20261221-v2", "require_release_tag": True},
            headers=viewer,
        )
        assert ok_pre.status_code == 200, ok_pre.text
        assert ok_pre.json()["allowed"] is True
        assert ok_pre.json()["commit"] == chain_bare_git_repo["c2"]
        assert ok_pre.json()["is_annotated"] is True

        # Pre-check endpoint rejects branch-only ref matching release-* pattern
        bad_branch_only = client.post(
            "/api/chains/validate-release-tag",
            json={"repo_url": url, "tag": "release-branch-only", "require_release_tag": True},
            headers=viewer,
        )
        assert bad_branch_only.status_code == 400
        assert "refs/heads/release-branch-only" in bad_branch_only.json()["detail"]

        # Pre-check endpoint rejects nonexistent tag
        bad_missing = client.post(
            "/api/chains/validate-release-tag",
            json={"repo_url": url, "release_tag": "release-99999999", "require_release_tag": True},
            headers=viewer,
        )
        assert bad_missing.status_code == 400

        # POST /api/chains blocks branch-only ref (Fail-Closed remote admission!)
        r_block_branch = client.post(
            "/api/chains",
            json={
                "name": "拦截同名分支冒充 tag",
                "obs_root": "obs://test-chain-bucket/runs/adm-1",
                "stages": [
                    {
                        "node_id": "s1",
                        "execution_mode": "produce_only",
                        "verifier_code_source": {
                            "source_type": "git",
                            "repo_url": url,
                            "release_tag": "release-branch-only",
                            "require_release_tag": True,
                        },
                    }
                ],
                "case_ids": ["c1"],
                "auto_start": False,
            },
            headers=op,
        )
        assert r_block_branch.status_code == 400
        assert "release-tag 准入校验失败" in r_block_branch.json()["detail"]

        # POST /api/chains blocks nonexistent remote release-tag even if require_release_tag omitted when release_tag given
        r_block_missing = client.post(
            "/api/chains",
            json={
                "name": "拦截不存在的远端 tag",
                "obs_root": "obs://test-chain-bucket/runs/adm-2",
                "stages": [
                    {
                        "node_id": "s1",
                        "execution_mode": "produce_only",
                        "batch_code_source": {
                            "source_type": "git",
                            "repo_url": url,
                            "release_tag": "release-does-not-exist",
                        },
                    }
                ],
                "case_ids": ["c1"],
                "auto_start": False,
            },
            headers=op,
        )
        assert r_block_missing.status_code == 400

        # POST /api/chains admits valid remote release-tag
        r_admit = client.post(
            "/api/chains",
            json={
                "name": "合法远端 release-tag 放行",
                "obs_root": "obs://test-chain-bucket/runs/adm-ok",
                "stages": [
                    {
                        "node_id": "s1",
                        "execution_mode": "produce_only",
                        "batch_code_source": {
                            "source_type": "git",
                            "repo_url": url,
                            "release_tag": "release-20261221-v2",
                            "subdir": "modules/02-batch-run/openclaw-task",
                            "require_release_tag": True,
                        },
                    }
                ],
                "case_ids": ["c1"],
                "auto_start": False,
            },
            headers=op,
        )
        assert r_admit.status_code == 200, r_admit.text


class TestChainProfilesCRUD:
    """TEAM-255 -> TEAM-286: chain_profiles write paths deprecated (410 Gone); read/cleanup/legacy compat retained."""

    def _sample_profile(self, name: str = "DSH 标准2阶段链", **overrides) -> dict:
        base = {
            "name": name,
            "description": "团队共享生产+内联质检标准模板",
            "specialty": "general",
            "topology": "linear",
            "runner_mode": "local_sandbox",
            "is_default": True,
            "stages": [
                {
                    "node_id": "stage-1-produce",
                    "name": "生产+内联质检",
                    "execution_mode": "produce_and_verify",
                    "harness_type": "dsh",
                    "queue_id": "q-gen",
                    "max_concurrency": 4,
                    "verifier_config": {
                        "enable_rules": True,
                        "verifier_script_ref": "dsh_scripts@20261112/rule_filter_v4_dsh_general.py",
                    },
                },
                {
                    "node_id": "stage-2-verify",
                    "name": "独立复检",
                    "execution_mode": "verify_only",
                    "harness_type": "dsh",
                    "queue_id": "q-gen",
                    "max_concurrency": 2,
                },
            ],
        }
        base.update(overrides)
        return base

    def test_profiles_write_deprecated_and_legacy_read_cleanup_preserved(self, chain_env):
        client = chain_env["client"]
        viewer = chain_env["auth"]("viewer")
        op = chain_env["auth"]("operator")

        # Unauth -> 401; viewer write -> 403
        assert client.get("/api/chains/profiles").status_code == 401
        assert client.post("/api/chains/profiles", json=self._sample_profile(), headers=viewer).status_code == 403
        assert client.put("/api/chains/profiles/prof-dsh-a", json={"description": "nope"}, headers=viewer).status_code == 403
        assert client.delete("/api/chains/profiles/prof-dsh-a", headers=viewer).status_code == 403

        # TEAM-286: operator write paths softly deprecated (410 Gone) directing to /api/config-templates
        r_post = client.post("/api/chains/profiles", json=self._sample_profile("模板A", id="prof-dsh-a"), headers=op)
        assert r_post.status_code == 410
        assert r_post.headers.get("deprecation") == "true"
        assert r_post.headers.get("x-deprecated-replacement") == "/api/config-templates"

        r_put = client.put("/api/chains/profiles/prof-dsh-a", json={"description": "new"}, headers=op)
        assert r_put.status_code == 410
        assert r_put.headers.get("deprecation") == "true"

        # Seed a legacy chain_profiles row directly to verify read-only GET, legacy profile_id fallback & DELETE cleanup
        sample = self._sample_profile("历史模板A", id="prof-dsh-a")
        with db.get_connection() as conn:
            conn.execute(
                """INSERT INTO chain_profiles
                   (id, name, description, specialty, topology, obs_root, runner_mode,
                    stages_json, is_default, created_by, updated_by)
                   VALUES (?, ?, ?, ?, ?, '', ?, ?, 1, 'operator1', 'operator1')""",
                (
                    "prof-dsh-a",
                    sample["name"],
                    sample["description"],
                    sample["specialty"],
                    sample["topology"],
                    sample["runner_mode"],
                    json.dumps(sample["stages"], ensure_ascii=False),
                ),
            )

        listed = client.get("/api/chains/profiles", params={"specialty": "general", "q": "历史"}, headers=viewer)
        assert listed.status_code == 200
        assert listed.headers.get("deprecation") == "true"
        assert len(listed.json()["items"]) == 1

        detail = client.get("/api/chains/profiles/prof-dsh-a", headers=viewer)
        assert detail.status_code == 200
        assert detail.json()["name"] == "历史模板A"

        # Legacy read-only profile_id fallback still creates batch cleanly without writing chain_profiles
        b_from_prof = client.post(
            "/api/chains",
            json={
                "name": "由历史模板创建的批次",
                "profile_id": "prof-dsh-a",
                "obs_root": "obs://test-chain-bucket/runs/from-prof",
                "case_ids": ["c-1"],
                "auto_start": False,
            },
            headers=op,
        )
        assert b_from_prof.status_code == 200, b_from_prof.text
        assert len(b_from_prof.json()["stages"]) == 2

        # Delete legacy profile for cleanup
        d_resp = client.delete("/api/chains/profiles/prof-dsh-a", headers=op)
        assert d_resp.status_code == 200
        assert d_resp.json()["deleted"] is True
        assert client.get("/api/chains/profiles/prof-dsh-a", headers=op).status_code == 404

    def test_profiles_contract_validator_remains_strict(self, chain_env):
        # Verify underlying chain_contracts validator still enforces strict rules
        from api.services.chain_contracts import ChainValidationError, validate_and_normalize_chain_profile

        with pytest.raises(ChainValidationError):
            validate_and_normalize_chain_profile(name="bad-topo", topology="fan_in", stages=self._sample_profile()["stages"])

        bad_secret_stages = self._sample_profile()["stages"]
        bad_secret_stages[0]["model_slots"] = {"main": {"id": "m", "api_key": "sk-1234567890abcdef123456"}}
        with pytest.raises(ChainValidationError):
            validate_and_normalize_chain_profile(name="bad-secret", stages=bad_secret_stages)

        bad_ref_stages = self._sample_profile()["stages"]
        bad_ref_stages[0]["verifier_config"]["verifier_script_ref"] = "dsh_scripts@20261112/../../escape.py"
        with pytest.raises(ChainValidationError):
            validate_and_normalize_chain_profile(name="bad-ref", stages=bad_ref_stages)

        with pytest.raises(ChainValidationError):
            validate_and_normalize_chain_profile(
                name="bad-tag",
                stages=self._sample_profile()["stages"],
                default_verifier_code_source={
                    "source_type": "git",
                    "repo_url": "https://git.example.com/team/general-agent.git",
                    "branch": "feature-wip",
                    "require_release_tag": True,
                },
            )

        bad_mount_stages = self._sample_profile()["stages"]
        bad_mount_stages[0]["batch_code_source"] = {
            "source_type": "git",
            "repo_url": "https://git.example.com/team/general-agent.git",
            "branch": "develop-1219",
            "mount_dir": "code/shared",
        }
        bad_mount_stages[0]["verifier_code_source"] = {
            "source_type": "git",
            "repo_url": "https://git.example.com/team/general-agent.git",
            "branch": "develop-1219",
            "mount_dir": "code/shared/sub",
        }
        with pytest.raises(ChainValidationError):
            validate_and_normalize_chain_profile(name="bad-mount", stages=bad_mount_stages)

    def test_team287_model_slots_base_url_and_invite_code_persisted_without_secrets(self, chain_env):
        client = chain_env["client"]
        op = chain_env["auth"]("operator")

        resp = client.post(
            "/api/chains",
            json={
                "name": "TEAM-287 模型槽 base_url + invite_code 契约",
                "obs_root": "obs://test-chain-bucket/runs/t287-slots",
                "runner_mode": "local_sandbox",
                "stages": [
                    {
                        "node_id": "stage-1-produce",
                        "execution_mode": "produce_and_verify",
                        "harness_type": "dsh",
                        "model_slots": {
                            "main": {
                                "id": "deepseek-v4.1-flash-1214",
                                "base_url": "http://llm-gateway.example.internal:8082/v1",
                                "invite_code": "self_host",
                                "route": "template",
                            },
                            "simulator": {
                                "id": "deepseek-v4.1-flash-1017",
                                "base_url": "http://llm-gateway.example.internal:8082/v1",
                                "invite_code": "self_host",
                                "route": "template",
                            },
                        },
                    }
                ],
                "case_ids": ["c-287"],
                "auto_start": False,
            },
            headers=op,
        )
        assert resp.status_code == 200, resp.text
        detail = client.get(f"/api/chains/{resp.json()['id']}", headers=op).json()
        slots = detail["stages"][0]["model_slots"]
        assert slots["main"]["base_url"] == "http://llm-gateway.example.internal:8082/v1"
        assert slots["main"]["invite_code"] == "self_host"
        assert slots["simulator"]["invite_code"] == "self_host"

        # Still strictly blocks plaintext sk-... keys in model_slots
        bad = client.post(
            "/api/chains",
            json={
                "name": "TEAM-287 明文拦截",
                "obs_root": "obs://test-chain-bucket/runs/t287-leak",
                "stages": [
                    {
                        "node_id": "s1",
                        "execution_mode": "produce_only",
                        "model_slots": {
                            "main": {
                                "id": "deepseek-v4.1-flash-1214",
                                "invite_code": "sk-plaintext1234567890abcdef",
                            }
                        },
                    }
                ],
                "case_ids": ["c-leak"],
                "auto_start": False,
            },
            headers=op,
        )
        assert bad.status_code == 400
