"""Regression & E2E verification suite for TEAM-294 (linked TEAM-274).

Covers:
1. P0 fix: ``HttpOmniEnvClient.exec_command`` NEVER retries ``httpx.ReadTimeout`` or
   ``HTTP 504`` (prevents blind re-execution / file-isolation overwrite), while still
   retrying pre-connect transient errors (``ConnectError`` / ``HTTP 503``).
2. Production ``:8087`` timeout alignment (>4h): ``DEFAULT_MAX_TTL_SECONDS = 36000`` (10h),
   ``DEFAULT_STAGE_TIMEOUT_SECONDS = 35400`` (~9.83h), ignoring stale 3600s/8000s values
   in default sandbox/harness YAMLs while honoring explicit ``timeout_seconds`` overrides.
3. Detached execution + live incremental logs: ``sandbox_id`` and live ``logs_text`` are
   exposed while ``status='running'`` (before stage exit), and real stage timeouts harvest
   live ``runner.out`` & partial trajectories BEFORE killing the remote process group and
   closing the sandbox (with ZERO re-execution).
4. ``claude-code`` native chain support: ``~/.claude/settings.json`` generation & upload,
   stripping ``/v1`` from ``ANTHROPIC_BASE_URL`` even for ``deepseek-v4.1-flash-1017``,
   zero secret leakage in summaries/receipts.
5. Full local ``cc_mock_server.mjs`` end-to-end verification:
   config template compilation (``1201_frontned_lite_app_tasks_904_claude-code_deepseek``
   sampled 2 cases) -> real detached ``hive_sandbox`` talking live to ``cc_mock_server.mjs``
   (Anthropic ``/v1/messages`` SSE + OpenAI ``/v1/chat/completions``) -> REAL inline Verifier
   ``rule_filter_v4_1025_cc_general.py`` (all 19 rules) ``pass`` -> REAL ``uuid_map`` archive.
"""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

_HERE = Path(__file__).resolve()
REPO_ROOT = _HERE.parents[5] if len(_HERE.parents) > 5 else _HERE.parents[2]
PLATFORM_DIR = Path(__file__).resolve().parents[1]
QC_SUBMIT_DIR = REPO_ROOT / "modules" / "03-trajectory-qa" / "qc_orchestrator" / "qc_submit"
QC_SCRIPTS_DIR = REPO_ROOT / "modules" / "03-trajectory-qa" / "qc_scripts"
CC_MOCK_SCRIPT = REPO_ROOT / "modules" / "02-batch-run" / "llm_mock_server" / "cc_mock_server.mjs"

