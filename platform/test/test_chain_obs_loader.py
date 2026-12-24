# -*- coding: utf-8 -*-
"""TEAM-279: OBS four-path ingestion, real task_configs scan, sampling, lego harness & 13620+ scale tests."""

from __future__ import annotations

import json
from pathlib import Path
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
from api.services import chain_contracts  # noqa: E402
from api.services import chain_obs_loader  # noqa: E402
from api.services import chain_scheduler  # noqa: E402

REAL_TASK_CONFIGS_OBS = (
    "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/"
    "261221_frontend_simulation_13620_lego_dsv41f/task_configs/"
)
REAL_SKILLS_OBS = (
    "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261112/"
    "lifeStudy_frontend_skills/skills/"
)
REAL_AGENTS_OBS = (
    "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/src/agents3/agents"
)
REAL_ENVIRONMENTS_OBS = (
    "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/"
    "261221_frontend_simulation_13620_lego_dsv41f/environments"
)


@pytest.fixture()
def obs_chain_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "platform.db"
    inst_dir = tmp_path / "instances"
    hive_root = tmp_path / "hive_root"
    inst_dir.mkdir(parents=True, exist_ok=True)
    (hive_root / "platform").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config_mod.settings, "DB_PATH", str(db_path))
    monkeypatch.setattr(config_mod.settings, "INSTANCE_DIR", str(inst_dir))
    monkeypatch.setattr(config_mod.settings, "HIVE_ROOT", str(hive_root))
    monkeypatch.setattr(config_mod.settings, "OBS_BUCKET", "obs://s3-asset-b-hd-cce-aifm-nlp-exp")
    monkeypatch.setattr(config_mod.settings, "EXTERNAL_OBS_URL", "https://obs.example.test")
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-279-test-secret-key-0123456789")
    monkeypatch.setenv("CHAIN_RUNNER_MODE", "local_sandbox")
    monkeypatch.delenv("CHAIN_MAX_CASES", raising=False)
    security.invalidate_user_cache()
    chain_scheduler.set_stage_runner(None)
    chain_obs_loader.set_obs_ls_runner(None)

    db.init_db()

    with db.get_connection() as conn:
        for uname, role in (("viewer1", "viewer"), ("operator1", "operator"), ("admin1", "admin")):
            conn.execute(
                "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
                (uname, security.get_password_hash("pass1234"), role),
            )
        conn.execute(
            """INSERT INTO task_registrations
               (created_by, task_name, requester, task_path_obs, data_total,
                skill_dir_obs, agent_dir_obs, user_folder_obs, harness_type, model_name)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "operator1",
                "261221_frontend_simulation_13620_lego_dsv41f",
                "潘嘉铖",
                REAL_TASK_CONFIGS_OBS,
                13620,
                REAL_SKILLS_OBS,
                REAL_AGENTS_OBS,
                REAL_ENVIRONMENTS_OBS,
                "lego",
                "deepseek-v4.1-flash-1214",
            ),
        )
        conn.execute(
            """INSERT INTO task_registrations
               (created_by, task_name, requester, task_path_obs, data_total,
                skill_dir_obs, agent_dir_obs, user_folder_obs)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            ("operator1", "empty-path-dataset", "tester", "", 0, "", "", ""),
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
        "tmp_path": tmp_path,
    }
    chain_obs_loader.set_obs_ls_runner(None)
    chain_scheduler.wait_for_all_drivers(timeout=5.0)
    chain_scheduler.set_stage_runner(None)


def _format_obsutil_two_line(prefix: str, files: list[tuple[str, str]], extra_lines: list[str] | None = None) -> str:
    base = prefix.rstrip("/") + "/"
    lines = [
        "Start at 2026-12-22 08:00:00 +0000 UTC",
        "",
        "Folder list:",
        base,
        f"{base}nested_dir/",
        "",
        "Object list:",
        "key                                      LastModified          Size      StorageClass   ETag",
    ]
    for rel, size in files:
        lines.append(f"{base}{rel}")
        lines.append(f"                                         2026-12-21T09:00:00Z  {size:<9} standard       \"etag\"")
    if extra_lines:
        lines.extend(extra_lines)
    lines.append(f"File number: {len(files)}")
    return "\n".join(lines) + "\n"


