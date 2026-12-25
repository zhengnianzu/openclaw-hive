# -*- coding: utf-8 -*-
"""TEAM-278: HIVE cluster sandbox adapter (dsh/scheme=27), real HTTP Omni-Env protocol integration,
and real OBS artifact uploader & secret redaction tests.
"""

from __future__ import annotations

import asyncio
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

import urllib.parse

import httpx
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
from api.services import chain_hive_sandbox  # noqa: E402
from api.services import chain_obs_uploader  # noqa: E402
from api.services import chain_scheduler  # noqa: E402


@pytest.fixture()
def hive_chain_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "platform.db"
    inst_dir = tmp_path / "instances"
    settings_dir = tmp_path / "settings"
    inst_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "sandbox").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod.settings, "DB_PATH", str(db_path))
    monkeypatch.setattr(config_mod.settings, "INSTANCE_DIR", str(inst_dir))
    monkeypatch.setattr(config_mod.settings, "SETTINGS_DIR", str(settings_dir))
    monkeypatch.setattr(config_mod.settings, "HARNESS_DIR", str(settings_dir))
    monkeypatch.setattr(config_mod.settings, "OBS_BUCKET", "obs://s3-asset-b-hd-cce-aifm-nlp-exp")
    monkeypatch.setattr(config_mod.settings, "EXTERNAL_OBS_URL", "https://obs.example.test")
    monkeypatch.setattr(config_mod.settings, "SECRET_KEY", "team-278-test-secret-key-0123456789")
    monkeypatch.delenv("CHAIN_OBS_UPLOAD", raising=False)
    monkeypatch.delenv("CHAIN_RUNNER_MODE", raising=False)
    monkeypatch.setenv("CHAIN_HIVE_TRANSPORT", "http")
    security.invalidate_user_cache()
    chain_scheduler.set_stage_runner(None)
    chain_hive_sandbox.set_hive_sandbox_client_factory(None)
    chain_obs_uploader.set_obs_cmd_runner(None)

    db.init_db()

    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
            ("op1", security.get_password_hash("pass1234"), "operator"),
        )
        conn.execute(
            """INSERT INTO task_queues (id, name, max_concurrent, specialty, specialties_json, max_concurrency, enabled, paused)
               VALUES ('q-fe', '前端队列', 4, 'frontend', '["frontend"]', 4, 1, 0)"""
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
        "inst_dir": inst_dir,
        "settings_dir": settings_dir,
    }
    chain_scheduler.wait_for_all_drivers(timeout=5.0)
    chain_scheduler.set_stage_runner(None)
    chain_hive_sandbox.set_hive_sandbox_client_factory(None)
    chain_obs_uploader.set_obs_cmd_runner(None)


