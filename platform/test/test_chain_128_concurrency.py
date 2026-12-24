"""Unit & concurrency stress tests for 128-way HIVE native chain execution (TEAM-274).

Verifies all code-layer 128-concurrency bottleneck fixes without any network/LLM calls:
1. Process-wide refcounted SOCKS5->HTTP bridge sharing across concurrent HttpOmniEnvClient instances.
2. Single-flight per-(batch, stage) code-bundle tarball cache + automatic cleanup on batch finish.
3. Short-burst create/upload semaphores smoothing 128-way ramp while preserving full 128 steady-state concurrency.
4. Transient HTTP 503 retry on idempotent POST /api/v1/sandboxes creation.
5. Bounded CHAIN_OBS_UPLOAD_CONCURRENCY semaphore in chain_obs_uploader.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any, Mapping, Optional

import httpx
import pytest

HIVE_PLATFORM_DIR = Path(__file__).resolve().parents[1]
if str(HIVE_PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(HIVE_PLATFORM_DIR))

from api.services import chain_executor, chain_hive_sandbox, chain_obs_uploader  # noqa: E402


def _make_bundle(
    *,
    cp_url: str = "http://controlplane.example.internal:30081",
    proxy_url: str = "socks5h://127.0.0.1:19999",
) -> chain_hive_sandbox.ResolvedSandboxBundle:
    return chain_hive_sandbox.ResolvedSandboxBundle(
        sandbox_type="linux",
        sandbox_key="x86_cpu",
        sandbox_namespace="omni-env-default-worker",
        cluster_id="internal-green-prod-worker-2",
        architecture="x86",
        image="swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
        resources={"cpu_request": "1", "cpu_limit": "2", "memory_request": "3Gi", "memory_limit": "4Gi"},
        lease_ttl_seconds=900,
        max_ttl_seconds=36000,
        wait_timeout_seconds=120,
        controlplane_base_url=cp_url,
        controlplane_api_key="test-cp-key",
        dataplane_proxy_url=proxy_url,
        controlplane_proxy_url=proxy_url,
        no_proxy="",
        env=[],
        s3_uploader_script="/home/ma-user/obsutil/obsutil",
        s3_download_script="/home/ma-user/obsutil/obsutil",
        s3_bucket_name="obs://s3-asset-b-hd-cce-aifm-nlp-exp",
        dsh_settings={},
        user_proxy_model={},
        suffix_api_keys=False,
    )


def test_shared_socks_http_bridge_reuses_single_server_across_concurrent_clients():
    bundle = _make_bundle(proxy_url="socks5h://127.0.0.1:28991")
    clients = [chain_hive_sandbox.HttpOmniEnvClient(bundle) for _ in range(16)]
    try:
        urls = [c._resolve_http_proxy(bundle.dataplane_proxy_url) for c in clients]
        assert len(set(urls)) == 1
        assert urls[0].startswith("http://127.0.0.1:")
        # Controlplane resolves to the exact same shared local bridge
        cp_urls = [c._resolve_http_proxy(bundle.controlplane_proxy_url) for c in clients]
        assert set(cp_urls) == set(urls)
        for c in clients:
            assert len(c._socks_bridges) == 1

        key = ("127.0.0.1", 28991)
        assert key in chain_hive_sandbox._SHARED_SOCKS_BRIDGES
        shared_bridge, refcount = chain_hive_sandbox._SHARED_SOCKS_BRIDGES[key]
        assert refcount == 16
        assert shared_bridge.is_alive()

        # Closing 15 clients keeps the single shared bridge alive without shutdown stalls
        for c in clients[:-1]:
            asyncio.run(c.close())
            assert len(c._socks_bridges) == 0
        assert key in chain_hive_sandbox._SHARED_SOCKS_BRIDGES
        assert chain_hive_sandbox._SHARED_SOCKS_BRIDGES[key][1] == 1
        assert shared_bridge.is_alive()

        # Closing the final client stops and removes the shared bridge cleanly
        asyncio.run(clients[-1].close())
        assert len(clients[-1]._socks_bridges) == 0
        assert key not in chain_hive_sandbox._SHARED_SOCKS_BRIDGES
        assert not shared_bridge.is_alive()
    finally:
        for c in clients:
            asyncio.run(c.close())


def test_128_concurrent_stages_single_flight_code_tar_and_burst_semaphores(
    tmp_path: Path, monkeypatch
):
    """128 concurrent sandboxes share ONE code sync+tar build, smooth create/upload bursts,
    and still achieve high simultaneous in-flight execution concurrency (> create/upload limits)."""
    monkeypatch.setenv("CHAIN_SANDBOX_CREATE_CONCURRENCY", "8")
    monkeypatch.setenv("CHAIN_SANDBOX_UPLOAD_CONCURRENCY", "4")
    monkeypatch.setenv("CHAIN_OBS_UPLOAD", "disabled")

    fake_batch_dir = tmp_path / "openclaw_task"
    fake_batch_dir.mkdir()
    (fake_batch_dir / "chain_stage_runner.py").write_text("print('ok')\n", encoding="utf-8")

    fake_verifier_dir = tmp_path / "verifier_src"
    fake_verifier_dir.mkdir()
    (fake_verifier_dir / "rule_filter.py").write_text("# verifier\n", encoding="utf-8")

    metrics = {
        "code_prep_calls": 0,
        "tar_pack_calls": 0,
        "active_creates": 0,
        "peak_creates": 0,
        "active_uploads": 0,
        "peak_uploads": 0,
        "active_running": 0,
        "peak_running": 0,
        "created_ids": [],
        "closed_ids": [],
    }
    real_pack = chain_hive_sandbox._package_local_dir_to_tar

    def _counting_pack(*args, **kwargs):
        metrics["tar_pack_calls"] += 1
        return real_pack(*args, **kwargs)

    monkeypatch.setattr(chain_hive_sandbox, "_package_local_dir_to_tar", _counting_pack)

    async def _fake_prepare_dual(ctx: Any, prep_ws: Path) -> dict[str, Any]:
        metrics["code_prep_calls"] += 1
        await asyncio.sleep(0.02)
        return {
            "configured": True,
            "batch_dir": str(fake_batch_dir),
            "verifier_dir": str(fake_verifier_dir),
            "runner_script": fake_batch_dir / "chain_stage_runner.py",
            "provenance": {"isolated": True, "verifier": {"ref": "release-20261217"}},
        }

    class _StressSandboxClient:
        def __init__(self, bundle: chain_hive_sandbox.ResolvedSandboxBundle) -> None:
            self.bundle = bundle
            self.sandbox_id = ""
            self.cluster_ingress_addr = "http://198.51.100.1:30082"
            self._spec_payload: dict[str, Any] = {}
            self._poll_count = 0

        async def create_and_wait_ready(self, bundle, *, sandbox_id: str) -> str:
            metrics["active_creates"] += 1
            metrics["peak_creates"] = max(metrics["peak_creates"], metrics["active_creates"])
            try:
                await asyncio.sleep(0.01)
                self.sandbox_id = sandbox_id
                metrics["created_ids"].append(sandbox_id)
                return sandbox_id
            finally:
                metrics["active_creates"] -= 1

        async def upload_file(self, local_path: str | Path, remote_path: str) -> None:
            p = Path(local_path)
            assert p.is_file() and p.stat().st_size > 0
            if remote_path.endswith("stage_spec.json"):
                self._spec_payload = json.loads(p.read_text(encoding="utf-8"))
            if remote_path.endswith(".tar.gz"):
                metrics["active_uploads"] += 1
                metrics["peak_uploads"] = max(metrics["peak_uploads"], metrics["active_uploads"])
                try:
                    await asyncio.sleep(0.008)
                finally:
                    metrics["active_uploads"] -= 1

        async def exec_command(
            self,
            command: list[str],
            *,
            timeout: int = 300,
            cwd: str = "",
            env: Optional[Mapping[str, str]] = None,
            idempotent: bool = False,
        ) -> chain_hive_sandbox.SandboxExecOutcome:
            if len(command) >= 3 and "--launch" in command:
                metrics["active_running"] += 1
                metrics["peak_running"] = max(metrics["peak_running"], metrics["active_running"])
                return chain_hive_sandbox.SandboxExecOutcome(
                    exit_code=0,
                    stdout='__CHAIN_DETACHED_LAUNCH__{"wrapper_pid": 1234}\n',
                )
            if len(command) >= 3 and "--poll" in command:
                self._poll_count += 1
                if self._poll_count == 1:
                    await asyncio.sleep(0.18)
                    state = {"exited": False, "alive": True, "offset": 0, "total_size": 0, "chunk_b64": ""}
                else:
                    metrics["active_running"] -= 1
                    state = {
                        "exited": True,
                        "alive": False,
                        "exit_info": {"exit_code": 0, "elapsed_seconds": 0.2},
                        "offset": 0,
                        "total_size": 0,
                        "chunk_b64": "",
                    }
                return chain_hive_sandbox.SandboxExecOutcome(
                    exit_code=0,
                    stdout=f"__CHAIN_DETACHED_STATE__{json.dumps(state)}\n",
                )
            if len(command) >= 3 and "__CHAIN_STAGE_FILES__" in str(command[-1]):
                return chain_hive_sandbox.SandboxExecOutcome(
                    exit_code=0,
                    stdout='__CHAIN_STAGE_FILES__["result.json","stage.log"]\n',
                )
            return chain_hive_sandbox.SandboxExecOutcome(exit_code=0, stdout="ok\n")

        async def download_file(self, remote_path: str, local_path: str | Path) -> bool:
            lp = Path(local_path)
            lp.parent.mkdir(parents=True, exist_ok=True)
            if remote_path.endswith("/result.json"):
                receipt = {
                    "format": "pipeline-node-result/v2",
                    "run_id": self._spec_payload.get("batch_id", ""),
                    "case_id": self._spec_payload.get("case_id", ""),
                    "decision": "pass",
                    "status": "completed",
                    "outputs": {},
                }
                lp.write_text(json.dumps(receipt), encoding="utf-8")
                return True
            if remote_path.endswith("/stage.log"):
                lp.write_text("ok\n", encoding="utf-8")
                return True
            return False

        async def close(self) -> None:
            if self.sandbox_id:
                metrics["closed_ids"].append(self.sandbox_id)

    batch_id = "Chain-Stress128-001"
    mirror_root = tmp_path / "mirror"
    mirror_root.mkdir()

    chain_hive_sandbox.set_hive_sandbox_client_factory(lambda b: _StressSandboxClient(b))
    try:
        async def _run_all():
            tasks = []
            for idx in range(128):
                ctx = chain_executor.StageExecutionContext(
                    batch_id=batch_id,
                    case_id=f"case_{idx:04d}",
                    stage_index=0,
                    node_id="stage-1",
                    attempt=1,
                    execution_mode="produce_and_verify",
                    harness_type="dsh",
                    specialty="search",
                    obs_root="obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/stress128",
                    stage_obs_uri=f"obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/stress128/tasks/case_{idx:04d}/stage-1/attempt-001",
                    traj_uuid=f"uuid-{idx:04d}",
                    image_name="swr.cn-east-4.myhuaweicloud.com/rl_team/multiharness:26.11.4",
                    sandbox_type="linux",
                    sandbox_config_id=None,
                    code_repo_id=None,
                    batch_code_source={},
                    verifier_code_source={
                        "source_type": "git",
                        "repo_url": "https://git.example.com/team/general-agent.git",
                        "release_tag": "release-20261217",
                        "subdir": "modules/03-trajectory-qa/qc_scripts",
                    },
                    model_slots={},
                    queue_id="hive1219-isolated-queue",
                    verifier_config={"enabled": True},
                    stage_params={
                        "poll_interval_seconds": 0.05,
                        "use_db_default_harness": False,
                        "obs_upload_mode": "disabled",
                    },
                    input_spec={},
                    upstream_context={},
                    runner_mode="hive_sandbox",
                )
                tasks.append(
                    chain_hive_sandbox.run_stage_in_hive_sandbox(
                        ctx,
                        mirror_root=mirror_root,
                        prepare_dual_code_sources_fn=_fake_prepare_dual,
                        openclaw_task_dir=fake_batch_dir,
                    )
                )
            return await asyncio.gather(*tasks)

        results = asyncio.run(_run_all())
        assert len(results) == 128
        assert all(r["verdict"] == "pass" and r["sandbox_released"] for r in results)

        # Single-flight code sync + tarball build: 1 sync call, 2 tar packs (batch + verifier), NOT 128x!
        assert metrics["code_prep_calls"] == 1
        assert metrics["tar_pack_calls"] == 2

        # Burst semaphores bounded create (<=8) and upload (<=4) while allowing high parallel running (>8)
        assert metrics["peak_creates"] <= 8
        assert metrics["peak_uploads"] <= 4
        assert metrics["peak_running"] >= 24

        # Zero orphan sandboxes
        assert len(metrics["created_ids"]) == 128
        assert set(metrics["closed_ids"]) == set(metrics["created_ids"])

        # Cache cleanup removes cached temp directory on batch completion
        assert chain_hive_sandbox._STAGE_CODE_BUNDLE_CACHE.size() == 1
        cached_dirs = [
            Path(v["cache_dir"]) for v in chain_hive_sandbox._STAGE_CODE_BUNDLE_CACHE._entries.values()
        ]
        assert all(d.is_dir() for d in cached_dirs)
        chain_hive_sandbox.clear_batch_model_key_cache(batch_id)
        assert chain_hive_sandbox._STAGE_CODE_BUNDLE_CACHE.size() == 0
        assert all(not d.exists() for d in cached_dirs)
    finally:
        chain_hive_sandbox.set_hive_sandbox_client_factory(None)
        chain_hive_sandbox.clear_batch_model_key_cache(batch_id)


def test_create_sandbox_retries_transient_503_before_succeeding(monkeypatch):
    """Idempotent POST /api/v1/sandboxes retries transient 503 under burst load."""
    calls = {"create": 0, "wait": 0, "healthz": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/sandboxes":
            calls["create"] += 1
            if calls["create"] <= 2:
                return httpx.Response(503, text="controlplane busy")
            return httpx.Response(
                200,
                json={"sandbox": {"sandbox_id": "sbx-retry-1", "status": "pending"}},
            )
        if request.method == "GET" and request.url.path == "/api/v1/sandboxes/sbx-retry-1/wait-ready":
            calls["wait"] += 1
            return httpx.Response(
                200,
                json={
                    "sandbox": {"sandbox_id": "sbx-retry-1", "status": "running"},
                    "route": {"cluster_ingress_addr": "http://198.51.100.2:30082", "signed_route_payload": "sig"},
                },
            )
        if request.method == "GET" and request.url.path == "/healthz":
            calls["healthz"] += 1
            return httpx.Response(200, json={"status": "ok"})
        if request.method == "POST" and request.url.path.endswith("/close"):
            return httpx.Response(200, json={"status": "closed"})
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(_handler)
    bundle = _make_bundle(proxy_url="")
    cli = chain_hive_sandbox.HttpOmniEnvClient(bundle)
    cli._cp_client = httpx.AsyncClient(base_url=bundle.controlplane_base_url, transport=transport)
    cli._dp_client = httpx.AsyncClient(transport=transport)

    async def _run():
        try:
            sid = await cli.create_and_wait_ready(bundle, sandbox_id="sbx-retry-1")
            assert sid == "sbx-retry-1"
            assert calls["create"] == 3
            assert calls["wait"] == 1
            assert calls["healthz"] == 1
        finally:
            await cli.close()

    asyncio.run(_run())


def test_obs_uploader_concurrency_semaphore_bounds_parallel_obsutil(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CHAIN_OBS_UPLOAD_CONCURRENCY", "4")
    active = {"n": 0, "peak": 0}

    async def _fake_runner(args, timeout):
        active["n"] += 1
        active["peak"] = max(active["peak"], active["n"])
        try:
            await asyncio.sleep(0.02)
            if args[0] == "ls":
                prefix = args[1]
                return (0, f"{prefix}result.json  120B\n", "")
            return (0, "ok\n", "")
        finally:
            active["n"] -= 1

    async def _run():
        jobs = []
        for idx in range(12):
            d = tmp_path / f"case_{idx}" / "attempt-001"
            d.mkdir(parents=True)
            (d / "result.json").write_text('{"ok": true}\n', encoding="utf-8")
            jobs.append(
                chain_obs_uploader.upload_stage_artifacts_to_obs(
                    stage_artifact_dir=d,
                    stage_obs_uri=f"obs://s3-asset-b-hd-cce-aifm-nlp-exp/smoke_test/obs_sem/case_{idx}/attempt-001",
                    upload_mode="required",
                    runner=_fake_runner,
                )
            )
        return await asyncio.gather(*jobs)

    reports = asyncio.run(_run())
    assert len(reports) == 12
    assert all(r.status == "succeeded" for r in reports)
    assert active["peak"] <= 4