def _minimal_lego_stages() -> list[dict]:
    return [
        {
            "node_id": "stage-1-produce",
            "name": "Lego 批跑 + 内联 Verifier",
            "execution_mode": "produce_and_verify",
            "harness_type": "lego",
            "max_concurrency": 32,
            "model_slots": {
                "main": {"id": "deepseek-v4.1-flash-1214", "route": "template"},
            },
            "verifier_config": {"enable_rules": True, "frontend": True},
        }
    ]


class TestObsLoaderUnit:
    """Unit tests for obsutil output parsing, path normalization, and security guards."""

    def test_normalize_real_team274_four_paths_and_reject_bad_uris(self):
        paths = chain_obs_loader.normalize_obs_four_paths(
            task_configs_obs=REAL_TASK_CONFIGS_OBS,
            skills_obs=REAL_SKILLS_OBS,
            agents_obs=REAL_AGENTS_OBS,
            environments_obs=REAL_ENVIRONMENTS_OBS,
            require_task_configs=True,
        )
        assert paths["task_configs_obs"] == REAL_TASK_CONFIGS_OBS.rstrip("/")
        assert paths["skills_obs"] == REAL_SKILLS_OBS.rstrip("/")
        assert paths["agents_obs"] == REAL_AGENTS_OBS
        assert paths["environments_obs"] == REAL_ENVIRONMENTS_OBS

        for bad in (
            "https://example.com/task_configs/",
            "obs://s3-asset-b-hd-cce-aifm-nlp-exp",
            "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/../secret",
            "obs://ak:sk@s3-asset-b-hd-cce-aifm-nlp-exp/task_data/x",
            "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/with space",
            "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/sk-1234567890abcdef123456",
        ):
            with pytest.raises(chain_obs_loader.ObsPathValidationError):
                chain_obs_loader.normalize_obs_dir_uri(bad, field="task_configs_obs", required=True)

    def test_parse_obsutil_two_line_and_single_line_filters_placeholders_and_deduplicates(self):
        base = REAL_TASK_CONFIGS_OBS.rstrip("/") + "/"
        raw_output = "\n".join([
            "Folder list:",
            base,
            f"{base}shard_a/",
            f"{base}.hidden/",
            "Object list:",
            # Folder placeholder inside Object list (0B)
            f"{base}shard_a/",
            "                                         2026-12-21T09:00:00Z  0B        standard",
            # Two-line valid json
            f"{base}task_002.json",
            "                                         2026-12-21T09:00:00Z  2.4KB     standard",
            # Single-line valid jsonl
            f"{base}task_001.jsonl   2026-12-21T09:00:00Z   1.1KB   standard   \"abc\"",
            # Nested valid json & yaml
            f"{base}shard_a/case-alpha.json",
            "                                         2026-12-21T09:00:00Z  512B      standard",
            f"{base}shard_b/case-alpha.yaml",
            "                                         2026-12-21T09:00:00Z  300B      standard",
            # Duplicate line should be deduplicated
            f"{base}task_002.json",
            "                                         2026-12-21T09:00:00Z  2.4KB     standard",
            # Filtered entries: hidden, temp, non-config, sibling prefix
            f"{base}.DS_Store",
            f"{base}.hidden/secret.json",
            f"{base}task_003.json.tmp",
            f"{base}README.md",
            "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/261221_frontend_simulation_13620_lego_dsv41f/task_configs_backup/other.json",
        ])

        cases, ignored = chain_obs_loader.parse_obsutil_ls_task_configs(raw_output, REAL_TASK_CONFIGS_OBS)
        assert [c.relative_path for c in cases] == [
            "shard_a/case-alpha.json",
            "shard_b/case-alpha.yaml",
            "task_001.jsonl",
            "task_002.json",
        ]
        assert [c.case_id for c in cases] == [
            "shard_a__case-alpha",
            "shard_b__case-alpha",
            "task_001",
            "task_002",
        ]
        assert cases[2].size == "1.1KB"
        assert cases[3].size == "2.4KB"
        assert cases[3].task_config_obs == f"{base}task_002.json"
        assert ignored >= 8