def _wait_batch(client: TestClient, headers: dict, batch_id: str, timeout: float = 25.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/chains/{batch_id}", headers=headers)
        assert resp.status_code == 200
        data = resp.json()
        if data["status"] in ("completed", "failed", "cancelled"):
            return data
        time.sleep(0.15)
    raise AssertionError(f"Batch {batch_id} timed out")


class _FakeOmniEnvCluster:
    """Real loopback HTTP Omni-Env v1 Control Plane + Data Plane test server.

    Implements the real Omni-Env wire contract verified on the cluster:
    - POST /api/v1/sandboxes (top-level required_runtime / required_architecture / sandbox_image / resources)
    - GET  /api/v1/sandboxes/{id}/wait-ready (transitions pending -> running & returns signed_route_payload)
    - POST /api/v1/sandboxes/{id}/route/refresh
    - GET  /healthz (requires X-Sandbox-Signed-Route header)
    - POST /api/v1/exec (requires X-Sandbox-Signed-Route; body {"args": {"argv": [...], "mode": "direct"}})
    - POST /api/v1/files/<quoted_remote_path> (raw octet-stream upload)
    - GET  /api/v1/files/<quoted_remote_path>?operation=download_stream (raw stream download)
    - POST /api/v1/sandboxes/{id}/close (body {})
    """

    def __init__(
        self,
        sandbox_root: Path,
        *,
        fail_dataplane: bool = False,
        expire_first_signed_route: bool = False,
    ) -> None:
        self.sandbox_root = sandbox_root
        self.sandbox_root.mkdir(parents=True, exist_ok=True)
        self.fail_dataplane = fail_dataplane
        self.expire_first_signed_route = expire_first_signed_route
        self.created_payloads: list[dict[str, Any]] = []
        self.created_ids: list[str] = []
        self.closed_ids: list[str] = []
        self.wait_ready_ids: list[str] = []
        self.route_refresh_ids: list[str] = []
        self.uploaded_paths: list[str] = []
        self.downloaded_paths: list[str] = []
        self.exec_commands: list[list[str]] = []
        self.exec_modes: list[str] = []
        self.signed_route_tokens: dict[str, str] = {}
        self.stale_tokens_rejected: int = 0
        self.poll_counts: dict[str, int] = {}
        self.sandboxes: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._cp_server: ThreadingHTTPServer | None = None
        self._dp_server: ThreadingHTTPServer | None = None
        self.cp_url = ""
        self.dp_url = ""

    def _sandbox_home_dir(self, sandbox_id: str) -> Path:
        d = self.sandbox_root / sandbox_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _translate_path(self, sandbox_id: str, remote_path: str) -> Path:
        home_dir = self._sandbox_home_dir(sandbox_id)
        if remote_path.startswith("/home/ma-user/"):
            rel = remote_path[len("/home/ma-user/"):]
            return home_dir / rel
        if remote_path == "/home/ma-user":
            return home_dir
        return home_dir / remote_path.lstrip("/")

    def _issue_route(self, sid: str, *, fresh: bool = False) -> dict[str, Any]:
        tok = f"signed-v2-{sid}" if fresh or not self.expire_first_signed_route else f"signed-stale-{sid}"
        self.signed_route_tokens[sid] = tok
        return {
            "sandbox_id": sid,
            "instance_id": sid,
            "cluster_ingress_addr": self.dp_url,
            "signed_route_payload": tok,
        }

    def _resolve_sid_from_signed_route(self, token: str) -> tuple[str, bool]:
        """Return (sandbox_id, is_valid_token)."""
        if not token:
            return "", False
        if token.startswith("signed-stale-"):
            return token[len("signed-stale-"):], False
        if token.startswith("signed-v2-"):
            sid = token[len("signed-v2-"):]
            return sid, (self.signed_route_tokens.get(sid) == token)
        return "", False

    def start(self) -> None:
        cluster = self

        class CPHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, code: int, obj: Any) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                if path == "/healthz":
                    self._send(200, {"status": "ok"})
                    return
                if path.startswith("/api/v1/sandboxes/") and path.endswith("/wait-ready"):
                    sid = path.split("/")[4]
                    with cluster._lock:
                        sb = cluster.sandboxes.get(sid)
                        if not sb:
                            self._send(404, {"error": "not_found"})
                            return
                        cluster.wait_ready_ids.append(sid)
                        sb["status"] = "running"
                        route = cluster._issue_route(sid, fresh=False)
                        self._send(200, {"sandbox": dict(sb), "route": route, "plane_id": "default"})
                    return
                if path.startswith("/api/v1/sandboxes/") and path.endswith("/route"):
                    sid = path.split("/")[4]
                    with cluster._lock:
                        route = cluster._issue_route(sid, fresh=False)
                    self._send(200, {"route": route})
                    return
                if path.startswith("/api/v1/sandboxes/"):
                    sid = path.split("/")[4]
                    with cluster._lock:
                        sb = cluster.sandboxes.get(sid)
                        if not sb:
                            self._send(404, {"error": "not_found"})
                            return
                        cluster.poll_counts[sid] = cluster.poll_counts.get(sid, 0) + 1
                        if cluster.poll_counts[sid] >= 1 and sb["status"] == "pending":
                            sb["status"] = "running"
                        self._send(200, {"sandbox": dict(sb)})
                    return
                self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                data = json.loads(body.decode("utf-8")) if body else {}
                if self.path == "/api/v1/sandboxes":
                    if self.headers.get("X-API-Key") != "test-cp-runtime-key":
                        self._send(401, {"error": "unauthorized"})
                        return
                    sid = str(data.get("sandbox_id") or f"sbx-{len(cluster.created_ids) + 1}")
                    with cluster._lock:
                        cluster.created_payloads.append(data)
                        cluster.created_ids.append(sid)
                        cluster.sandboxes[sid] = {"sandbox_id": sid, "instance_id": sid, "status": "pending", "partition_id": 7}
                    cluster._sandbox_home_dir(sid)
                    self._send(201, {"plane_id": "default", "sandbox": dict(cluster.sandboxes[sid])})
                    return
                if self.path.startswith("/api/v1/sandboxes/") and self.path.endswith("/close"):
                    sid = self.path.split("/")[4]
                    with cluster._lock:
                        cluster.closed_ids.append(sid)
                        if sid in cluster.sandboxes:
                            cluster.sandboxes[sid]["status"] = "closed"
                    self._send(200, {"sandbox_id": sid, "status": "closed"})
                    return
                if self.path.startswith("/api/v1/sandboxes/") and self.path.endswith("/route/refresh"):
                    sid = self.path.split("/")[4]
                    with cluster._lock:
                        cluster.route_refresh_ids.append(sid)
                        route = cluster._issue_route(sid, fresh=True)
                    self._send(200, {"route": route})
                    return
                if self.path == "/api/v1/sandboxes/lease/renew":
                    self._send(200, {"renewed": True})
                    return
                self._send(404, {"error": "not_found"})

        class DPHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send(self, code: int, obj: Any) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _auth_signed_route(self) -> str | None:
                token = self.headers.get("X-Sandbox-Signed-Route") or ""
                if not token:
                    self._send(401, {"error": "signed_route_missing"})
                    return None
                with cluster._lock:
                    sid, ok = cluster._resolve_sid_from_signed_route(token)
                    if not ok:
                        cluster.stale_tokens_rejected += 1
                        self._send(401, {"error": "signed_route_expired"})
                        return None
                    return sid

            def do_GET(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                if path == "/healthz":
                    sid = self._auth_signed_route()
                    if sid is None:
                        return
                    if cluster.fail_dataplane:
                        self._send(503, {"status": "down"})
                    else:
                        self._send(200, {"status": "ok"})
                    return
                if path.startswith("/api/v1/files/"):
                    sid = self._auth_signed_route()
                    if sid is None:
                        return
                    remote_path = urllib.parse.unquote(path[len("/api/v1/files/"):])
                    local_f = cluster._translate_path(sid, remote_path)
                    if not local_f.is_file():
                        self._send(404, {"error": "file_not_found", "detail": "No such file"})
                        return
                    raw = local_f.read_bytes()
                    with cluster._lock:
                        cluster.downloaded_paths.append(remote_path)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                if path.startswith("/api/v1/files/"):
                    sid = self._auth_signed_route()
                    if sid is None:
                        return
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length else b""
                    remote_path = urllib.parse.unquote(path[len("/api/v1/files/"):])
                    local_f = cluster._translate_path(sid, remote_path)
                    local_f.parent.mkdir(parents=True, exist_ok=True)
                    local_f.write_bytes(raw)
                    with cluster._lock:
                        cluster.uploaded_paths.append(remote_path)
                    self._send(200, {"response": {"path": remote_path, "size": len(raw)}})
                    return
                if path == "/api/v1/exec":
                    sid = self._auth_signed_route()
                    if sid is None:
                        return
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    args = body.get("args") or {}
                    raw_cmd = list(args.get("argv") or [])
                    mode = str(args.get("mode") or "")
                    home_dir = cluster._sandbox_home_dir(sid)
                    home_str = str(home_dir)
                    cmd = [str(c).replace("/home/ma-user", home_str) for c in raw_cmd]
                    if cmd and cmd[0] == "python3":
                        cmd[0] = sys.executable
                    cwd = str(args.get("cwd") or "").replace("/home/ma-user", home_str) or home_str
                    Path(cwd).mkdir(parents=True, exist_ok=True)
                    env = os.environ.copy()
                    env["HOME"] = home_str
                    for k, v in (args.get("env") or {}).items():
                        env[str(k)] = str(v).replace("/home/ma-user", home_str)
                    with cluster._lock:
                        cluster.exec_commands.append(raw_cmd)
                        cluster.exec_modes.append(mode)
                    for arg in cmd:
                        if arg.endswith("stage_spec.json") and os.path.isfile(arg):
                            spec_txt = Path(arg).read_text(encoding="utf-8")
                            Path(arg).write_text(spec_txt.replace("/home/ma-user", home_str), encoding="utf-8")
                    proc = subprocess.run(
                        cmd,
                        cwd=cwd,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=int(args.get("timeout_seconds") or 120),
                    )
                    self._send(
                        200,
                        {
                            "response": {
                                "exit_code": proc.returncode,
                                "stdout": proc.stdout,
                                "stderr": proc.stderr,
                                "error": None,
                                "timed_out": False,
                                "execution_mode": mode or "direct",
                            }
                        },
                    )
                    return
                self._send(404, {"error": "not_found"})

        self._cp_server = ThreadingHTTPServer(("127.0.0.1", 0), CPHandler)
        self._dp_server = ThreadingHTTPServer(("127.0.0.1", 0), DPHandler)
        self.cp_url = f"http://127.0.0.1:{self._cp_server.server_address[1]}"
        self.dp_url = f"http://127.0.0.1:{self._dp_server.server_address[1]}"
        threading.Thread(target=self._cp_server.serve_forever, daemon=True).start()
        threading.Thread(target=self._dp_server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        for srv in (self._cp_server, self._dp_server):
            if srv is not None:
                srv.shutdown()
                srv.server_close()


class TestScheme27BundleAndRedaction:
    """Validate scheme=27 parameter mapping, DB overlay, runtime secret injection, and redaction."""

    def test_scheme27_defaults_and_deepseek_v41_slot_mapping_zero_secret_leak(self, hive_chain_env, monkeypatch):
        monkeypatch.setenv("CUSTOM_API_KEY", "sk-runtime-main-secret-1234567890")
        monkeypatch.setenv("SIMULATOR_OPENAI_API_KEY", "sk-runtime-sim-secret-1234567890")
        monkeypatch.setenv("OMNI_ENV_API_KEY", "cp-runtime-secret-token")
        monkeypatch.setenv("OMNI_ENV_CONTROLPLANE_URL", "http://controlplane-public.example.internal:30081")
        monkeypatch.setenv("HIVE_CONTROLPLANE_NO_PROXY", "controlplane-public.example.internal,127.0.0.1,localhost")

        ctx = chain_executor.StageExecutionContext(
            batch_id="Chain-20261222-001",
            case_id="1000_0_q1",
            stage_index=0,
            node_id="stage-1-rollout",
            attempt=1,
            execution_mode="produce_and_verify",
            harness_type="lego",
            specialty="frontend",
            obs_root="obs://s3-asset-b-hd-cce-aifm-nlp-exp/chains/Chain-20261222-001",
            stage_obs_uri="obs://s3-asset-b-hd-cce-aifm-nlp-exp/chains/Chain-20261222-001/tasks/1000_0_q1/stage-1-rollout/attempt-001/",
            traj_uuid="u-1",
            image_name="",
            sandbox_type="linux",
            sandbox_config_id=None,
            code_repo_id=None,
            batch_code_source={},
            verifier_code_source={},
            model_slots={
                "main": {
                    "id": "deepseek-v4.1-flash-1214",
                    "base_url": "http://llm-gateway.example.internal:8082/v1",
                    "route": "template",
                    "secret_ref": "env:CUSTOM_API_KEY",
                },
                "simulator": {
                    "id": "gemini-3-flash-preview",
                    "secret_ref": "SIMULATOR_OPENAI_API_KEY",
                },
            },
            queue_id="q-fe",
            verifier_config={"enable_rules": True},
            stage_params={"scheme_preset": "dsh_scheme_27"},
            input_spec={},
            upstream_context={},
            runner_mode="hive_sandbox",
        )

        bundle = chain_hive_sandbox.resolve_stage_sandbox_bundle(ctx, sandbox_suffix="abc12345")
        assert bundle.sandbox_namespace == "omni-env-default-worker"
        assert bundle.cluster_id == "internal-green-prod-worker-2"
        assert bundle.image == "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4"
        assert bundle.resources == {"cpu_request": "2", "cpu_limit": "3", "memory_request": "4Gi", "memory_limit": "6Gi"}
        # Guard against env_sdk _hostname_is_loopback bug (no_proxy loopback guard)
        assert bundle.no_proxy == "controlplane-public.example.internal"
        assert "127.0.0.1" not in bundle.no_proxy
        assert "localhost" not in bundle.no_proxy

        # Model slot injected with per-sandbox key suffix in memory
        assert bundle.dsh_settings["agent-default-model"]["model"] == "deepseek-v4.1-flash-1214"
        custom_p = bundle.dsh_settings["llm-pi-ai"]["providers"]["custom"]
        assert custom_p["api"] == "openai-completions"
        assert custom_p["models"][0]["id"] == "deepseek-v4.1-flash-1214"
        assert bundle.dsh_settings["credentials"]["CUSTOM_API_KEY"] == "sk-runtime-main-secret-1234567890_abc12345"
        assert bundle.user_proxy_model["user_simulator"]["api_key"] == "sk-runtime-sim-secret-1234567890_abc12345"

        # Sanitized summary MUST NOT leak any secret!
        summary_str = json.dumps(bundle.sanitized_summary(), ensure_ascii=False)
        assert "sk-runtime-main-secret" not in summary_str
        assert "sk-runtime-sim-secret" not in summary_str
        assert "cp-runtime-secret-token" not in summary_str
        assert bundle.sanitized_summary()["controlplane_auth_configured"] is True

    def test_db_sandbox_config_and_harness_config_overlay(self, hive_chain_env):
        sdir = hive_chain_env["settings_dir"]
        sb_file = sdir / "sandbox" / "linux_10.yaml"
        sb_file.write_text(
            "global:\n"
            "  controlplane_base_url: http://198.51.100.87:30081\n"
            "sandbox_namespace: custom-fe-pool\n"
            "sandbox:\n"
            "  x86_cpu:\n"
            "    cluster_id: worker-fe-1\n"
            "    lease_ttl_seconds: 1200\n"
            "    max_ttl_second: 18000\n"
            "    sandbox:\n"
            "      image: swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03-dsh-subagent-2522\n"
            "      resources:\n"
            "        cpu_request: '4'\n"
            "        cpu_limit: '6'\n"
            "        memory_request: '8Gi'\n"
            "        memory_limit: '12Gi'\n",
            encoding="utf-8",
        )
        h_ver_dir = sdir / "harness" / "dsh" / "harness-27" / "19.1"
        h_ver_dir.mkdir(parents=True, exist_ok=True)
        (h_ver_dir / "dsh_settings.yaml").write_text(
            "agent-default-model:\n  provider: custom\n  model: claude-opus-4-7\n"
            "llm-pi-ai:\n  providers:\n    custom:\n      api: anthropic-messages\n"
            "      baseURL: http://llm-gateway.example.internal:8082/\n      models:\n        - id: claude-opus-4-7\n",
            encoding="utf-8",
        )
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO sandbox_configs (id, name, sandbox_type, sandbox_key, file, is_default, enabled) "
                "VALUES (10, 'fe-linux', 'linux', 'x86_cpu', 'linux_10.yaml', 1, 1)"
            )
            conn.execute(
                "INSERT INTO harness_configs (id, name, harness_type, harness_dir, is_default) "
                "VALUES (27, 'dsh_默认', 'dsh', 'harness/dsh/harness-27', 1)"
            )
            conn.execute(
                "INSERT INTO harness_config_versions (id, config_id, version, status) "
                "VALUES (265, 27, '19.1', 'published')"
            )

        ctx = chain_executor.StageExecutionContext(
            batch_id="Chain-20261222-002",
            case_id="c1",
            stage_index=0,
            node_id="s1",
            attempt=1,
            execution_mode="produce_only",
            harness_type="dsh",
            specialty="frontend",
            obs_root="obs://s3-asset-b-hd-cce-aifm-nlp-exp/chains/Chain-20261222-002",
            stage_obs_uri="obs://s3-asset-b-hd-cce-aifm-nlp-exp/chains/Chain-20261222-002/tasks/c1/s1/attempt-001/",
            traj_uuid="u-2",
            image_name="",
            sandbox_type="linux",
            sandbox_config_id=10,
            code_repo_id=None,
            batch_code_source={},
            verifier_code_source={},
            model_slots={},
            queue_id="",
            verifier_config={},
            stage_params={"harness_config_id": 27},
            input_spec={},
            upstream_context={},
            runner_mode="hive_sandbox",
        )
        bundle = chain_hive_sandbox.resolve_stage_sandbox_bundle(ctx)
        assert bundle.sandbox_namespace == "custom-fe-pool"
        assert bundle.cluster_id == "worker-fe-1"
        assert bundle.controlplane_base_url == "http://198.51.100.87:30081"
        assert bundle.image.endswith("26.12.03-dsh-subagent-2522")
        assert bundle.resources["cpu_limit"] == "6"
        assert bundle.dsh_settings["agent-default-model"]["model"] == "claude-opus-4-7"


class TestRealObsUploaderAndSecurity:
    """Validate 0600 ephemeral config, zero argv secrets, upload verification, and fail-closed behavior."""

    def test_obs_uploader_0600_config_zero_argv_secret_and_verification(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("CHAIN_OBS_AK", "HPUA_FAKE_ACCESS_KEY_9999")
        monkeypatch.setenv("CHAIN_OBS_SK", "super_secret_obs_sk_value_1234567890")
        monkeypatch.setenv("CHAIN_OBS_ENDPOINT", "http://obs.cn-east-4.myhuaweicloud.com")

        stage_dir = tmp_path / "tasks" / "case-001" / "stage-1" / "attempt-001"
        (stage_dir / "rollout").mkdir(parents=True)
        (stage_dir / "rollout" / "trajectory.json").write_text('{"messages": []}\n', encoding="utf-8")
        (stage_dir / "checkpoint-rollout.json").write_text('{"status": "succeeded"}\n', encoding="utf-8")
        (stage_dir / "qc_report.json").write_text('{"decision": "pass"}\n', encoding="utf-8")
        (stage_dir / "result.json").write_text('{"decision": "pass"}\n', encoding="utf-8")
        (stage_dir / "node_meta.json").write_text('{"decision": "pass"}\n', encoding="utf-8")
        case_index = tmp_path / "tasks" / "case-001" / "case_index.json"
        case_index.write_text('{"final_status": "pass"}\n', encoding="utf-8")

        recorded_calls: list[list[str]] = []
        observed_cfg_paths: list[Path] = []
        stage_obs_uri = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/chains/Chain-1/tasks/case-001/stage-1/attempt-001/"
        case_idx_obs = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/chains/Chain-1/tasks/case-001/case_index.json"

        async def fake_obs_runner(args, timeout):
            arg_list = list(args)
            recorded_calls.append(arg_list)
            # SECURITY ASSERTION: zero plaintext AK/SK or -k/-i flags in CLI argv!
            joined = " ".join(arg_list)
            assert "HPUA_FAKE_ACCESS_KEY" not in joined
            assert "super_secret_obs_sk" not in joined
            assert "-k=" not in joined
            assert "-i=" not in joined
            cfg_arg = next((a for a in arg_list if a.startswith("-config=")), "")
            assert cfg_arg
            cfg_p = Path(cfg_arg.split("=", 1)[1])
            observed_cfg_paths.append(cfg_p)
            assert cfg_p.is_file()
            assert (os.stat(cfg_p).st_mode & 0o777) == 0o600

            if arg_list[0] == "cp":
                return 0, "Upload successfully", ""
            if arg_list[0] == "ls":
                base = stage_obs_uri.rstrip("/")
                ls_out = "\n".join([
                    f"{base}/checkpoint-rollout.json",
                    f"{base}/node_meta.json",
                    f"{base}/qc_report.json",
                    f"{base}/result.json",
                    f"{base}/rollout/trajectory.json",
                ])
                return 0, ls_out, ""
            return 1, "", "unexpected"

        report = asyncio.run(
            chain_obs_uploader.upload_stage_artifacts_to_obs(
                stage_artifact_dir=stage_dir,
                stage_obs_uri=stage_obs_uri,
                case_index_local_path=case_index,
                case_index_obs_uri=case_idx_obs,
                upload_mode="required",
                runner=fake_obs_runner,
            )
        )
        assert report.status == "succeeded"
        assert report.verified_count == 5
        assert report.missing_expected == []
        assert len(recorded_calls) == 3  # cp attempt dir, cp case_index.json, ls verify
        # Temp 0600 config file MUST be cleaned up unconditionally after exit!
        assert observed_cfg_paths and not observed_cfg_paths[0].exists()

    def test_obs_uploader_fail_closed_on_incomplete_verification_and_redacts_errors(self, tmp_path: Path):
        stage_dir = tmp_path / "tasks" / "case-002" / "stage-1" / "attempt-001"
        stage_dir.mkdir(parents=True)
        (stage_dir / "result.json").write_text('{"decision": "pass"}\n', encoding="utf-8")
        (stage_dir / "node_meta.json").write_text('{"decision": "pass"}\n', encoding="utf-8")

        async def missing_ls_runner(args, timeout):
            if args[0] == "cp":
                return 0, "ok", ""
            # Return empty ls -> missing result.json & node_meta.json
            return 0, "Object list:\n", ""

        report = asyncio.run(
            chain_obs_uploader.upload_stage_artifacts_to_obs(
                stage_artifact_dir=stage_dir,
                stage_obs_uri="obs://s3-asset-b-hd-cce-aifm-nlp-exp/chains/C2/tasks/case-002/stage-1/attempt-001/",
                upload_mode="required",
                runner=missing_ls_runner,
            )
        )
        assert report.status == "failed"
        assert report.error_code == "OBS_UPLOAD_INCOMPLETE"
        assert "result.json" in report.missing_expected

        # Redaction helper scrubs Huawei AK, -k=, sk=...
        leaked = "cmd failed: obsutil config -i=HPUA0000FAKE0000TEST -k=secret123 sk=abc999 Bearer tok1234567890abcd"
        cleaned = chain_obs_uploader.redact_obs_text(leaked)
        assert "HPUA0000FAKE0000TEST" not in cleaned
        assert "secret123" not in cleaned
        assert "abc999" not in cleaned
        assert "tok1234567890abcd" not in cleaned


class TestHttpOmniEnvClusterProtocolE2E:
    """Real loopback TCP HTTP protocol integration test of runner_mode=hive_sandbox + OBS upload."""

    def test_two_stage_hive_sandbox_http_protocol_lifecycle_obs_upload_and_zero_orphans(
        self, hive_chain_env, tmp_path: Path, monkeypatch
    ):
        cluster = _FakeOmniEnvCluster(tmp_path / "fake_cluster_sandboxes")
        cluster.start()
        monkeypatch.setenv("OMNI_ENV_CONTROLPLANE_URL", cluster.cp_url)
        monkeypatch.setenv("OMNI_ENV_API_KEY", "test-cp-runtime-key")
        monkeypatch.setenv("CUSTOM_API_KEY", "sk-live-deepseek-runtime-key-123456")

        # Mock obsutil uploader capturing real OBS keys uploaded by host after sandbox pull
        uploaded_store: dict[str, list[str]] = {}

        async def fake_obs_runner(args, timeout):
            arg_list = list(args)
            if arg_list[0] == "cp":
                src = Path(arg_list[1])
                dst = arg_list[2]
                if src.is_dir():
                    base = f"{dst.rstrip('/')}/{src.name}"
                    uploaded_store[base] = [
                        p.relative_to(src).as_posix() for p in sorted(src.rglob("*")) if p.is_file()
                    ]
                elif src.is_file():
                    uploaded_store[dst] = [src.name]
                return 0, "Upload successfully", ""
            if arg_list[0] == "ls":
                prefix = arg_list[1].rstrip("/")
                rels = uploaded_store.get(prefix, [])
                return 0, "\n".join(f"{prefix}/{r}" for r in rels), ""
            return 1, "", "unsupported"

        chain_obs_uploader.set_obs_cmd_runner(fake_obs_runner)

        try:
            client = hive_chain_env["client"]
            headers = hive_chain_env["headers"]

            # Verify /api/chains/options exposes scheme_presets & produce_drivers
            opt_resp = client.get("/api/chains/options", headers=headers)
            assert opt_resp.status_code == 200
            opts = opt_resp.json()
            assert any(p["id"] == "dsh_scheme_27" for p in opts["scheme_presets"])
            assert any(d["value"] == "harness_automation" for d in opts["produce_drivers"])

            payload = {
                "name": "TEAM-278真集群协议双阶段冒烟",
                "specialty": "frontend",
                "topology": "linear",
                "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-278/proto-e2e",
                "runner_mode": "hive_sandbox",
                "auto_start": True,
                "stages": [
                    {
                        "node_id": "stage-1-produce",
                        "name": "阶段1 集群生产",
                        "execution_mode": "produce_only",
                        "harness_type": "lego",
                        "queue_id": "q-fe",
                        "max_concurrency": 2,
                        "model_slots": {
                            "main": {"id": "deepseek-v4.1-flash-1214", "route": "template", "secret_ref": "env:CUSTOM_API_KEY"}
                        },
                        "verifier_config": {"frontend": True},
                        "stage_params": {"scheme_preset": "dsh_scheme_27", "produce_driver": "placeholder"},
                    },
                    {
                        "node_id": "stage-2-verify",
                        "name": "阶段2 独立集群沙箱前端质检",
                        "execution_mode": "verify_only",
                        "harness_type": "dsh",
                        "queue_id": "q-fe",
                        "max_concurrency": 2,
                        "verifier_config": {"frontend": True, "min_turns": 1},
                        "stage_params": {"scheme_preset": "dsh_scheme_27"},
                    },
                ],
                "cases": [{"case_id": "case-fe-001", "prompt": "Build vector badge lab HTML"}],
            }

            resp = client.post("/api/chains", json=payload, headers=headers)
            assert resp.status_code == 200, resp.text
            batch_id = resp.json()["id"]

            done = _wait_batch(client, headers, batch_id, timeout=30.0)
            assert done["status"] == "completed", done
            assert done["case_counts"]["completed"] == 1

            # Two distinct cluster sandboxes created AND BOTH closed (ZERO orphans!)
            assert len(cluster.created_ids) == 2
            assert set(cluster.closed_ids) == set(cluster.created_ids)
            assert set(cluster.wait_ready_ids) == set(cluster.created_ids)
            p0 = cluster.created_payloads[0]
            assert p0["required_runtime"] == "k8s"
            assert p0["required_architecture"] == "x86"
            assert p0["sandbox_namespace"] == "omni-env-default-worker"
            assert p0["cluster_id"] == "internal-green-prod-worker-2"
            assert p0["sandbox_image"] == "swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4"
            assert p0["resources"]["requests"]["cpu"] == "2"
            assert p0["ttl_seconds"] == 900
            # Verify native Omni-Env /api/v1/exec (mode=direct) and /api/v1/files/ streaming were used
            assert cluster.exec_modes and all(m == "direct" for m in cluster.exec_modes)
            assert any(p.endswith("batch_code.tar.gz") for p in cluster.uploaded_paths)
            assert any(p.endswith("result.json") for p in cluster.downloaded_paths)

            # Verify OBS upload happened for BOTH stages + case_index.json
            s1_obs = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-278/proto-e2e/tasks/case-fe-001/stage-1-produce/attempt-001"
            s2_obs = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-278/proto-e2e/tasks/case-fe-001/stage-2-verify/attempt-001"
            idx_obs = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-278/proto-e2e/tasks/case-fe-001/case_index.json"
            assert "rollout/trajectory.json" in uploaded_store[s1_obs]
            assert "rollout/workspace/index.html" in uploaded_store[s1_obs]
            assert "result.json" in uploaded_store[s1_obs]
            assert "qc_report.json" in uploaded_store[s2_obs]
            assert "result.json" in uploaded_store[s2_obs]
            assert idx_obs in uploaded_store

            # Verify receipts contain obs_upload metadata, cluster_ingress_addr & sandbox_bundle with ZERO secret leaks
            logs_s1 = client.get(f"/api/chains/{batch_id}/cases/case-fe-001/stages/0/logs", headers=headers).json()
            assert logs_s1["run"]["sandbox_released"] is True
            assert logs_s1["run"]["receipt"]["cluster_ingress_addr"] == cluster.dp_url
            assert logs_s1["run"]["receipt"]["obs_upload"]["status"] == "succeeded"
            assert logs_s1["run"]["receipt"]["sandbox_bundle"]["model_default"]["model"] == "deepseek-v4.1-flash-1214"
            dumped = json.dumps(logs_s1, ensure_ascii=False)
            assert "sk-live-deepseek-runtime-key" not in dumped
            assert "test-cp-runtime-key" not in dumped
        finally:
            cluster.stop()

    def test_signed_route_refresh_on_401_and_per_case_obs_staging(
        self, hive_chain_env, tmp_path: Path, monkeypatch
    ):
        """Verify stale X-Sandbox-Signed-Route triggers /route/refresh and OBS staging is per-case scoped."""
        cluster = _FakeOmniEnvCluster(
            tmp_path / "fake_cluster_refresh",
            expire_first_signed_route=True,
        )
        cluster.start()
        monkeypatch.setenv("OMNI_ENV_CONTROLPLANE_URL", cluster.cp_url)
        monkeypatch.setenv("OMNI_ENV_API_KEY", "test-cp-runtime-key")
        monkeypatch.setenv("CHAIN_OBS_UPLOAD", "disabled")

        # Fake obsutil script inside sandbox recording exact cp commands
        fake_obs_bin = tmp_path / "fake_obsutil.py"
        obs_log = tmp_path / "obs_calls.log"
        fake_obs_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"with open({str(obs_log)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if len(sys.argv) >= 4 and sys.argv[1] == 'cp' and sys.argv[2].endswith('1000_0_q1.json'):\n"
            "    dst = Path(sys.argv[3])\n"
            "    dst.parent.mkdir(parents=True, exist_ok=True)\n"
            "    dst.write_text(json.dumps({\n"
            "        'input_dir': {'skill_dir': 'skills', 'user_dir': {'path': 'environments/rev-1/teacher/1000_0_q1'}},\n"
            "        'agents': [{'name': 'main', 'skills': ['frontend', 'chart-html']}],\n"
            "    }), encoding='utf-8')\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        os.chmod(fake_obs_bin, 0o755)
        monkeypatch.setitem(chain_hive_sandbox.DSH_SCHEME_27_BLUEPRINT["s3"], "s3_download_script", str(fake_obs_bin))

        try:
            client = hive_chain_env["client"]
            headers = hive_chain_env["headers"]
            resp = client.post(
                "/api/chains",
                json={
                    "name": "签发路由刷新与单题OBS作用域拉取测试",
                    "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-278/scoped-obs",
                    "runner_mode": "hive_sandbox",
                    "auto_start": True,
                    "task_configs_obs": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/ds1/task_configs",
                    "skills_obs": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/skills_lib/skills",
                    "agents_obs": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/src/agents",
                    "environments_obs": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/ds1/environments",
                    "stages": [
                        {
                            "node_id": "s1",
                            "execution_mode": "produce_only",
                            "stage_params": {"produce_driver": "placeholder", "obs_upload_mode": "disabled"},
                        }
                    ],
                    "cases": [
                        {
                            "case_id": "1000_0_q1",
                            "obs_inputs": {
                                "task_config_obs": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/ds1/task_configs/1000_0_q1.json",
                            },
                        }
                    ],
                },
                headers=headers,
            )
            assert resp.status_code == 200, resp.text
            batch_id = resp.json()["id"]
            done = _wait_batch(client, headers, batch_id, timeout=25.0)
            assert done["status"] == "completed"
            assert done["case_counts"]["completed"] == 1

            # Verify stale signed route was rejected once and auto-refreshed via /route/refresh
            assert cluster.stale_tokens_rejected >= 1
            assert len(cluster.route_refresh_ids) >= 1
            assert set(cluster.closed_ids) == set(cluster.created_ids)

            # Verify per-case scoped OBS downloads (NEVER entire environments/ or entire skills/!)
            recorded = obs_log.read_text(encoding="utf-8")
            assert "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/ds1/environments/rev-1/teacher/1000_0_q1/" in recorded
            assert "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/ds1/environments/ " not in recorded
            assert "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/skills_lib/skills/frontend/" in recorded
            assert "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/skills_lib/skills/chart-html/" in recorded
            assert "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/skills_lib/skills/ " not in recorded
        finally:
            cluster.stop()

    def test_socks5_proxy_bridged_and_shared_for_cp_and_dp(self):
        """Verify HttpOmniEnvClient bridges socks5:// for BOTH controlplane and dataplane and cleans up on close."""
        bundle = chain_hive_sandbox.ResolvedSandboxBundle(
            sandbox_type="linux",
            sandbox_key="x86_cpu",
            sandbox_namespace="omni-env-default-worker",
            cluster_id="internal-green-prod-worker-2",
            architecture="x86",
            image="swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
            resources={"cpu_request": "2", "cpu_limit": "3", "memory_request": "4Gi", "memory_limit": "6Gi"},
            lease_ttl_seconds=300,
            max_ttl_seconds=600,
            wait_timeout_seconds=120,
            controlplane_base_url="http://controlplane.example.internal:30081",
            controlplane_api_key="test-key",
            dataplane_proxy_url="socks5://127.0.0.1:19999",
            controlplane_proxy_url="socks5://127.0.0.1:19999",
            no_proxy="",
            env=[],
            s3_uploader_script="/home/ma-user/obsutil/obsutil",
            s3_download_script="/home/ma-user/obsutil/obsutil",
            s3_bucket_name="obs://s3-asset-b-hd-cce-aifm-nlp-exp",
            dsh_settings={},
            user_proxy_model={},
            suffix_api_keys=True,
        )
        cli = chain_hive_sandbox.HttpOmniEnvClient(bundle)
        try:
            cp_proxy = cli._resolve_http_proxy(bundle.controlplane_proxy_url)
            dp_proxy = cli._resolve_http_proxy(bundle.dataplane_proxy_url)
            assert cp_proxy.startswith("http://127.0.0.1:")
            assert cp_proxy == dp_proxy
            assert len(cli._socks_bridges) == 1
        finally:
            asyncio.run(cli.close())
        assert len(cli._socks_bridges) == 0

    def test_dataplane_unreachable_closes_sandbox_unconditionally_and_fails_closed(
        self, hive_chain_env, tmp_path: Path, monkeypatch
    ):
        cluster = _FakeOmniEnvCluster(tmp_path / "fake_cluster_down", fail_dataplane=True)
        cluster.start()
        monkeypatch.setenv("OMNI_ENV_CONTROLPLANE_URL", cluster.cp_url)
        monkeypatch.setenv("OMNI_ENV_API_KEY", "test-cp-runtime-key")
        monkeypatch.setenv("CHAIN_DATAPLANE_PROBE_TIMEOUT", "3")

        try:
            client = hive_chain_env["client"]
            headers = hive_chain_env["headers"]
            resp = client.post(
                "/api/chains",
                json={
                    "name": "数据面不可达清理回收验证",
                    "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-278/dp-down",
                    "runner_mode": "hive_sandbox",
                    "auto_start": True,
                    "stages": [{"node_id": "s1", "execution_mode": "produce_only"}],
                    "case_ids": ["c-dp-down"],
                },
                headers=headers,
            )
            assert resp.status_code == 200
            batch_id = resp.json()["id"]
            done = _wait_batch(client, headers, batch_id, timeout=20.0)
            assert done["status"] == "completed"
            assert done["case_counts"]["failed"] == 1

            # Even when dataplane probe fails, sandbox MUST be closed (ZERO orphans!)
            assert len(cluster.created_ids) == 1
            assert cluster.closed_ids == cluster.created_ids

            logs = client.get(f"/api/chains/{batch_id}/cases/c-dp-down/stages/0/logs", headers=headers).json()
            assert logs["run"]["error_code"] == "DATAPLANE_UNREACHABLE"
            assert logs["run"]["sandbox_released"] is True
        finally:
            cluster.stop()

    def test_local_sandbox_with_explicit_obs_upload_fail_closed(self, hive_chain_env, monkeypatch):
        async def failing_obs_runner(args, timeout):
            return 1, "", "OBS upload network error -k=SHOULD_NOT_LEAK"

        chain_obs_uploader.set_obs_cmd_runner(failing_obs_runner)

        client = hive_chain_env["client"]
        headers = hive_chain_env["headers"]
        resp = client.post(
            "/api/chains",
            json={
                "name": "本地沙箱显式强制上传OBS失败FailClosed",
                "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-278/local-obs-fail",
                "runner_mode": "local_sandbox",
                "auto_start": True,
                "stages": [
                    {
                        "node_id": "s1",
                        "execution_mode": "produce_only",
                        "stage_params": {"obs_upload_mode": "required"},
                    }
                ],
                "case_ids": ["c-obs-fail"],
            },
            headers=headers,
        )
        assert resp.status_code == 200
        batch_id = resp.json()["id"]
        done = _wait_batch(client, headers, batch_id, timeout=15.0)
        assert done["case_counts"]["failed"] == 1
        logs = client.get(f"/api/chains/{batch_id}/cases/c-obs-fail/stages/0/logs", headers=headers).json()
        assert logs["run"]["error_code"] == "OBS_UPLOAD_FAILED"
        assert "SHOULD_NOT_LEAK" not in (logs["run"]["error_message"] or "")


class TestTeam284AndTeam285Fixes:
    """Regression suite for TEAM-284 (main override sync + DB default harness) & TEAM-285 (precompiled image guidance)."""

    def test_team284_main_slot_propagates_to_user_proxy_model_and_matches_harness_automation_contract(
        self, hive_chain_env, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setenv("CUSTOM_API_KEY", "sk-team284-main-runtime-secret-9999")
        monkeypatch.setenv("SIMULATOR_OPENAI_API_KEY", "sk-team284-sim-runtime-secret-8888")

        # Start from a harness-12 style opus anthropic-messages template WITHOUT a "main" section in proxy
        base_dsh = {
            "agent-default-model": {"provider": "custom", "model": "claude-opus-4-7"},
            "llm-pi-ai": {
                "providers": {
                    "custom": {
                        "displayName": "custom",
                        "apiKeyEnv": "CUSTOM_API_KEY",
                        "api": "anthropic-messages",
                        "baseURL": "http://llm-gateway.example.internal:8082/",
                        "models": [{"id": "claude-opus-4-7", "maxTokens": 120000}],
                    }
                }
            },
            "credentials": {},
        }
        base_proxy = {
            "user_simulator": {
                "model": "gemini-3-flash-preview",
                "base_url": "http://llm-proxy.example.internal:8084",
                "api_key": "",
            }
        }

        dsh_out, proxy_out = chain_hive_sandbox._apply_model_slots_to_dsh_and_proxy(
            dsh_settings=base_dsh,
            user_proxy_model=base_proxy,
            model_slots={"main": {"id": "deepseek-v4.1-flash-1214", "route": "template"}},
            sandbox_suffix="sf1234",
            suffix_api_keys=True,
        )

        # 1) dsh_settings switched from anthropic-messages -> openai-completions AND normalized baseURL -> /v1
        assert dsh_out["agent-default-model"] == {"provider": "custom", "model": "deepseek-v4.1-flash-1214"}
        custom_p = dsh_out["llm-pi-ai"]["providers"]["custom"]
        assert custom_p["api"] == "openai-completions"
        assert custom_p["baseURL"] == "http://llm-gateway.example.internal:8082/v1"
        assert dsh_out["credentials"]["CUSTOM_API_KEY"] == "sk-team284-main-runtime-secret-9999_sf1234"

        # 2) user_proxy_model["main"] synced in exact alignment with dsh_settings
        assert proxy_out["main"]["provider"] == "custom"
        assert proxy_out["main"]["model"] == "deepseek-v4.1-flash-1214"
        assert proxy_out["main"]["base_url"] == "http://llm-gateway.example.internal:8082/v1"
        assert proxy_out["main"]["api"] == "openai-completions"
        assert proxy_out["main"]["max_tokens"] == 120000
        assert proxy_out["main"]["api_key"] == "sk-team284-main-runtime-secret-9999_sf1234"
        assert proxy_out["user_simulator"]["base_url"] == "http://llm-proxy.example.internal:8084/v1"
        assert proxy_out["user_simulator"]["api_key"] == "sk-team284-sim-runtime-secret-8888_sf1234"

        # 3) Verify openclaw-task/src/config.py::load_agent_model_configs parses proxy_out["main"] cleanly
        _p = Path(__file__).resolve()
        task_root = (_p.parents[3] if len(_p.parents) > 3 else _p.parents[2]) / "openclaw-task"
        if str(task_root) not in sys.path:
            sys.path.insert(0, str(task_root))
        from src.config import load_agent_model_configs  # type: ignore

        proxy_file = tmp_path / "user_proxy_model.json"
        proxy_file.write_text(json.dumps(proxy_out, ensure_ascii=False, indent=2), encoding="utf-8")
        loaded = load_agent_model_configs(str(proxy_file))
        sim_cfg = loaded.pop("user_simulator", None)
        assert sim_cfg is not None and sim_cfg.api_key == "sk-team284-sim-runtime-secret-8888_sf1234"
        main_override = loaded.get("main")
        assert main_override is not None
        assert main_override.provider == "custom"
        assert main_override.model == "deepseek-v4.1-flash-1214"
        assert main_override.base_url == "http://llm-gateway.example.internal:8082/v1"
        assert main_override.api == "openai-completions"
        assert main_override.api_key == "sk-team284-main-runtime-secret-9999_sf1234"

    def test_team284_empty_harness_config_id_falls_back_to_db_default_with_env_override_and_redaction(
        self, hive_chain_env, monkeypatch
    ):
        for var in (
            "CUSTOM_API_KEY",
            "DEEPSEEK_API_KEY",
            "OPENAI_API_KEY",
            "SIMULATOR_OPENAI_API_KEY",
            "USER_SIMULATOR_API_KEY",
            "SIMULATOR_OPENAI_BASE_URL",
            "CHAIN_MAIN_MODEL_BASE_URL",
        ):
            monkeypatch.delenv(var, raising=False)

        sdir = hive_chain_env["settings_dir"]
        h12_v21 = sdir / "harness" / "dsh" / "harness-12" / "21.1"
        h12_v21.mkdir(parents=True, exist_ok=True)
        # Include a leading tab in dsh_settings.yaml to prove tolerant YAML loading
        (h12_v21 / "dsh_settings.yaml").write_text(
            "agent-default-model:\n"
            "  provider: custom\n"
            "  model: claude-opus-4-7\n"
            "llm-pi-ai:\n"
            "  providers:\n"
            "    custom:\n"
            "      apiKeyEnv: CUSTOM_API_KEY\n"
            "      api: anthropic-messages\n"
            "      baseURL: http://llm-gateway.example.internal:8082/\n"
            "      models:\n"
            "        - id: claude-opus-4-7\n"
            "\t  maxTokens: 131072\n"
            "credentials:\n"
            "  CUSTOM_API_KEY: db-h12-main-key\n"
            "  EXA_API_KEY: db-h12-exa-key\n",
            encoding="utf-8",
        )
        (h12_v21 / "user_proxy_model.json").write_text(
            json.dumps(
                {
                    "user_simulator": {
                        "model": "gemini-3-flash-preview",
                        "base_url": "http://llm-proxy.example.internal:8084",
                        "api_key": "db-h12-sim-key",
                    }
                }
            ),
            encoding="utf-8",
        )
        (h12_v21 / "config.yaml").write_text(
            "sandbox_namespace: omni-env-default-worker\n"
            "sandbox:\n"
            "  x86_cpu:\n"
            "    cluster_id: internal-green-prod-worker-2\n"
            "    sandbox:\n"
            "      image: swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.9.24v1\n"
            "      env:\n"
            "        - name: SERPER_API_KEY\n"
            "          value: db-h12-serper-secret\n",
            encoding="utf-8",
        )
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO harness_configs (id, name, harness_type, harness_dir, is_default) "
                "VALUES (12, 'dsh_默认', 'dsh', 'harness/dsh/harness-12', 1)"
            )
            conn.execute(
                "INSERT INTO harness_config_versions (id, config_id, version, status, created_at) "
                "VALUES (35, 12, '21.1', 'published', '2026-12-22 09:13:42')"
            )

        ctx = chain_executor.StageExecutionContext(
            batch_id="Chain-20261222-284",
            case_id="1000_0_q1",
            stage_index=0,
            node_id="stage-1-produce",
            attempt=1,
            execution_mode="produce_and_verify",
            harness_type="lego",
            specialty="frontend",
            obs_root="obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-284",
            stage_obs_uri="obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-284/tasks/1000_0_q1/stage-1-produce/attempt-001/",
            traj_uuid="u-284",
            image_name="swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03-dsh-subagent-2522",
            sandbox_type="linux",
            sandbox_config_id=None,
            code_repo_id=None,
            batch_code_source={},
            verifier_code_source={},
            model_slots={"main": {"id": "deepseek-v4.1-flash-1214", "route": "template"}},
            queue_id="q-fe",
            verifier_config={"enable_rules": True},
            stage_params={"scheme_preset": "dsh_scheme_27"},  # harness_config_id intentionally omitted
            input_spec={},
            upstream_context={},
            runner_mode="hive_sandbox",
        )

        # Case A: Inherits DB default harness-12 (v21.1) without needing env vars
        bundle = chain_hive_sandbox.resolve_stage_sandbox_bundle(ctx, sandbox_suffix="abc999")
        assert bundle.harness_config_source == "db_default"
        assert bundle.harness_config_id == 12
        assert bundle.harness_config_version == "21.1"
        assert bundle.dsh_settings["credentials"]["CUSTOM_API_KEY"] == "db-h12-main-key_abc999"
        assert bundle.user_proxy_model["main"]["model"] == "deepseek-v4.1-flash-1214"
        assert bundle.user_proxy_model["main"]["base_url"] == "http://llm-gateway.example.internal:8082/v1"
        assert bundle.user_proxy_model["main"]["api_key"] == "db-h12-main-key_abc999"
        assert bundle.user_proxy_model["user_simulator"]["api_key"] == "db-h12-sim-key_abc999"
        assert bundle.user_proxy_model["user_simulator"]["base_url"] == "http://llm-proxy.example.internal:8084/v1"
        assert any(e["name"] == "SERPER_API_KEY" and e["value"] == "db-h12-serper-secret" for e in bundle.env)

        summary = bundle.sanitized_summary()
        assert summary["harness_config_source"] == "db_default"
        assert summary["main_override_synced"] is True
        assert summary["main_api_key_configured"] is True
        assert summary["simulator_api_key_configured"] is True
        summary_blob = json.dumps(summary, ensure_ascii=False)
        for secret in ("db-h12-main-key", "db-h12-sim-key", "db-h12-exa-key", "db-h12-serper-secret"):
            assert secret not in summary_blob

        # Case B: Host env overrides DB default credentials & gateways explicitly
        monkeypatch.setenv("CUSTOM_API_KEY", "env-override-main-key")
        monkeypatch.setenv("CHAIN_MAIN_MODEL_BASE_URL", "http://llm-gateway.example.internal:8082")
        monkeypatch.setenv("SIMULATOR_OPENAI_API_KEY", "env-override-sim-key")
        monkeypatch.setenv("SIMULATOR_OPENAI_BASE_URL", "http://llm-gateway.example.internal:8082")
        bundle_env = chain_hive_sandbox.resolve_stage_sandbox_bundle(ctx, sandbox_suffix="env777")
        assert bundle_env.dsh_settings["credentials"]["CUSTOM_API_KEY"] == "env-override-main-key_env777"
        assert bundle_env.user_proxy_model["main"]["base_url"] == "http://llm-gateway.example.internal:8082/v1"
        assert bundle_env.user_proxy_model["main"]["api_key"] == "env-override-main-key_env777"
        assert bundle_env.user_proxy_model["user_simulator"]["base_url"] == "http://llm-gateway.example.internal:8082/v1"
        assert bundle_env.user_proxy_model["user_simulator"]["api_key"] == "env-override-sim-key_env777"

        # Case C: Explicit opt-out falls back cleanly to built-in sanitized scheme=27 blueprint
        monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
        monkeypatch.delenv("SIMULATOR_OPENAI_API_KEY", raising=False)
        ctx.stage_params["use_db_default_harness"] = False
        bundle_builtin = chain_hive_sandbox.resolve_stage_sandbox_bundle(ctx)
        assert bundle_builtin.harness_config_source == "builtin_scheme_27"
        assert bundle_builtin.user_proxy_model["user_simulator"]["api_key"] == ""

    def test_team285_options_image_compatibility_and_host_error_enrichment(self, hive_chain_env):
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO images (id, name, address, os, enabled) VALUES "
                "(9, 'multiharness:26.11.4', 'swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4', 'linux', 1), "
                "(14, 'multiharness:26.12.02-dsh-tools-fix-v9', 'swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.02-dsh-tools-fix-v9', 'linux', 1), "
                "(15, 'multiharness:26.12.03-dsh-subagent-2522', 'swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03-dsh-subagent-2522', 'linux', 1), "
                "(19, 'Student R10 261207', 'swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.07-student-r10-recovery', 'linux', 1)"
            )

        client = hive_chain_env["client"]
        headers = hive_chain_env["headers"]
        resp = client.get("/api/chains/options", headers=headers)
        assert resp.status_code == 200
        opts = resp.json()
        assert "lego_image_recommendation" in opts
        assert "multiharness:26.12.03-dsh-subagent-2522" in opts["lego_image_recommendation"]["recommended_tags"]

        by_id = {img["id"]: img for img in opts["images"]}
        assert by_id[9]["lego_compat_tier"] == "legacy"
        assert by_id[9]["recommended_for_lego_1221"] is False
        assert by_id[14]["lego_compat_tier"] == "recommended"
        assert by_id[14]["recommended_for_lego_1221"] is True
        assert by_id[15]["lego_compat_tier"] == "recommended"
        assert by_id[15]["recommended_for_lego_1221"] is True
        assert by_id[19]["lego_compat_tier"] == "student"

        # Host-side enrichment for legacy batch code repos emitting raw DshEmitError / OpenAIError
        code1, msg1 = chain_hive_sandbox.enrich_sandbox_stage_error(
            "PRODUCE_EXCEPTION",
            "DshEmitError: Missing precompiled tool version for DSH_HERMES_ROOT: 0.18.2",
            image_name="swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
        )
        assert code1 == "PRECOMPILED_TOOL_MISSING"
        assert "DSH_HERMES_ROOT=0.18.2" in msg1
        assert "multiharness:26.12.03-dsh-subagent-2522" in msg1
        # Idempotent (never appends guidance twice)
        code1b, msg1b = chain_hive_sandbox.enrich_sandbox_stage_error(code1, msg1, image_name="multiharness:26.11.4")
        assert code1b == code1 and msg1b == msg1

        code2, msg2 = chain_hive_sandbox.enrich_sandbox_stage_error(
            "PRODUCE_EXCEPTION",
            "OpenAIError: The api_key client option must be set either by passing api_key to the client or by setting the OPENAI_API_KEY environment variable",
        )
        assert code2 == "SIMULATOR_API_KEY_MISSING"
        assert "SIMULATOR_OPENAI_API_KEY" in msg2


class TestTeam287KeyGenAndAuthAttribution:
    """TEAM-287: key_gen.yaml dynamic API key provisioning, batch cache, suffix_api_keys, Fail-Closed & MODEL_AUTH_FAILED."""

    def test_key_gen_dynamic_mint_all_roles_cache_reuse_zero_leak_and_suffix_policy(
        self, hive_chain_env, tmp_path: Path, monkeypatch
    ):
        for var in (
            "CUSTOM_API_KEY",
            "DEEPSEEK_API_KEY",
            "OPENAI_API_KEY",
            "SIMULATOR_OPENAI_API_KEY",
            "USER_SIMULATOR_API_KEY",
            "EVALUATOR_API_KEY",
            "SIMULATOR_OPENAI_BASE_URL",
            "CHAIN_MAIN_MODEL_BASE_URL",
        ):
            monkeypatch.delenv(var, raising=False)
        chain_hive_sandbox.clear_batch_model_key_cache()
        chain_hive_sandbox.set_model_key_requester(None)

        sdir = hive_chain_env["settings_dir"]
        gateway_secret_token = "tok-super-secret-32chars-never-leak-99"
        (sdir / "key_gen.yaml").write_text(
            "endpoints:\n"
            "  - match: 'llm-gateway.example.internal:8082'\n"
            "    method: GET\n"
            "    endpoint: /api/invite\n"
            "    params:\n"
            f"      token: {gateway_secret_token}\n"
            "    response_key_field: api_key\n"
            "default:\n"
            "  base_url: http://llm-proxy.example.internal:8084\n"
            "  method: POST\n"
            "  endpoint: /api/invite\n"
            "  response_key_field: key\n"
            "timeout: 15\n",
            encoding="utf-8",
        )
        # Seed harness-12 DB default with short placeholders (len=8 and len=5) just like hive-1219
        h12_v21 = sdir / "harness" / "dsh" / "harness-12" / "21.1"
        h12_v21.mkdir(parents=True, exist_ok=True)
        (h12_v21 / "dsh_settings.yaml").write_text(
            "agent-default-model:\n"
            "  provider: custom\n"
            "  model: claude-opus-4-7\n"
            "llm-pi-ai:\n"
            "  providers:\n"
            "    custom:\n"
            "      apiKeyEnv: CUSTOM_API_KEY\n"
            "      api: anthropic-messages\n"
            "      baseURL: http://llm-gateway.example.internal:8082/\n"
            "      models:\n"
            "        - id: claude-opus-4-7\n"
            "credentials:\n"
            "  CUSTOM_API_KEY: sk-dummy\n",
            encoding="utf-8",
        )
        (h12_v21 / "user_proxy_model.json").write_text(
            json.dumps({
                "user_simulator": {
                    "model": "gemini-3-flash-preview",
                    "base_url": "http://llm-proxy.example.internal:8084",
                    "api_key": "short",
                }
            }),
            encoding="utf-8",
        )
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO harness_configs (id, name, harness_type, harness_dir, is_default) "
                "VALUES (12, 'dsh_默认', 'dsh', 'harness/dsh/harness-12', 1)"
            )
            conn.execute(
                "INSERT INTO harness_config_versions (id, config_id, version, status, created_at) "
                "VALUES (35, 12, '21.1', 'published', '2026-12-22 09:13:42')"
            )

        calls: list[dict[str, Any]] = []
        minted_main = "sk-live-minted-main-key-abcdef123456"
        minted_sim = "sk-live-minted-sim-key-abcdef123456"
        minted_eval = "sk-live-minted-eval-key-abcdef123456"

        class _FakeAsyncClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, params=None, **kw):
                calls.append({"method": "GET", "url": url, "params": dict(params or {})})
                nm = str((params or {}).get("name") or "")
                assert (params or {}).get("token") == gateway_secret_token
                assert (params or {}).get("invite_code") == "self_host"
                key_val = minted_sim if nm.endswith("_simulator") else (minted_eval if nm.endswith("_evaluator") else minted_main)
                req = httpx.Request("GET", url, params=params)
                return httpx.Response(200, json={"api_key": key_val}, request=req)

        import api.services.model_key_gen as mkg
        monkeypatch.setattr(mkg.httpx, "AsyncClient", _FakeAsyncClient)

        ctx = chain_executor.StageExecutionContext(
            batch_id="Chain-20261222-287",
            case_id="1000_0_q1",
            stage_index=0,
            node_id="stage-1-produce",
            attempt=1,
            execution_mode="produce_and_verify",
            harness_type="dsh",
            specialty="frontend",
            obs_root="obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-287",
            stage_obs_uri="obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-287/tasks/1000_0_q1/stage-1-produce/attempt-001/",
            traj_uuid="u-287",
            image_name="swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.12.03-dsh-subagent-2522",
            sandbox_type="linux",
            sandbox_config_id=None,
            code_repo_id=None,
            batch_code_source={},
            verifier_code_source={},
            model_slots={
                "main": {
                    "id": "deepseek-v4.1-flash-1214",
                    "url": "http://llm-gateway.example.internal:8082/v1",
                    "invite_code": "self_host",
                    "route": "template",
                },
                "simulator": {
                    "id": "deepseek-v4.1-flash-1017",
                    "base_url": "http://llm-gateway.example.internal:8082/v1",
                    "invite_code": "self_host",
                    "route": "template",
                },
                "evaluator": {
                    "id": "deepseek-v4.1-flash-1017",
                    "url": "http://llm-gateway.example.internal:8082/",
                    "invite_code": "self_host",
                    "route": "template",
                },
            },
            queue_id="q-fe",
            verifier_config={"enable_rules": True},
            stage_params={},
            input_spec={},
            upstream_context={},
            runner_mode="hive_sandbox",
        )

        # Resolve twice concurrently for two cases in the same batch -> single-flight cache reuse!
        async def _resolve_pair():
            ctx2 = copy.deepcopy(ctx)
            ctx2.case_id = "1000_1_q1"
            return await asyncio.gather(
                chain_hive_sandbox.resolve_stage_sandbox_bundle_async(ctx, sandbox_suffix="sfx001"),
                chain_hive_sandbox.resolve_stage_sandbox_bundle_async(ctx2, sandbox_suffix="sfx002"),
            )

        b1, b2 = asyncio.run(_resolve_pair())

        # Exactly 3 calls total across 2 concurrent cases (main, simulator, evaluator cached per batch)
        assert len(calls) == 3

        # Real minted keys injected cleanly WITHOUT unwanted _<suffix> for standard new-api deepseek models
        assert b1.dsh_settings["credentials"]["CUSTOM_API_KEY"] == minted_main
        assert b1.user_proxy_model["main"]["api_key"] == minted_main
        assert b1.user_proxy_model["main"]["base_url"] == "http://llm-gateway.example.internal:8082/v1"
        assert b1.user_proxy_model["main"]["model"] == "deepseek-v4.1-flash-1214"
        assert b1.user_proxy_model["user_simulator"]["api_key"] == minted_sim
        assert b1.user_proxy_model["user_simulator"]["base_url"] == "http://llm-gateway.example.internal:8082/v1"
        assert b1.user_proxy_model["user_simulator"]["model"] == "deepseek-v4.1-flash-1017"
        assert b1.user_proxy_model["evaluator"]["api_key"] == minted_eval
        assert b1.user_proxy_model["evaluator"]["base_url"] == "http://llm-gateway.example.internal:8082/v1"
        assert b1.suffix_api_keys is False
        assert b2.dsh_settings["credentials"]["CUSTOM_API_KEY"] == minted_main

        # Sanitized summary exposes key_gen source & booleans, ZERO plaintext keys or gateway tokens
        summary = b1.sanitized_summary()
        assert summary["api_key_source"] == "key_gen"
        assert summary["has_api_key"] is True
        assert summary["main_api_key_source"] == "key_gen"
        assert summary["simulator_api_key_source"] == "key_gen"
        assert summary["evaluator_api_key_source"] == "key_gen"
        summary_blob = json.dumps(summary, ensure_ascii=False)
        for sec in (minted_main, minted_sim, minted_eval, gateway_secret_token):
            assert sec not in summary_blob

        # Explicit suffix_api_keys=True is strictly respected even for key_gen keys
        ctx_sfx = copy.deepcopy(ctx)
        ctx_sfx.stage_params = {"suffix_api_keys": True}
        b_sfx = asyncio.run(chain_hive_sandbox.resolve_stage_sandbox_bundle_async(ctx_sfx, sandbox_suffix="sfx999"))
        assert b_sfx.dsh_settings["credentials"]["CUSTOM_API_KEY"] == f"{minted_main}_sfx999"
        assert b_sfx.user_proxy_model["user_simulator"]["api_key"] == f"{minted_sim}_sfx999"
        assert b_sfx.suffix_api_keys is True
        assert len(calls) == 3  # Still cached!

        # Priority 1: explicit valid env var overrides key_gen
        monkeypatch.setenv("CUSTOM_API_KEY", "sk-explicit-env-wins-over-keygen-0001")
        b_env = asyncio.run(chain_hive_sandbox.resolve_stage_sandbox_bundle_async(ctx, sandbox_suffix="sfx777"))
        assert b_env.sanitized_summary()["main_api_key_source"] == "env"
        assert "sk-explicit-env-wins-over-keygen-0001" in b_env.dsh_settings["credentials"]["CUSTOM_API_KEY"]

        # Cache eviction on batch end
        cleared = chain_hive_sandbox.clear_batch_model_key_cache("Chain-20261222-287")
        assert cleared == 3

    def test_key_gen_failure_is_fail_closed_and_redacts_gateway_token(
        self, hive_chain_env, tmp_path: Path, monkeypatch
    ):
        for var in ("CUSTOM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
            monkeypatch.delenv(var, raising=False)
        chain_hive_sandbox.clear_batch_model_key_cache()
        chain_hive_sandbox.set_model_key_requester(None)

        sdir = hive_chain_env["settings_dir"]
        gw_secret = "tok-secret-never-appear-in-error-8888"
        (sdir / "key_gen.yaml").write_text(
            "endpoints:\n"
            "  - match: 'llm-gateway.example.internal:8082'\n"
            "    method: GET\n"
            "    endpoint: /api/invite\n"
            "    params:\n"
            f"      token: {gw_secret}\n"
            "    response_key_field: api_key\n"
            "timeout: 10\n",
            encoding="utf-8",
        )

        class _FailingAsyncClient:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, params=None, **kw):
                req = httpx.Request("GET", f"{url}?invite_code=bad&token={gw_secret}")
                return httpx.Response(403, json={"message": f"Invalid invite_code for token={gw_secret}"}, request=req)

        import api.services.model_key_gen as mkg
        monkeypatch.setattr(mkg.httpx, "AsyncClient", _FailingAsyncClient)

        ctx = chain_executor.StageExecutionContext(
            batch_id="Chain-20261222-287-fail",
            case_id="c1",
            stage_index=0,
            node_id="s1",
            attempt=1,
            execution_mode="produce_only",
            harness_type="dsh",
            specialty="general",
            obs_root="obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-287-fail",
            stage_obs_uri="obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-287-fail/tasks/c1/s1/attempt-001/",
            traj_uuid="u-fail",
            image_name="multiharness:26.12.03-dsh-subagent-2522",
            sandbox_type="linux",
            sandbox_config_id=None,
            code_repo_id=None,
            batch_code_source={},
            verifier_code_source={},
            model_slots={
                "main": {
                    "id": "deepseek-v4.1-flash-1214",
                    "base_url": "http://llm-gateway.example.internal:8082/v1",
                    "invite_code": "bad_code",
                }
            },
            queue_id="",
            verifier_config={},
            stage_params={},
            input_spec={},
            upstream_context={},
            runner_mode="hive_sandbox",
        )

        with pytest.raises(chain_hive_sandbox.HiveSandboxError) as exc_info:
            asyncio.run(chain_hive_sandbox.resolve_stage_sandbox_bundle_async(ctx))
        assert exc_info.value.error_code == "MODEL_KEY_GEN_FAILED"
        assert gw_secret not in str(exc_info.value)
        assert "llm-gateway.example.internal:8082" in str(exc_info.value)

        # Unmatched host when endpoints are explicitly defined -> Fail-Closed MODEL_KEY_GEN_FAILED
        ctx_unmatched = copy.deepcopy(ctx)
        ctx_unmatched.model_slots["main"]["base_url"] = "http://llm-gateway.example.internal:8082/v1"
        with pytest.raises(chain_hive_sandbox.HiveSandboxError) as exc_unmatched:
            asyncio.run(chain_hive_sandbox.resolve_stage_sandbox_bundle_async(ctx_unmatched))
        assert exc_unmatched.value.error_code == "MODEL_KEY_GEN_FAILED"

    def test_enrich_error_maps_401_invalid_token_to_model_auth_failed_and_runner_mode_auto(
        self, monkeypatch
    ):
        raw_log = (
            '2026-12-22 19:46:56 [ERROR] Agent 执行失败: {"message": "401: '
            '{\\"code\\":\\"invalid_token\\",\\"message\\":\\"Invalid token (sk-secretkey1234567890abcdef)\\",'
            '\\"type\\":\\"new_api_error\\"}", "code": "AUTH"}'
        )
        code, msg = chain_hive_sandbox.enrich_sandbox_stage_error(
            "PRODUCE_TRAJECTORY_MISSING",
            "真实生产执行完成，但未产出任何有效轨迹文件",
            logs_text=raw_log,
            model_base_url="http://llm-gateway.example.internal:8082/v1",
        )
        assert code == "MODEL_AUTH_FAILED"
        assert "llm-gateway.example.internal:8082/v1" in msg
        assert "key_gen.yaml" in msg
        assert "sk-secretkey1234567890abcdef" not in msg
        # Idempotent
        code2, msg2 = chain_hive_sandbox.enrich_sandbox_stage_error(code, msg, logs_text=raw_log)
        assert code2 == code and msg2 == msg

        # runner_mode=auto resolves to hive_sandbox when cluster controlplane env is set
        for var in ("CHAIN_RUNNER_MODE", "CHAIN_CONTROLPLANE_URL", "OMNI_ENV_CONTROLPLANE_URL", "HIVE_CONTROLPLANE_URL"):
            monkeypatch.delenv(var, raising=False)
        assert chain_executor.resolve_effective_runner_mode("auto") == "local_sandbox"
        monkeypatch.setenv("CHAIN_CONTROLPLANE_URL", "http://controlplane.example.internal:30081")
        assert chain_executor.resolve_effective_runner_mode("auto") == "hive_sandbox"
        monkeypatch.setenv("CHAIN_RUNNER_MODE", "auto")
        assert chain_executor.resolve_effective_runner_mode("auto") == "hive_sandbox"
        assert chain_executor.resolve_effective_runner_mode("local_sandbox") == "local_sandbox"
        monkeypatch.setenv("CHAIN_RUNNER_MODE", "local_sandbox")
        assert chain_executor.resolve_effective_runner_mode("auto") == "local_sandbox"

    def test_package_local_dir_overlays_missing_chain_runner_glue(self, tmp_path: Path):
        legacy_dir = tmp_path / "release_20261217_task"
        (legacy_dir / "src").mkdir(parents=True)
        (legacy_dir / "harness_automation.py").write_text("# legacy tag code\n", encoding="utf-8")

        host_task_dir = tmp_path / "host_openclaw_task"
        (host_task_dir / "src").mkdir(parents=True)
        (host_task_dir / "chain_stage_runner.py").write_text("# host runner\n", encoding="utf-8")
        (host_task_dir / "src" / "chain_stage_glue.py").write_text("# host glue\n", encoding="utf-8")

        tar_out = tmp_path / "batch_code.tar.gz"
        chain_hive_sandbox._package_local_dir_to_tar(
            legacy_dir,
            tar_out,
            top_name="openclaw-task",
            overlay_files={
                "chain_stage_runner.py": host_task_dir / "chain_stage_runner.py",
                "src/chain_stage_glue.py": host_task_dir / "src" / "chain_stage_glue.py",
            },
        )
        import tarfile
        with tarfile.open(tar_out, "r:gz") as tf:
            names = set(tf.getnames())
        assert "openclaw-task/harness_automation.py" in names
        assert "openclaw-task/chain_stage_runner.py" in names
        assert "openclaw-task/src/chain_stage_glue.py" in names

    def test_sandbox_infers_sibling_environments_obs_when_omitted_chain_011_repro(
        self, hive_chain_env, tmp_path: Path, monkeypatch
    ):
        """TEAM-286 回归（复现 Chain-20261223-011）：environments_obs 留空但 task config 含 user_dir 时自动推导同级 environments/ 拉取。"""
        cluster = _FakeOmniEnvCluster(tmp_path / "fake_cluster_sibling_env")
        cluster.start()
        monkeypatch.setenv("OMNI_ENV_CONTROLPLANE_URL", cluster.cp_url)
        monkeypatch.setenv("OMNI_ENV_API_KEY", "test-cp-runtime-key")
        monkeypatch.setenv("CHAIN_HIVE_TRANSPORT", "http")
        monkeypatch.setenv("CHAIN_OBS_UPLOAD", "disabled")

        tc_root = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/261221_frontend_simulation_13620_lego_dsv41f/task_configs"
        expected_env_prefix = (
            "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/"
            "261221_frontend_simulation_13620_lego_dsv41f/environments/"
            "rev-4bded2806b5b4a40bff4c0b77e4e9132/teacher/1000_0_q1/"
        )

        fake_obs_bin = tmp_path / "fake_obsutil_sibling.py"
        obs_log = tmp_path / "obs_sibling_calls.log"
        fake_obs_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"with open({str(obs_log)!r}, 'a', encoding='utf-8') as f:\n"
            "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if len(sys.argv) >= 4 and sys.argv[1] == 'cp' and sys.argv[2].endswith('1000_0_q1.json'):\n"
            "    dst = Path(sys.argv[3])\n"
            "    dst.parent.mkdir(parents=True, exist_ok=True)\n"
            "    dst.write_text(json.dumps({\n"
            "        'input_dir': {\n"
            "            'agent_dir': 'agents',\n"
            "            'skill_dir': 'skills',\n"
            "            'user_dir': {\n"
            "                'path': 'environments/rev-4bded2806b5b4a40bff4c0b77e4e9132/teacher/1000_0_q1',\n"
            "                'profile_file': 'user_profile.json',\n"
            "            },\n"
            "        },\n"
            "        'queries': [{'agent_name': 'main', 'text': 'demo', 'evaluate': {'rubrics_ref': 'user_queries.json#/0/evaluate/0/custom_rubrics'}}],\n"
            "    }), encoding='utf-8')\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        os.chmod(fake_obs_bin, 0o755)
        monkeypatch.setitem(chain_hive_sandbox.DSH_SCHEME_27_BLUEPRINT["s3"], "s3_download_script", str(fake_obs_bin))

        try:
            client = hive_chain_env["client"]
            headers = hive_chain_env["headers"]
            # Notice environments_obs is intentionally omitted (empty ""), matching Chain-20261223-011!
            resp = client.post(
                "/api/chains",
                json={
                    "name": "chain-011-omitted-environments-obs-fallback",
                    "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-286/chain-011-fallback",
                    "runner_mode": "hive_sandbox",
                    "auto_start": True,
                    "task_configs_obs": tc_root,
                    "stages": [
                        {
                            "node_id": "stage-1-produce",
                            "execution_mode": "produce_only",
                            "stage_params": {"produce_driver": "placeholder", "obs_upload_mode": "disabled"},
                        }
                    ],
                    "cases": [
                        {
                            "case_id": "1000_0_q1",
                            "obs_inputs": {
                                "task_config_obs": f"{tc_root}/1000_0_q1.json",
                            },
                        }
                    ],
                },
                headers=headers,
            )
            assert resp.status_code == 200, resp.text
            batch_id = resp.json()["id"]
            done = _wait_batch(client, headers, batch_id, timeout=25.0)
            assert done["status"] == "completed"
            assert done["case_counts"]["completed"] == 1

            recorded = obs_log.read_text(encoding="utf-8")
            assert expected_env_prefix in recorded
            assert "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/261221_frontend_simulation_13620_lego_dsv41f/environments/ " not in recorded

            logs_resp = client.get(f"/api/chains/{batch_id}/cases/1000_0_q1/stages/0/logs", headers=headers)
            assert logs_resp.status_code == 200, logs_resp.text
            run_logs = logs_resp.json()["logs"]
            assert "[hive-sandbox] inferred sibling environments_obs from task_configs_obs:" in run_logs
            assert "[hive-sandbox] OBS inputs staged in sandbox" in run_logs
        finally:
            cluster.stop()

    def test_sandbox_inferred_sibling_environments_obs_failure_gives_clear_guidance(
        self, hive_chain_env, tmp_path: Path, monkeypatch
    ):
        """失败分支测试：未配置 environments_obs 且自动推导的同级 environments/ 拉取失败时，返回含明确指引的 SANDBOX_OBS_STAGE_FAILED。"""
        cluster = _FakeOmniEnvCluster(tmp_path / "fake_cluster_sibling_env_fail")
        cluster.start()
        monkeypatch.setenv("OMNI_ENV_CONTROLPLANE_URL", cluster.cp_url)
        monkeypatch.setenv("OMNI_ENV_API_KEY", "test-cp-runtime-key")
        monkeypatch.setenv("CHAIN_HIVE_TRANSPORT", "http")
        monkeypatch.setenv("CHAIN_OBS_UPLOAD", "disabled")

        tc_root = "obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/261221/missing_sibling_ds/task_configs"
        fake_obs_bin = tmp_path / "fake_obsutil_sibling_fail.py"
        fake_obs_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "if len(sys.argv) >= 4 and sys.argv[1] == 'cp' and sys.argv[2].endswith('1000_0_q1.json'):\n"
            "    dst = Path(sys.argv[3])\n"
            "    dst.parent.mkdir(parents=True, exist_ok=True)\n"
            "    dst.write_text(json.dumps({\n"
            "        'input_dir': {'user_dir': {'path': 'environments/rev-1/teacher/1000_0_q1'}},\n"
            "    }), encoding='utf-8')\n"
            "    sys.exit(0)\n"
            "print('Error: NoSuchKey environments/rev-1/teacher/1000_0_q1/', file=sys.stderr)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        os.chmod(fake_obs_bin, 0o755)
        monkeypatch.setitem(chain_hive_sandbox.DSH_SCHEME_27_BLUEPRINT["s3"], "s3_download_script", str(fake_obs_bin))

        try:
            client = hive_chain_env["client"]
            headers = hive_chain_env["headers"]
            resp = client.post(
                "/api/chains",
                json={
                    "name": "chain-011-omitted-env-fail-guidance",
                    "obs_root": "obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/team-286/chain-011-fail",
                    "runner_mode": "hive_sandbox",
                    "auto_start": True,
                    "task_configs_obs": tc_root,
                    "stages": [
                        {
                            "node_id": "stage-1-produce",
                            "execution_mode": "produce_only",
                            "stage_params": {"produce_driver": "placeholder", "obs_upload_mode": "disabled"},
                        }
                    ],
                    "cases": [
                        {
                            "case_id": "1000_0_q1",
                            "obs_inputs": {
                                "task_config_obs": f"{tc_root}/1000_0_q1.json",
                            },
                        }
                    ],
                },
                headers=headers,
            )
            assert resp.status_code == 200, resp.text
            batch_id = resp.json()["id"]
            _wait_batch(client, headers, batch_id, timeout=25.0)
            logs_resp = client.get(f"/api/chains/{batch_id}/cases/1000_0_q1/stages/0/logs", headers=headers)
            assert logs_resp.status_code == 200, logs_resp.text
            run_info = logs_resp.json()["run"]
            assert run_info["error_code"] == "SANDBOX_OBS_STAGE_FAILED"
            assert "environments_obs" in (run_info["error_message"] or "")
            assert "missing_sibling_ds/environments" in (run_info["error_message"] or "")
            assert set(cluster.closed_ids) == set(cluster.created_ids)
        finally:
            cluster.stop()