for p in (str(PLATFORM_DIR), str(QC_SUBMIT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from api.core import database as db  # noqa: E402
from api.services import chain_archive, chain_executor, chain_hive_sandbox, chain_obs_uploader, chain_scheduler  # noqa: E402
import chain_template_compiler  # noqa: E402

# Reuse the fixture & FakeOmniEnvCluster from test_chain_hive_sandbox_obs
from test.test_chain_hive_sandbox_obs import _FakeOmniEnvCluster, _wait_batch, hive_chain_env  # noqa: E402,F401


def _make_minimal_bundle(**overrides: Any) -> chain_hive_sandbox.ResolvedSandboxBundle:
    base = dict(
        sandbox_type="linux",
        sandbox_key="x86_cpu",
        sandbox_namespace="omni-env-default-worker",
        cluster_id="internal-green-prod-worker-2",
        architecture="x86",
        image="swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
        resources={"cpu_request": "2", "cpu_limit": "3", "memory_request": "4Gi", "memory_limit": "6Gi"},
        lease_ttl_seconds=900,
        max_ttl_seconds=36000,
        wait_timeout_seconds=1200,
        controlplane_base_url="http://127.0.0.1:19999",
        controlplane_api_key="test-cp-key",
        dataplane_proxy_url="",
        controlplane_proxy_url="",
        no_proxy="",
        env=[],
        s3_uploader_script="/home/ma-user/obsutil/obsutil",
        s3_download_script="/home/ma-user/obsutil/obsutil",
        s3_bucket_name="obs://s3-asset-b-hd-cce-aifm-nlp-exp",
        dsh_settings={},
        user_proxy_model={},
        suffix_api_keys=False,
    )
    base.update(overrides)
    return chain_hive_sandbox.ResolvedSandboxBundle(**base)


class TestTeam294ReadTimeoutAndTimeoutAlignment:
    """Verify ReadTimeout/504 never re-executes and timeout defaults align with production :8087 (>4h)."""

    def test_exec_command_never_retries_on_read_timeout_and_maps_stage_exec_timeout(self):
        exec_hits: list[float] = []
        unblock = threading.Event()

        class SlowDPHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                exec_hits.append(time.monotonic())
                unblock.wait(timeout=5.0)
                body = json.dumps({"response": {"exit_code": 0, "stdout": "late"}}).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), SlowDPHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            client = chain_hive_sandbox.HttpOmniEnvClient(_make_minimal_bundle())
            client.sandbox_id = "sbx-rt-test"
            client.cluster_ingress_addr = f"http://127.0.0.1:{srv.server_address[1]}"

            # Pass negative timeout offset trick? httpx timeout = float(timeout) + 30.0.
            # Instead monkeypatch dp_client post timeout or pass timeout=-29? Let's subclass / wrap dp.post timeout.
            async def _run():
                dp = client._ensure_dp_client()
                orig_post = dp.post

                async def short_post(url, **kwargs):
                    kwargs["timeout"] = 0.25
                    return await orig_post(url, **kwargs)

                dp.post = short_post  # type: ignore[method-assign]
                try:
                    with pytest.raises(chain_hive_sandbox.HiveSandboxError) as exc_info:
                        await client.exec_command(["python3", "non_idempotent.py"], timeout=10)
                    assert exc_info.value.error_code == "STAGE_EXEC_TIMEOUT"
                finally:
                    await client.close()

            asyncio.run(_run())
            # CRITICAL P0 INVARIANT: command was sent EXACTLY ONCE (never re-executed on ReadTimeout!)
            assert len(exec_hits) == 1
        finally:
            unblock.set()
            srv.shutdown()
            srv.server_close()

    def test_exec_command_never_retries_504_but_retries_503_preconnect_transient(self):
        calls_504 = 0
        calls_503 = 0

        class StatusDPHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                nonlocal calls_504, calls_503
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                argv = ((body.get("args") or {}).get("argv") or [])
                if argv == ["trigger_504"]:
                    calls_504 += 1
                    self.send_response(504)
                    self.end_headers()
                    self.wfile.write(b"gateway timeout")
                    return
                if argv == ["trigger_503_then_ok"]:
                    calls_503 += 1
                    if calls_503 == 1:
                        self.send_response(503)
                        self.end_headers()
                        self.wfile.write(b"service unavailable")
                        return
                    raw = json.dumps({"response": {"exit_code": 0, "stdout": "recovered"}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), StatusDPHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            async def _run():
                client = chain_hive_sandbox.HttpOmniEnvClient(_make_minimal_bundle())
                client.sandbox_id = "sbx-status-test"
                client.cluster_ingress_addr = f"http://127.0.0.1:{srv.server_address[1]}"
                try:
                    with pytest.raises(chain_hive_sandbox.HiveSandboxError) as exc_info:
                        await client.exec_command(["trigger_504"], timeout=30)
                    assert exc_info.value.error_code == "STAGE_EXEC_TIMEOUT"

                    ok = await client.exec_command(["trigger_503_then_ok"], timeout=30)
                    assert ok.exit_code == 0
                    assert ok.stdout == "recovered"
                finally:
                    await client.close()

            asyncio.run(_run())
            assert calls_504 == 1
            assert calls_503 == 2
        finally:
            srv.shutdown()
            srv.server_close()

    def test_timeout_defaults_align_with_prod_8087_ignoring_stale_yaml_ttl(self, hive_chain_env):
        # Insert a stale default-linux sandbox_config (8000s like hive-1219 linux_1.yaml)
        # and a stale claude-code default harness (3600s like hive-1219 harness-4)
        sdir = hive_chain_env["settings_dir"]
        (sdir / "sandbox" / "linux_1.yaml").write_text(
            "sandbox:\n  x86_cpu:\n    lease_ttl_seconds: 900\n    max_ttl_second: 8000\n",
            encoding="utf-8",
        )
        cc_dir = sdir / "harness" / "claude-code" / "harness-4" / "默认"
        cc_dir.mkdir(parents=True, exist_ok=True)
        (cc_dir / "config.yaml").write_text(
            "sandbox:\n  x86_cpu:\n    ttl_seconds: 3600\n",
            encoding="utf-8",
        )
        (cc_dir / "cc_settings.json").write_text(
            json.dumps({
                "env": {
                    "ANTHROPIC_BASE_URL": "http://llm-proxy.example.internal:8084",
                    "ANTHROPIC_AUTH_TOKEN": "short",
                    "ANTHROPIC_MODEL": "claude-opus-4-7",
                }
            }),
            encoding="utf-8",
        )
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO sandbox_configs (id, name, sandbox_type, sandbox_key, file, is_default, enabled) "
                "VALUES (1, 'default-linux', 'linux', 'x86_cpu', 'linux_1.yaml', 1, 1)"
            )
            conn.execute(
                "INSERT INTO harness_configs (id, name, harness_type, harness_dir, is_default) "
                "VALUES (4, 'claude-code_默认', 'claude-code', 'harness/claude-code/harness-4', 1)"
            )
            conn.execute(
                "INSERT INTO harness_config_versions (id, config_id, version, status) "
                "VALUES (4, 4, '默认', 'published')"
            )

        ctx = chain_executor.StageExecutionContext(
            batch_id="Chain-20261222-T294",
            case_id="lite_app_1201_100_q1",
            stage_index=0,
            node_id="stage-1",
            attempt=1,
            execution_mode="produce_and_verify",
            harness_type="claude-code",
            specialty="frontend",
            obs_root="obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-294",
            stage_obs_uri="obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-294/tasks/lite_app_1201_100_q1/stage-1/attempt-001/",
            traj_uuid="u-t294",
            image_name="swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
            sandbox_type="linux",
            sandbox_config_id=None,
            code_repo_id=None,
            batch_code_source={},
            verifier_code_source={},
            model_slots={
                "main": {
                    "id": "deepseek-v4.1-flash-1017",
                    "base_url": "http://llm-gateway.example.internal:8082/v1",
                    "route": "template",
                    "secret_ref": "env:TEST_CC_MAIN_KEY",
                },
                "evaluator": {
                    "id": "deepseek-v4.1-flash-1017",
                    "base_url": "http://llm-gateway.example.internal:8082/v1",
                    "route": "template",
                    "secret_ref": "env:TEST_CC_MAIN_KEY",
                },
                "simulator": {
                    "id": "gemini-3.5-flash",
                    "base_url": "http://llm-gateway.example.internal:8082/v1",
                    "route": "template",
                    "secret_ref": "env:TEST_CC_SIM_KEY",
                },
            },
            queue_id="",
            verifier_config={"enable_rules": True},
            stage_params={},
            input_spec={},
            upstream_context={},
            runner_mode="hive_sandbox",
        )
        os.environ["TEST_CC_MAIN_KEY"] = "mock-cc-main-secret-1234567890"
        os.environ["TEST_CC_SIM_KEY"] = "mock-cc-sim-secret-1234567890"
        try:
            bundle = chain_hive_sandbox.resolve_stage_sandbox_bundle(ctx)
            timeout_sec, eff_ttl = chain_hive_sandbox.resolve_stage_timeout_seconds(
                ctx.stage_params, max_ttl_seconds=bundle.max_ttl_seconds
            )
            # Production :8087 parity: 10h TTL (36000s), 9h50m stage timeout (35400s, >4h!)
            assert bundle.max_ttl_seconds == 36000
            assert eff_ttl == 36000
            assert timeout_sec == 35400
            assert timeout_sec > 4 * 3600

            # Explicit override still honored
            t_custom, ttl_custom = chain_hive_sandbox.resolve_stage_timeout_seconds(
                {"timeout_seconds": 7200}, max_ttl_seconds=bundle.max_ttl_seconds
            )
            assert t_custom == 7200
            assert ttl_custom >= 7800

            # Claude Code settings: strips /v1 for main & evaluator even on DeepSeek model, keeps /v1 on simulator
            assert bundle.harness_type == "claude-code"
            assert bundle.cc_settings["env"]["ANTHROPIC_BASE_URL"] == "http://llm-gateway.example.internal:8082"
            assert bundle.cc_settings["env"]["ANTHROPIC_MODEL"] == "deepseek-v4.1-flash-1017"
            assert bundle.cc_settings["env"]["ANTHROPIC_SMALL_FAST_MODEL"] == "deepseek-v4.1-flash-1017"
            assert bundle.cc_settings["env"]["API_TIMEOUT_MS"] == 18000000
            assert bundle.user_proxy_model["main"]["base_url"] == "http://llm-gateway.example.internal:8082"
            assert bundle.user_proxy_model["evaluator"]["base_url"] == "http://llm-gateway.example.internal:8082"
            assert bundle.user_proxy_model["user_simulator"]["base_url"] == "http://llm-gateway.example.internal:8082/v1"

            # Zero plaintext secret leakage in sanitized summary
            summary = bundle.sanitized_summary()
            dumped = json.dumps(summary, ensure_ascii=False)
            assert summary["cc_settings_configured"] is True
            assert summary["cc_base_url"] == "http://llm-gateway.example.internal:8082"
            assert "mock-cc-main-secret" not in dumped
            assert "mock-cc-sim-secret" not in dumped
        finally:
            os.environ.pop("TEST_CC_MAIN_KEY", None)
            os.environ.pop("TEST_CC_SIM_KEY", None)


class TestTeam294DetachedLiveLogsAndTimeoutEvidence:
    """Verify detached execution streams live logs while running and preserves timeout evidence without retry."""

    def test_detached_live_logs_visible_while_running(self, hive_chain_env, tmp_path: Path, monkeypatch):
        cluster = _FakeOmniEnvCluster(tmp_path / "cluster_live")
        cluster.start()
        monkeypatch.setenv("OMNI_ENV_CONTROLPLANE_URL", cluster.cp_url)
        monkeypatch.setenv("OMNI_ENV_API_KEY", "test-cp-runtime-key")
        monkeypatch.setenv("CHAIN_OBS_UPLOAD", "disabled")
        monkeypatch.setenv("CHAIN_DETACHED_POLL_INTERVAL_SECONDS", "0.15")

        # Streaming produce command that emits live progress lines across ~1.5s then succeeds
        stream_script = tmp_path / "stream_producer.py"
        stream_script.write_text(
            "import json, os, sys, time\n"
            "from pathlib import Path\n"
            "print('LIVE_PROGRESS_STEP_1 starting work', flush=True)\n"
            "time.sleep(0.8)\n"
            "print('LIVE_PROGRESS_STEP_2 generating artifact', flush=True)\n"
            "time.sleep(0.8)\n"
            "rdir = Path(os.environ['CHAIN_ROLLOUT_DIR'])\n"
            "rdir.mkdir(parents=True, exist_ok=True)\n"
            "(rdir / 'trajectory.json').write_text(json.dumps({\n"
            "  'messages': [{'role': 'user', 'content': 'hi'}, {'role': 'assistant', 'content': 'done'}]\n"
            "}), encoding='utf-8')\n"
            "print('LIVE_PROGRESS_STEP_3 done', flush=True)\n",
            encoding="utf-8",
        )

        try:
            client = hive_chain_env["client"]
            headers = hive_chain_env["headers"]
            resp = client.post(
                "/api/chains",
                json={
                    "name": "脱离执行实时增量日志测试",
                    "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-294/live-logs",
                    "runner_mode": "hive_sandbox",
                    "auto_start": True,
                    "stages": [
                        {
                            "node_id": "s1",
                            "execution_mode": "produce_only",
                            "stage_params": {
                                "produce_command": [sys.executable, str(stream_script)],
                                "poll_interval_seconds": 0.15,
                                "obs_upload_mode": "disabled",
                            },
                        }
                    ],
                    "case_ids": ["case-live-1"],
                },
                headers=headers,
            )
            assert resp.status_code == 200, resp.text
            batch_id = resp.json()["id"]

            saw_running_sandbox_id = ""
            saw_running_live_log = False
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                lres = client.get(f"/api/chains/{batch_id}/cases/case-live-1/stages/0/logs", headers=headers)
                if lres.status_code == 200:
                    ldoc = lres.json()
                    run_st = (ldoc.get("run") or {}).get("status")
                    sbx_id = (ldoc.get("run") or {}).get("sandbox_id") or ""
                    logs_txt = ldoc.get("logs") or ""
                    if run_st == "running":
                        if sbx_id:
                            saw_running_sandbox_id = sbx_id
                        if "LIVE_PROGRESS_STEP_1" in logs_txt or "[hive-sandbox] DETACHED_STARTED" in logs_txt:
                            saw_running_live_log = True
                    if run_st in ("pass", "reject", "error"):
                        break
                time.sleep(0.12)

            done = _wait_batch(client, headers, batch_id, timeout=20.0)
            assert done["status"] == "completed"
            assert done["case_counts"]["completed"] == 1
            assert saw_running_sandbox_id != ""
            assert saw_running_live_log is True
            assert set(cluster.closed_ids) == set(cluster.created_ids)
        finally:
            cluster.stop()

    def test_detached_timeout_preserves_evidence_and_never_reexecutes(self, hive_chain_env, tmp_path: Path, monkeypatch):
        cluster = _FakeOmniEnvCluster(tmp_path / "cluster_timeout")
        cluster.start()
        monkeypatch.setenv("OMNI_ENV_CONTROLPLANE_URL", cluster.cp_url)
        monkeypatch.setenv("OMNI_ENV_API_KEY", "test-cp-runtime-key")
        monkeypatch.setenv("CHAIN_OBS_UPLOAD", "disabled")
        monkeypatch.setenv("CHAIN_DETACHED_POLL_INTERVAL_SECONDS", "0.15")

        invocations_file = tmp_path / "invocations.log"
        slow_script = tmp_path / "slow_producer.py"
        slow_script.write_text(
            "import json, os, time\n"
            "from pathlib import Path\n"
            f"with open({str(invocations_file)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write('started\\n')\n"
            "print('HALFWAY_TURN_1 live output before timeout', flush=True)\n"
            "batch_dir = Path(os.environ.get('BATCH_CODE_DIR') or '.')\n"
            "tdir = batch_dir / 'logs' / 'trajectories' / 'run_partial'\n"
            "tdir.mkdir(parents=True, exist_ok=True)\n"
            "(tdir / 'partial.json').write_text(json.dumps({'turns': [{'turn': 1, 'agent_content': 'halfway'}]}), encoding='utf-8')\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )

        try:
            client = hive_chain_env["client"]
            headers = hive_chain_env["headers"]
            resp = client.post(
                "/api/chains",
                json={
                    "name": "脱离执行超时现场回收且不重执行测试",
                    "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-294/timeout-evidence",
                    "runner_mode": "hive_sandbox",
                    "auto_start": True,
                    "stages": [
                        {
                            "node_id": "s1",
                            "execution_mode": "produce_only",
                            "stage_params": {
                                "produce_command": [sys.executable, str(slow_script)],
                                "timeout_seconds": 2,
                                "poll_interval_seconds": 0.15,
                                "obs_upload_mode": "disabled",
                            },
                        }
                    ],
                    "case_ids": ["case-timeout-1"],
                },
                headers=headers,
            )
            assert resp.status_code == 200, resp.text
            batch_id = resp.json()["id"]

            done = _wait_batch(client, headers, batch_id, timeout=20.0)
            assert done["status"] == "completed"
            assert done["case_counts"]["failed"] == 1

            # CRITICAL: executed EXACTLY ONCE (never blindly re-executed!)
            assert invocations_file.read_text(encoding="utf-8").splitlines() == ["started"]

            logs = client.get(f"/api/chains/{batch_id}/cases/case-timeout-1/stages/0/logs", headers=headers).json()
            assert logs["run"]["error_code"] == "STAGE_EXEC_TIMEOUT"
            assert logs["run"]["sandbox_released"] is True
            assert "HALFWAY_TURN_1 live output before timeout" in (logs["logs"] or "")

            # Verify harvested live runner.out AND partial trajectory were preserved locally BEFORE closing sandbox!
            artifact_paths = {a["path"] for a in logs["artifacts"]}
            assert "runner.out" in artifact_paths
            assert "partial_trajectories/run_partial/partial.json" in artifact_paths
            assert set(cluster.closed_ids) == set(cluster.created_ids)
        finally:
            cluster.stop()


class TestTeam294LiveCcMockServerE2E:
    """Full end-to-end verification using real ``cc_mock_server.mjs`` + 904-task schema + real CC rule Verifier + ``uuid_map`` archive."""

    def test_e2e_template_compile_cc_mock_inline_verifier_pass_and_uuid_map_archive(
        self, hive_chain_env, tmp_path: Path, monkeypatch
    ):
        assert CC_MOCK_SCRIPT.is_file(), f"missing {CC_MOCK_SCRIPT}"
        assert (QC_SCRIPTS_DIR / "dsh_posthandle" / "20261112" / "rule_filter_v4_1025_cc_general.py").is_file()

        # 1) Start REAL Node.js cc_mock_server.mjs on an ephemeral localhost port
        mock_api_key = "mock-cc-local-key-0123456789"
        mock_proc = subprocess.Popen(
            ["node", str(CC_MOCK_SCRIPT), "--host", "127.0.0.1", "--port", "0", "--api-key", mock_api_key],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert mock_proc.stdout is not None
        ready_line = mock_proc.stdout.readline()
        ready_info = json.loads(ready_line)
        assert ready_info["type"] == "ready"
        mock_base_url = ready_info["baseURL"]  # http://127.0.0.1:<port> (no /v1)

        cluster = _FakeOmniEnvCluster(tmp_path / "cluster_cc_mock_e2e")
        cluster.start()
        monkeypatch.setenv("OMNI_ENV_CONTROLPLANE_URL", cluster.cp_url)
        monkeypatch.setenv("OMNI_ENV_API_KEY", "test-cp-runtime-key")
        monkeypatch.setenv("CHAIN_OBS_UPLOAD", "disabled")
        monkeypatch.setenv("CHAIN_DETACHED_POLL_INTERVAL_SECONDS", "0.15")
        monkeypatch.setenv("TEST_CC_MOCK_KEY", mock_api_key)
        monkeypatch.setenv(
            "HIVE_CHAIN_ARCHIVE_ALLOWED_PREFIXES",
            "obs://s3-asset-b-hd-cce-aifm-nlp-exp/archive/team274_cc_mock_e2e",
        )

        # Build authentic 2-case fixture modeled on 1201_frontned_lite_app_tasks_904_claude-code_deepseek
        cases_dir = tmp_path / "cc_904_sample"
        cases_dir.mkdir(parents=True, exist_ok=True)
        sampled_tasks = {
            "lite_app_1201_100_q1": "我想用网页设几组闹钟，可以给每一组挑张风景图，从列表里分清早起和午休的。",
            "lite_app_1201_101_q1": "做个球赛网页计分板，支持点击加分和赛前倒数。",
        }
        task_cfg_paths: dict[str, Path] = {}
        for cid, qtext in sampled_tasks.items():
            cfg_p = cases_dir / f"{cid}.json"
            cfg_p.write_text(
                json.dumps({
                    "system": {"platform": ["linux"], "python": "3.12", "tools": []},
                    "gateway_timeout": 28800,
                    "simulator_config": "configs/user_proxy_model.json",
                    "input_dir": {
                        "skill_dir": "skills",
                        "agent_dir": "agents",
                        "user_dir": {"path": f"environments/{cid}", "profile_file": "user_profile.json", "map_file": None},
                    },
                    "agents": [
                        {"name": "main", "skills": [], "config": ["TOOLS.md"]},
                        {"name": "evaluator", "skills": ["verify-frontend"], "config": ["TOOLS.md"]},
                    ],
                    "queries": [
                        {
                            "agent_name": "main",
                            "text": qtext,
                            "use_simulator": True,
                            "session_name": "query1",
                            "timeout": 28800,
                            "evaluate": {"agent_name": "evaluator", "eval_step": 1, "to_simulator": True},
                        }
                    ],
                }, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            task_cfg_paths[cid] = cfg_p

        # Real local CC protocol driver executed inside sandbox: reads uploaded ~/.claude/settings.json &
        # configs/user_proxy_model.json, executes live Anthropic /v1/messages SSE loop (Write -> Read -> Final)
        # + Anthropic evaluator + OpenAI /v1/chat/completions simulator against the real cc_mock_server.mjs!
        cc_driver = tmp_path / "run_cc_against_mock.py"
        cc_driver.write_text(
            "import json, os, sys, urllib.request\n"
            "from pathlib import Path\n"
            "\n"
            "cc_cfg = json.loads((Path.home() / '.claude' / 'settings.json').read_text(encoding='utf-8'))\n"
            "cc_env = cc_cfg['env']\n"
            "assert not cc_env['ANTHROPIC_BASE_URL'].endswith('/v1'), f'bad ANTHROPIC_BASE_URL: {cc_env}'\n"
            "proxy_cfg = json.loads((Path(os.environ['BATCH_CODE_DIR']) / 'configs' / 'user_proxy_model.json').read_text(encoding='utf-8'))\n"
            "assert proxy_cfg['user_simulator']['base_url'].endswith('/v1')\n"
            "task_doc = json.loads(Path(os.environ['CHAIN_TASK_CONFIG_PATH']).read_text(encoding='utf-8'))\n"
            "query_text = task_doc['queries'][0]['text']\n"
            "\n"
            "def post_json(url, payload, headers):\n"
            "    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))\n"
            "    req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')\n"
            "    with opener.open(req, timeout=15) as resp:\n"
            "        return resp.status, resp.read().decode('utf-8')\n"
            "\n"
            "cc_tools = [\n"
            "    {'name': 'Write', 'input_schema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}, 'content': {'type': 'string'}}}},\n"
            "    {'name': 'Read', 'input_schema': {'type': 'object', 'properties': {'file_path': {'type': 'string'}}}},\n"
            "]\n"
            "anth_headers = {'Content-Type': 'application/json', 'x-api-key': cc_env['ANTHROPIC_AUTH_TOKEN']}\n"
            "anth_url = cc_env['ANTHROPIC_BASE_URL'].rstrip('/') + '/v1/messages'\n"
            "ws_dir = Path(os.environ['CHAIN_ROLLOUT_DIR']) / 'workspace'\n"
            "ws_dir.mkdir(parents=True, exist_ok=True)\n"
            "anth_msgs = [{'role': 'user', 'content': query_text}]\n"
            "openai_traj = [{'role': 'user', 'content': query_text}]\n"
            "\n"
            "# Step 0: streaming SSE Write tool_use\n"
            "st0, sse0 = post_json(anth_url, {'model': cc_env['ANTHROPIC_MODEL'], 'stream': True, 'tools': cc_tools, 'messages': anth_msgs}, anth_headers)\n"
            "assert st0 == 200 and 'event: message_stop' in sse0\n"
            "# Step 0 JSON parse for deterministic tool execution\n"
            "st0j, raw0 = post_json(anth_url, {'model': cc_env['ANTHROPIC_MODEL'], 'stream': False, 'tools': cc_tools, 'messages': anth_msgs}, anth_headers)\n"
            "doc0 = json.loads(raw0)\n"
            "tu0 = next(b for b in doc0['content'] if b['type'] == 'tool_use')\n"
            "txt0 = ''.join(b.get('text','') for b in doc0['content'] if b['type'] == 'text')\n"
            "(ws_dir / tu0['input']['file_path']).write_text(tu0['input']['content'], encoding='utf-8')\n"
            "print(f'[cc-mock-driver] step0 tool={tu0[\"name\"]} wrote {tu0[\"input\"][\"file_path\"]}', flush=True)\n"
            "anth_msgs.append({'role': 'assistant', 'content': doc0['content']})\n"
            "anth_msgs.append({'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': tu0['id'], 'content': 'wrote index.html successfully'}]})\n"
            "openai_traj.append({'role': 'assistant', 'content': txt0, 'tool_calls': [{'id': tu0['id'], 'type': 'function', 'function': {'name': tu0['name'], 'arguments': json.dumps(tu0['input'], ensure_ascii=False)}}]})\n"
            "openai_traj.append({'role': 'tool', 'tool_call_id': tu0['id'], 'name': tu0['name'], 'content': 'wrote index.html successfully'})\n"
            "\n"
            "# Step 1: Read tool_use\n"
            "st1, raw1 = post_json(anth_url, {'model': cc_env['ANTHROPIC_MODEL'], 'stream': False, 'tools': cc_tools, 'messages': anth_msgs}, anth_headers)\n"
            "doc1 = json.loads(raw1)\n"
            "tu1 = next(b for b in doc1['content'] if b['type'] == 'tool_use')\n"
            "txt1 = ''.join(b.get('text','') for b in doc1['content'] if b['type'] == 'text')\n"
            "read_back = (ws_dir / tu1['input']['file_path']).read_text(encoding='utf-8')\n"
            "print(f'[cc-mock-driver] step1 tool={tu1[\"name\"]} bytes={len(read_back)}', flush=True)\n"
            "anth_msgs.append({'role': 'assistant', 'content': doc1['content']})\n"
            "anth_msgs.append({'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': tu1['id'], 'content': read_back[:200]}]})\n"
            "openai_traj.append({'role': 'assistant', 'content': txt1, 'tool_calls': [{'id': tu1['id'], 'type': 'function', 'function': {'name': tu1['name'], 'arguments': json.dumps(tu1['input'], ensure_ascii=False)}}]})\n"
            "openai_traj.append({'role': 'tool', 'tool_call_id': tu1['id'], 'name': tu1['name'], 'content': read_back[:200]})\n"
            "\n"
            "# Step 2: Final assistant answer\n"
            "st2, raw2 = post_json(anth_url, {'model': cc_env['ANTHROPIC_MODEL'], 'stream': False, 'tools': cc_tools, 'messages': anth_msgs}, anth_headers)\n"
            "doc2 = json.loads(raw2)\n"
            "final_txt = ''.join(b.get('text','') for b in doc2['content'] if b['type'] == 'text')\n"
            "openai_traj.append({'role': 'assistant', 'content': final_txt})\n"
            "\n"
            "# Evaluator call via Anthropic /v1/messages\n"
            "ev_cfg = proxy_cfg['evaluator']\n"
            "ev_url = ev_cfg['base_url'].rstrip('/') + '/v1/messages'\n"
            "st_ev, raw_ev = post_json(ev_url, {'model': ev_cfg['model'], 'system': 'You are an evaluator grading rubrics.', 'messages': [{'role': 'user', 'content': final_txt}]}, {'Content-Type': 'application/json', 'x-api-key': ev_cfg['api_key']})\n"
            "ev_json = json.loads(json.loads(raw_ev)['content'][0]['text'])\n"
            "assert ev_json['inclination'] == 'accept'\n"
            "\n"
            "# Simulator call via OpenAI /v1/chat/completions\n"
            "sim_cfg = proxy_cfg['user_simulator']\n"
            "sim_url = sim_cfg['base_url'].rstrip('/') + '/chat/completions'\n"
            "st_sim, raw_sim = post_json(sim_url, {'model': sim_cfg['model'], 'messages': [{'role': 'system', 'content': '你是模拟用户，满意时输出【Task_Done】'}, {'role': 'user', 'content': final_txt}]}, {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + sim_cfg['api_key']})\n"
            "assert '【Task_Done】' in json.loads(raw_sim)['choices'][0]['message']['content']\n"
            "\n"
            "traj_doc = {\n"
            "    'format': 'hive-chain-trajectory/v1',\n"
            "    'case_id': os.environ['CHAIN_CASE_ID'],\n"
            "    'harness_type': 'claude-code',\n"
            "    'messages': openai_traj,\n"
            "    'evaluations': [ev_json],\n"
            "    'outcome': 'done',\n"
            "}\n"
            "(Path(os.environ['CHAIN_ROLLOUT_DIR']) / 'trajectory.json').write_text(json.dumps(traj_doc, ensure_ascii=False, indent=2), encoding='utf-8')\n"
            "print('[cc-mock-driver] trajectory written cleanly', flush=True)\n",
            encoding="utf-8",
        )

        # 2) Compile a claude-code HIVE config template via chain_template_compiler!
        cc_template = {
            "id": 99,
            "name": "CC 轻应用 Mock 验真模板",
            "harness_type": "claude-code",
            "image_name": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
            "tags": ["前端"],
            "model_config": {
                "main": {"model_name": "deepseek-v4.1-flash-1017", "url": mock_base_url, "invite_code": ""},
                "evaluator": {"model_name": "deepseek-v4.1-flash-1017", "url": mock_base_url, "invite_code": ""},
                "user": {"model_name": "gemini-3.5-flash", "url": f"{mock_base_url}/v1", "invite_code": ""},
            },
            "qc_config": {
                "enabled": True,
                "repo_url": "",
                "tag": "",
                "entrypoint": "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py",
            },
            "pipeline_config": {
                "enabled": True,
                "topology": "linear",
                "runner_mode": "hive_sandbox",
                "nodes": [
                    {
                        "node_id": "stage-1-cc-produce-verify",
                        "name": "Claude Code 生产 + 内联规则质检",
                        "order": 0,
                        "execution_mode": "produce_and_verify",
                        "harness_type": "claude-code",
                        "image": "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
                        "max_concurrency": 2,
                    }
                ],
            },
            "harness_config": {
                "harness_type": "claude-code",
                "concurrent_num": 2,
            },
        }
        compiled = chain_template_compiler.compile_template_to_chain_payload(
            {
                "id": 904,
                "task": "1201_frontned_lite_app_tasks_904_claude-code_deepseek",
                "harness_type": "claude-code",
                "model_name": "deepseek-v4.1-flash-1017",
                "sample_limit": 2,
                "timeout_seconds": 18000,
                "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-294/cc-mock-e2e",
                "chain_archive_target": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/archive/team274_cc_mock_e2e",
            },
            cc_template,
            auto_start=True,
        )
        # Verify compiler wired timeout_seconds=18000 & anthropic-messages on CC main/evaluator
        assert compiled["stages"][0]["harness_type"] == "claude-code"
        assert compiled["stages"][0]["stage_params"]["timeout_seconds"] == 18000
        assert compiled["stages"][0]["model_slots"]["main"]["api_type"] == "anthropic-messages"
        assert compiled["stages"][0]["model_slots"]["evaluator"]["api_type"] == "anthropic-messages"
        assert compiled["stages"][0]["model_slots"]["simulator"]["api_type"] == "openai-completions"

        # Inject local test fixture cases + real qc_scripts dir + secret_ref (zero plaintext key!)
        compiled.pop("sample_limit", None)
        compiled.pop("case_count", None)
        compiled["cases"] = [
            {"case_id": cid, "task_config_path": str(cfg_p)}
            for cid, cfg_p in task_cfg_paths.items()
        ]
        st0 = compiled["stages"][0]
        for role in ("main", "evaluator", "simulator"):
            st0["model_slots"][role]["secret_ref"] = "env:TEST_CC_MOCK_KEY"
        st0["stage_params"]["produce_command"] = [sys.executable, str(cc_driver)]
        st0["stage_params"]["poll_interval_seconds"] = 0.15
        st0["stage_params"]["obs_upload_mode"] = "disabled"
        st0["verifier_config"]["verifier_dir"] = str(QC_SCRIPTS_DIR)
        st0["verifier_config"]["verifier_script_ref"] = "dsh_scripts@20261112/rule_filter_v4_1025_cc_general.py"
        compiled["archive_config"]["upload_to_obs"] = False

        try:
            client = hive_chain_env["client"]
            headers = hive_chain_env["headers"]
            resp = client.post("/api/chains", json=compiled, headers=headers)
            assert resp.status_code == 200, resp.text
            batch_id = resp.json()["id"]

            done = _wait_batch(client, headers, batch_id, timeout=30.0)
            assert done["status"] == "completed", done
            assert done["case_counts"]["completed"] == 2, done
            assert done["case_counts"]["failed"] == 0, done

            # Verify ~/.claude/settings.json was uploaded to every sandbox and all sandboxes closed
            assert len(cluster.created_ids) == 2
            assert set(cluster.closed_ids) == set(cluster.created_ids)
            assert any(p == "/home/ma-user/.claude/settings.json" for p in cluster.uploaded_paths)

            # Verify BOTH cases legitimately PASSED the REAL rule_filter_v4_1025_cc_general.py Verifier!
            for cid in sampled_tasks:
                lres = client.get(f"/api/chains/{batch_id}/cases/{cid}/stages/0/logs", headers=headers)
                assert lres.status_code == 200
                ldoc = lres.json()
                assert ldoc["run"]["verdict"] == "pass", ldoc
                assert ldoc["run"]["sandbox_released"] is True
                receipt = ldoc["run"]["receipt"]
                assert receipt["decision"] == "pass"
                assert "rule_filter_v4_1025_cc_general.py" in json.dumps(receipt.get("verifier_provenance") or {})
                # Zero plaintext secret leak anywhere in receipts or logs!
                blob = json.dumps(ldoc, ensure_ascii=False)
                assert mock_api_key not in blob
                assert "test-cp-runtime-key" not in blob

            # 3) Trigger REAL manual uuid_map final archive & verify canonical archive contents!
            arch_resp = client.post(
                f"/api/chains/{batch_id}/archive",
                json={
                    "target_obs_path": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/archive/team274_cc_mock_e2e",
                    "upload_to_obs": False,
                },
                headers=headers,
            )
            assert arch_resp.status_code == 200, arch_resp.text
            arch_doc = arch_resp.json()
            assert arch_doc["status"] == "completed", arch_doc
            assert arch_doc["eligible_count"] == 2
            assert arch_doc["added_count"] == 2
            assert arch_doc["skipped_duplicates"] == 0

            # Inspect canonical uuid_map files on disk (jsonl + json + index + manifest) & assert zero secret leaks
            jsonl_path = Path(arch_doc["artifacts"]["uuid_map_jsonl_local_path"])
            json_path = Path(arch_doc["artifacts"]["uuid_map_json_local_path"])
            index_path = Path(arch_doc["artifacts"]["archive_index_local_path"])
            manifest_path = Path(arch_doc["artifacts"]["batch_manifest_local_path"])
            for fp in (jsonl_path, json_path, index_path, manifest_path):
                assert fp.is_file(), f"missing archive artifact {fp}"
                raw_txt = fp.read_text(encoding="utf-8")
                assert mock_api_key not in raw_txt
                assert "test-cp-runtime-key" not in raw_txt

            rows = [json.loads(ln) for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(rows) == 2
            assert {r["case_id"] for r in rows} == set(sampled_tasks.keys())
            flat_map = json.loads(json_path.read_text(encoding="utf-8"))
            assert len(flat_map) == 2
            for row in rows:
                assert row["qc_status"] == "pass"
                assert row["final_status"] == "pass"
                assert flat_map[row["traj_uuid"]]["case_id"] == row["case_id"]

            arch_get = client.get(f"/api/chains/{batch_id}/archive", headers=headers).json()
            assert arch_get["archived_count"] == 2
            assert arch_get["eligible_count"] == 2
            assert arch_get["status"] == "completed"
        finally:
            cluster.stop()
            mock_proc.terminate()
            try:
                mock_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                mock_proc.kill()


class TestClaudeCodeDbKeyAndInSandboxLoopbackMock:
    """Verify claude-code DB cc_settings key propagation and in-sandbox :18555 loopback mock detection."""

    def test_claude_code_propagates_cc_settings_token_to_main_evaluator_and_qc(self):
        base_cc = {"env": {"ANTHROPIC_AUTH_TOKEN": "cc-db-token-1234567890"}}
        sources: dict[str, str] = {}
        _, proxy = chain_hive_sandbox._apply_model_slots_to_dsh_and_proxy(
            dsh_settings={"agent-default-model": {}, "llm-pi-ai": {"providers": {}}, "credentials": {}},
            user_proxy_model={},
            model_slots={
                "main": {"id": "deepseek-v4.1-flash-1017", "base_url": "http://127.0.0.1:18555"},
                "evaluator": {"id": "deepseek-v4.1-flash-1017", "base_url": "http://127.0.0.1:18555"},
                "qc": {"id": "deepseek-v4.1-flash-1017", "base_url": "http://127.0.0.1:18555/v1"},
            },
            suffix_api_keys=False,
            key_sources_out=sources,
            harness_type="claude-code",
            base_cc_settings=base_cc,
        )
        assert proxy["main"]["api_key"] == "cc-db-token-1234567890"
        assert proxy["evaluator"]["api_key"] == "cc-db-token-1234567890"
        assert proxy["qc"]["api_key"] == "cc-db-token-1234567890"
        assert sources["main"] == "harness_db"
        assert sources["evaluator"] == "harness_db"
        assert sources["qc"] == "harness_db"

    def test_detect_in_sandbox_loopback_mock_port_across_slots_and_safety_guards(self):
        class _DummyBundle:
            def __init__(self, cc_url="", proxy=None):
                self.cc_settings = {"env": {"ANTHROPIC_BASE_URL": cc_url}} if cc_url else {}
                self.user_proxy_model = proxy or {}

        # Real gateway URL -> None
        b_real = _DummyBundle(
            cc_url="http://llm-gateway.example.internal:8082",
            proxy={"qc": {"base_url": "http://llm-gateway.example.internal:8082/v1"}},
        )
        assert chain_hive_sandbox._detect_in_sandbox_loopback_mock_port(b_real, {}) is None

        # Random external loopback port (e.g. unit test host mock) -> None unless enable_in_sandbox_mock=True
        b_rand = _DummyBundle(proxy={"main": {"base_url": "http://127.0.0.1:41234"}})
        assert chain_hive_sandbox._detect_in_sandbox_loopback_mock_port(b_rand, {}) is None
        assert chain_hive_sandbox._detect_in_sandbox_loopback_mock_port(b_rand, {"enable_in_sandbox_mock": True}) == 41234

        # Standard :18555 on qc slot -> detected; auto_start_loopback_mock=False disables it
        b_qc = _DummyBundle(proxy={"qc": {"base_url": "http://127.0.0.1:18555/v1"}})
        assert chain_hive_sandbox._detect_in_sandbox_loopback_mock_port(b_qc, {}) == 18555
        assert chain_hive_sandbox._detect_in_sandbox_loopback_mock_port(b_qc, {"auto_start_loopback_mock": False}) is None