class TestObsPathsPreviewCreateAndScale:
    """API integration tests for /api/chains/options, /obs-cases/preview, /chains, and 13620+ pagination."""

    def test_options_exposes_lego_harness_max_cases_and_registration_four_paths(self, obs_chain_env):
        client = obs_chain_env["client"]
        viewer = obs_chain_env["auth"]("viewer")

        resp = client.get("/api/chains/options", headers=viewer)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert "lego" in data["harness_options"]
        assert "dsh" in data["harness_options"]
        assert data["max_chain_cases"] >= 50000

        regs = data["registrations"]
        target = next(r for r in regs if r["name"] == "261221_frontend_simulation_13620_lego_dsv41f")
        assert target["sample_count"] == 13620
        assert target["data_total"] == 13620
        assert target["task_configs_obs"] == REAL_TASK_CONFIGS_OBS
        assert target["skills_obs"] == REAL_SKILLS_OBS
        assert target["agents_obs"] == REAL_AGENTS_OBS
        assert target["environments_obs"] == REAL_ENVIRONMENTS_OBS
        assert target["harness_type"] == "lego"

    def test_preview_endpoint_rbac_registration_backfill_and_fail_closed_errors(self, obs_chain_env):
        client = obs_chain_env["client"]
        viewer = obs_chain_env["auth"]("viewer")
        op = obs_chain_env["auth"]("operator")

        # Unauthenticated -> 401
        assert client.post("/api/chains/obs-cases/preview", json={"task_configs_obs": REAL_TASK_CONFIGS_OBS}).status_code == 401

        async def fake_ls(prefix: str, timeout: int):
            assert prefix == REAL_TASK_CONFIGS_OBS.rstrip("/") + "/"
            files = [(f"fe_task_{i:04d}.json", "1.5KB") for i in range(1, 26)]
            return 0, _format_obsutil_two_line(prefix, files), ""

        chain_obs_loader.set_obs_ls_runner(fake_ls)

        # Viewer can invoke read-only preview with registration_id auto-fill + sample_limit
        r_prev = client.post(
            "/api/chains/obs-cases/preview",
            json={"registration_id": 1, "sample_limit": 5, "preview_limit": 3},
            headers=viewer,
        )
        assert r_prev.status_code == 200, r_prev.text
        body = r_prev.json()
        assert body["total_cases"] == 25
        assert body["effective_cases"] == 5
        assert body["within_limit"] is True
        assert body["normalized_paths"]["task_configs_obs"] == REAL_TASK_CONFIGS_OBS.rstrip("/")
        assert body["normalized_paths"]["skills_obs"] == REAL_SKILLS_OBS.rstrip("/")
        assert body["normalized_paths"]["agents_obs"] == REAL_AGENTS_OBS
        assert body["normalized_paths"]["environments_obs"] == REAL_ENVIRONMENTS_OBS
        assert len(body["sample_cases"]) == 3
        assert body["sample_cases"][0]["case_id"] == "fe_task_0001"
        assert body["sample_cases"][0]["task_config_obs"].endswith("/fe_task_0001.json")
        assert body["obs_browser_urls"]["task_configs_obs"].startswith("https://obs.example.test/#obs%3A%2F%2F")

        # Empty scan must fail-closed with 400 (NEVER fabricate fake cases)
        async def fake_empty_ls(prefix: str, timeout: int):
            return 0, f"Folder list:\n{prefix}\nFile number: 0\n", ""

        chain_obs_loader.set_obs_ls_runner(fake_empty_ls)
        r_empty = client.post(
            "/api/chains/obs-cases/preview",
            json={"task_configs_obs": REAL_TASK_CONFIGS_OBS},
            headers=op,
        )
        assert r_empty.status_code == 400
        assert "未扫描到任何有效任务配置文件" in r_empty.json()["detail"]

        # Unreachable OBS must fail clearly and redact sensitive tokens in stderr
        async def fake_err_ls(prefix: str, timeout: int):
            return 1, "", "Authorization: Bearer supersecret_token_123456 failed to reach obs"

        chain_obs_loader.set_obs_ls_runner(fake_err_ls)
        r_err = client.post(
            "/api/chains/obs-cases/preview",
            json={"task_configs_obs": REAL_TASK_CONFIGS_OBS},
            headers=op,
        )
        assert r_err.status_code == 502
        assert "supersecret_token_123456" not in r_err.json()["detail"]
        assert "[REDACTED]" in r_err.json()["detail"]

    def test_create_chain_from_obs_four_paths_registration_and_sample_limit(self, obs_chain_env):
        client = obs_chain_env["client"]
        op = obs_chain_env["auth"]("operator")

        async def fake_ls(prefix: str, timeout: int):
            files = [(f"sim_case_{i:04d}.json", "2.0KB") for i in range(1, 31)]
            return 0, _format_obsutil_two_line(prefix, files), ""

        chain_obs_loader.set_obs_ls_runner(fake_ls)

        # 1) Create with registration_id + override skills_obs + sample_limit=6
        override_skills = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/custom_skills/"
        r = client.post(
            "/api/chains",
            json={
                "name": "obs-sampled-lego-smoke",
                "specialty": "frontend",
                "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/chains/smoke-001",
                "registration_id": 1,
                "skills_obs": override_skills,
                "sample_limit": 6,
                "stages": _minimal_lego_stages(),
                "auto_start": False,
            },
            headers=op,
        )
        assert r.status_code == 200, r.text
        batch = r.json()
        assert batch["total_cases"] == 6
        assert batch["stages"][0]["harness_type"] == "lego"
        assert batch["task_configs_obs"] == REAL_TASK_CONFIGS_OBS.rstrip("/")
        assert batch["skills_obs"] == override_skills.rstrip("/")
        assert batch["agents_obs"] == REAL_AGENTS_OBS
        assert batch["environments_obs"] == REAL_ENVIRONMENTS_OBS
        assert batch["obs_inputs"]["source_total_cases"] == 30
        assert batch["obs_inputs"]["sample_limit"] == 6

        cases_res = client.get(f"/api/chains/{batch['id']}/cases", headers=op)
        assert cases_res.status_code == 200
        items = cases_res.json()["items"]
        assert [c["case_id"] for c in items] == [f"sim_case_{i:04d}" for i in range(1, 7)]
        assert items[0]["task_config_obs"] == REAL_TASK_CONFIGS_OBS.rstrip("/") + "/sim_case_0001.json"
        assert items[0]["obs_inputs"]["skills_obs"] == override_skills.rstrip("/")
        assert items[0]["obs_inputs"]["agents_obs"] == REAL_AGENTS_OBS
        assert items[0]["obs_inputs"]["environments_obs"] == REAL_ENVIRONMENTS_OBS
        assert items[0]["input_spec"]["metadata"]["source_registration_id"] == 1

        # 2) Registration without task_path_obs must fail-closed (no fake case-001..N!)
        r_empty_reg = client.post(
            "/api/chains",
            json={
                "name": "empty-reg-should-fail",
                "registration_id": 2,
                "stages": _minimal_lego_stages(),
                "auto_start": False,
            },
            headers=op,
        )
        assert r_empty_reg.status_code == 400
        assert "task_configs_obs" in r_empty_reg.json()["detail"]

    def test_large_scale_13620_cases_batched_insert_pagination_and_configurable_limit(
        self, obs_chain_env, monkeypatch
    ):
        client = obs_chain_env["client"]
        op = obs_chain_env["auth"]("operator")
        viewer = obs_chain_env["auth"]("viewer")

        total_target = 13620
        base = REAL_TASK_CONFIGS_OBS.rstrip("/") + "/"
        ls_lines = ["Folder list:", base, "Object list:"]
        for i in range(1, total_target + 1):
            ls_lines.append(f"{base}fe_sim_{i:05d}.json")
            ls_lines.append("    2026-12-21T09:00:00Z  1.2KB  standard")
        big_ls_stdout = "\n".join(ls_lines) + "\n"

        async def fake_big_ls(prefix: str, timeout: int):
            return 0, big_ls_stdout, ""

        chain_obs_loader.set_obs_ls_runner(fake_big_ls)

        # 1) Preview 13,620 cases
        prev = client.post(
            "/api/chains/obs-cases/preview",
            json={
                "task_configs_obs": REAL_TASK_CONFIGS_OBS,
                "skills_obs": REAL_SKILLS_OBS,
                "agents_obs": REAL_AGENTS_OBS,
                "environments_obs": REAL_ENVIRONMENTS_OBS,
                "preview_limit": 5,
            },
            headers=viewer,
        )
        assert prev.status_code == 200, prev.text
        pjson = prev.json()
        assert pjson["total_cases"] == total_target
        assert pjson["effective_cases"] == total_target
        assert pjson["within_limit"] is True
        assert len(pjson["sample_cases"]) == 5

        # 2) Create full 13,620-case batch & assert fast batched persistence
        t0 = time.monotonic()
        create_resp = client.post(
            "/api/chains",
            json={
                "name": "261221_frontend_simulation_13620_lego_dsv41f",
                "description": "潘嘉铖 2026.12.22 全量 13620 题测试",
                "specialty": "frontend",
                "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/chains/261221_frontend_13620",
                "task_configs_obs": REAL_TASK_CONFIGS_OBS,
                "skills_obs": REAL_SKILLS_OBS,
                "agents_obs": REAL_AGENTS_OBS,
                "environments_obs": REAL_ENVIRONMENTS_OBS,
                "stages": _minimal_lego_stages(),
                "auto_start": False,
            },
            headers=op,
        )
        elapsed = time.monotonic() - t0
        assert create_resp.status_code == 200, create_resp.text
        assert elapsed < 15.0, f"Creating 13,620 cases took too long: {elapsed:.2f}s"

        batch = create_resp.json()
        bid = batch["id"]
        assert batch["total_cases"] == total_target
        assert batch["funnel"][0]["total"] == total_target
        assert batch["funnel"][0]["pending"] == total_target

        # Zero flooding of HIVE top-level task_instances table
        with db.get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) AS c FROM task_instances").fetchone()["c"] == 0
            assert conn.execute("SELECT COUNT(*) AS c FROM chain_cases WHERE batch_id = ?", (bid,)).fetchone()["c"] == total_target
            # cases_json kept lightweight on chain_batches row
            raw_cjson = conn.execute("SELECT cases_json FROM chain_batches WHERE id = ?", (bid,)).fetchone()["cases_json"]
            assert len(json.loads(raw_cjson)) <= 200

        # 3) Server-side pagination across 13,620 cases (page 1, last page 273, large page size 500, search)
        p1 = client.get(f"/api/chains/{bid}/cases", params={"limit": 50, "page": 1}, headers=viewer).json()
        assert p1["total"] == total_target
        assert p1["limit"] == 50
        assert p1["offset"] == 0
        assert p1["page"] == 1
        assert len(p1["items"]) == 50
        assert p1["items"][0]["case_id"] == "fe_sim_00001"
        assert p1["items"][-1]["case_id"] == "fe_sim_00050"

        # Last page: 272 * 50 = 13600 -> 20 remaining items
        p_last = client.get(f"/api/chains/{bid}/cases", params={"limit": 50, "page": 273}, headers=viewer).json()
        assert p_last["total"] == total_target
        assert len(p_last["items"]) == 20
        assert p_last["items"][0]["case_id"] == "fe_sim_13601"
        assert p_last["items"][-1]["case_id"] == "fe_sim_13620"

        # Max page size 500 works cleanly (chunked IN query)
        p500 = client.get(f"/api/chains/{bid}/cases", params={"limit": 500, "offset": 1000}, headers=viewer).json()
        assert p500["total"] == total_target
        assert len(p500["items"]) == 500
        assert p500["items"][0]["case_id"] == "fe_sim_01001"

        # Exact search + single case detail direct lookup
        qres = client.get(f"/api/chains/{bid}/cases", params={"q": "fe_sim_13620"}, headers=viewer).json()
        assert qres["total"] == 1
        assert qres["items"][0]["case_id"] == "fe_sim_13620"

        detail = client.get(f"/api/chains/{bid}/cases/fe_sim_13620", headers=viewer)
        assert detail.status_code == 200, detail.text
        djson = detail.json()
        assert djson["case_id"] == "fe_sim_13620"
        assert djson["task_config_obs"] == f"{base}fe_sim_13620.json"
        assert djson["obs_inputs"]["environments_obs"] == REAL_ENVIRONMENTS_OBS

        # 4) Configurable CHAIN_MAX_CASES limit enforcement
        monkeypatch.setenv("CHAIN_MAX_CASES", "1000")
        assert chain_contracts.get_max_chain_cases() == 1000
        r_over = client.post(
            "/api/chains",
            json={
                "name": "over-configured-limit",
                "task_configs_obs": REAL_TASK_CONFIGS_OBS,
                "stages": _minimal_lego_stages(),
                "auto_start": False,
            },
            headers=op,
        )
        assert r_over.status_code == 400
        assert "1000" in r_over.json()["detail"]

        # Same 13,620 source passes when sample_limit <= 1000
        r_sampled_ok = client.post(
            "/api/chains",
            json={
                "name": "sampled-within-limit",
                "task_configs_obs": REAL_TASK_CONFIGS_OBS,
                "sample_limit": 20,
                "stages": _minimal_lego_stages(),
                "auto_start": False,
            },
            headers=op,
        )
        assert r_sampled_ok.status_code == 200
        assert r_sampled_ok.json()["total_cases"] == 20

    def test_legacy_input_modes_remain_compatible_and_unbounded_past_500(self, obs_chain_env):
        client = obs_chain_env["client"]
        op = obs_chain_env["auth"]("operator")

        # 1) Explicit cases mode
        r1 = client.post(
            "/api/chains",
            json={
                "name": "legacy-explicit-cases",
                "stages": _minimal_lego_stages(),
                "cases": [{"case_id": "c-legacy-1", "prompt": "hi"}],
                "auto_start": False,
            },
            headers=op,
        )
        assert r1.status_code == 200
        assert r1.json()["total_cases"] == 1

        # 2) Pure synthetic case_count > 500 (old limit 200/500 removed)
        r2 = client.post(
            "/api/chains",
            json={
                "name": "legacy-case-count-650",
                "stages": _minimal_lego_stages(),
                "case_count": 650,
                "auto_start": False,
            },
            headers=op,
        )
        assert r2.status_code == 200
        assert r2.json()["total_cases"] == 650
        p2 = client.get(f"/api/chains/{r2.json()['id']}/cases", params={"limit": 100, "page": 7}, headers=op).json()
        assert p2["total"] == 650
        assert len(p2["items"]) == 50
        assert p2["items"][-1]["case_id"] == "case-650"

    def test_team283_single_stage_produce_and_verify_chain_with_obs_qc_and_invite_codes(self, obs_chain_env):
        """TEAM-283: verify HIVE POST /api/chains accepts 1-stage produce_and_verify payload compiled from QC."""
        client = obs_chain_env["client"]
        op = obs_chain_env["auth"]("operator")

        fake_ls_out = "\n".join([
            f"{REAL_TASK_CONFIGS_OBS}task_001.json   2026-12-22T01:00:00Z   1.2KB",
            f"{REAL_TASK_CONFIGS_OBS}task_002.json   2026-12-22T01:00:00Z   1.5KB",
            f"{REAL_TASK_CONFIGS_OBS}task_003.json   2026-12-22T01:00:00Z   1.1KB",
        ])

        async def fake_ls(_prefix: str, _timeout: int):
            return 0, fake_ls_out, ""

        chain_obs_loader.set_obs_ls_runner(fake_ls)

        payload = {
            "name": "team283-single-stage-qc",
            "description": "模板 #303 (普通批跑含质检) | 单阶段质检流式链",
            "specialty": "frontend",
            "topology": "linear",
            "dataset_obs_path": REAL_TASK_CONFIGS_OBS,
            "task_configs_obs": REAL_TASK_CONFIGS_OBS,
            "skills_obs": REAL_SKILLS_OBS,
            "agents_obs": REAL_AGENTS_OBS,
            "environments_obs": REAL_ENVIRONMENTS_OBS,
            "runner_mode": "auto",
            "auto_start": False,
            "stages": [
                {
                    "node_id": "stage-1",
                    "name": "单阶段批跑与质检",
                    "execution_mode": "produce_and_verify",
                    "harness_type": "dsh",
                    "image_name": "registry.example/dsh:v1",
                    "sandbox_type": "linux",
                    "code_repo_id": None,
                    "model_slots": {
                        "main": {"id": "override-main-v2", "route": "template", "base_url": "http://198.51.100.1:8082/v1", "invite_code": "inv_main"},
                        "evaluator": {"id": "eval-m", "route": "template", "base_url": "http://198.51.100.2:8082/v1", "invite_code": "inv_eval"},
                        "simulator": {"id": "user-m", "route": "template", "base_url": "http://198.51.100.3:8082/v1", "invite_code": "inv_user"},
                    },
                    "queue_id": "",
                    "max_concurrency": 8,
                    "verifier_code_source": {
                        "source_type": "git",
                        "repo_url": "https://git.example.com/team/general-agent.git",
                        "tag": "release-20261222-qc",
                        "release_tag": "release-20261222-qc",
                        "subdir": "modules/03-trajectory-qa/qc_scripts",
                        "require_release_tag": False,
                    },
                    "verifier_config": {
                        "enabled": True,
                        "enable_rules": True,
                        "qc_source": "template_default",
                        "entrypoint": "rule_filter_v4_dsh_general.py",
                        "verifier_script": "rule_filter_v4_dsh_general.py",
                    },
                    "stage_params": {
                        "order": 0,
                        "config_template_id": 303,
                        "qc_source": "template_default",
                        "compiled_mode": "single_stage_qc_chain",
                        "model_invite_codes": {"main": "inv_main", "evaluator": "inv_eval", "user": "inv_user"},
                    },
                }
            ],
        }

        resp = client.post("/api/chains", json=payload, headers=op)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["id"].startswith("Chain-")
        assert data["stage_count"] == 1
        assert data["total_cases"] == 3
        assert data["task_configs_obs"] == REAL_TASK_CONFIGS_OBS.rstrip("/")
        assert data["skills_obs"] == REAL_SKILLS_OBS.rstrip("/")
        assert data["agents_obs"] == REAL_AGENTS_OBS.rstrip("/")
        assert data["environments_obs"] == REAL_ENVIRONMENTS_OBS.rstrip("/")

        st = data["stages"][0]
        assert st["execution_mode"] == "produce_and_verify"
        assert st["verifier_code_source"]["repo_url"] == "https://git.example.com/team/general-agent.git"
        assert st["verifier_code_source"]["tag"] == "release-20261222-qc"
        assert st["verifier_config"]["qc_source"] == "template_default"
        assert st["verifier_config"]["entrypoint"] == "rule_filter_v4_dsh_general.py"
        assert st["model_slots"]["main"]["invite_code"] == "inv_main"
        assert st["model_slots"]["evaluator"]["invite_code"] == "inv_eval"
        assert st["model_slots"]["simulator"]["invite_code"] == "inv_user"
        assert st["stage_params"]["model_invite_codes"]["main"] == "inv_main"


class TestSiblingObsAutoDiscovery:
    """TEAM-286 回归（Chain-20261223-011）：task_configs_obs 留空 environments_obs 时自动探测同级目录。"""

    def test_derive_parent_and_infer_sibling_for_user_dir(self):
        tc_obs = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/261221_frontend_simulation_13620_lego_dsv41f/task_configs"
        parent = chain_obs_loader.derive_obs_parent_dir(tc_obs)
        assert parent == "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/261221_frontend_simulation_13620_lego_dsv41f"
        # Bucket-top path must not infer bare bucket root
        assert chain_obs_loader.derive_obs_parent_dir("obs://bucket/task_configs") == ""

        inferred = chain_obs_loader.infer_sibling_obs_dir_for_user_dir(
            {"task_configs_obs": tc_obs},
            task_cfg_obs=f"{tc_obs}/1000_0_q1.json",
            user_rel_path="environments/rev-4bded2806b5b4a40bff4c0b77e4e9132/teacher/1000_0_q1",
        )
        assert inferred == f"{parent}/environments"

        # Also works when only per-case task_config_obs is provided
        inferred_from_case = chain_obs_loader.infer_sibling_obs_dir_for_user_dir(
            {},
            task_cfg_obs=f"{tc_obs}/1000_0_q1.json",
            user_rel_path="environments/rev-4bded2806b5b4a40bff4c0b77e4e9132/teacher/1000_0_q1",
        )
        assert inferred_from_case == f"{parent}/environments"

        # Path traversal must be rejected
        assert chain_obs_loader.infer_sibling_obs_dir_for_user_dir(
            {"task_configs_obs": tc_obs},
            user_rel_path="environments/../secret",
        ) == ""

    def test_preview_and_create_auto_discover_sibling_environments_without_overriding_explicit(self, obs_chain_env):
        client = obs_chain_env["client"]
        op = obs_chain_env["auth"]("operator")
        tc_obs = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/261221_frontend_simulation_13620_lego_dsv41f/task_configs"
        parent = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/261221_frontend_simulation_13620_lego_dsv41f"

        async def fake_ls(prefix: str, timeout: int):
            return 0, _format_obsutil_two_line(prefix, [("1000_0_q1.json", "3.17KB"), ("1000_1_q1.json", "3.45KB")]), ""

        async def fake_ls_dirs(prefix: str, timeout: int):
            assert prefix == parent + "/"
            out = (
                "Folder list:\n"
                f"{parent}/environments/\n"
                f"{parent}/task_configs/\n"
                f"{parent}/\n"
                "Folder number: 3\n"
                "File number: 0\n"
            )
            return 0, out, ""

        chain_obs_loader.set_obs_ls_runner(fake_ls)
        chain_obs_loader.set_obs_ls_dirs_runner(fake_ls_dirs)
        try:
            # 1) Preview with ONLY task_configs_obs -> auto-discovers sibling environments/
            r_prev = client.post(
                "/api/chains/obs-cases/preview",
                json={"task_configs_obs": tc_obs},
                headers=op,
            )
            assert r_prev.status_code == 200, r_prev.text
            prev = r_prev.json()
            assert prev["normalized_paths"]["environments_obs"] == f"{parent}/environments"
            assert prev["normalized_paths"]["skills_obs"] == ""
            assert prev["auto_discovered_obs_fields"] == ["environments_obs"]
            assert prev["obs_browser_urls"]["environments_obs"]

            # 2) Create batch with ONLY task_configs_obs -> persists auto-discovered environments_obs on batch & cases
            r_create = client.post(
                "/api/chains",
                json={
                    "name": "chain-011-sibling-auto-discover",
                    "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/chains/test-sibling-011",
                    "task_configs_obs": tc_obs,
                    "stages": _minimal_lego_stages(),
                    "auto_start": False,
                },
                headers=op,
            )
            assert r_create.status_code == 200, r_create.text
            batch = r_create.json()
            assert batch["environments_obs"] == f"{parent}/environments"
            assert batch["obs_inputs"]["auto_discovered_obs_fields"] == ["environments_obs"]

            cases_res = client.get(f"/api/chains/{batch['id']}/cases", headers=op)
            assert cases_res.status_code == 200
            items = cases_res.json()["items"]
            assert len(items) == 2
            assert items[0]["obs_inputs"]["environments_obs"] == f"{parent}/environments"

            # 3) Explicit environments_obs must NEVER be overwritten by sibling discovery
            custom_env = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/custom/environments"
            r_explicit = client.post(
                "/api/chains/obs-cases/preview",
                json={"task_configs_obs": tc_obs, "environments_obs": custom_env},
                headers=op,
            )
            assert r_explicit.status_code == 200, r_explicit.text
            assert r_explicit.json()["normalized_paths"]["environments_obs"] == custom_env
            assert r_explicit.json()["auto_discovered_obs_fields"] == []

            # 4) Failed obsutil ls -d is best-effort and never breaks preview
            async def fake_ls_dirs_err(prefix: str, timeout: int):
                return 1, "", "network timeout"

            chain_obs_loader.set_obs_ls_dirs_runner(fake_ls_dirs_err)
            r_fallback = client.post(
                "/api/chains/obs-cases/preview",
                json={"task_configs_obs": tc_obs},
                headers=op,
            )
            assert r_fallback.status_code == 200, r_fallback.text
            assert r_fallback.json()["normalized_paths"]["environments_obs"] == ""
            assert r_fallback.json()["auto_discovered_obs_fields"] == []
        finally:
            chain_obs_loader.set_obs_ls_dirs_runner(None)
