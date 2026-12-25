"""HIVE 统一入口网关与单一身份源单测（TEAM-233）。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Header, Request
from fastapi.testclient import TestClient

PLATFORM_DIR = Path(__file__).resolve().parents[1]
if str(PLATFORM_DIR) not in sys.path:
    sys.path.insert(0, str(PLATFORM_DIR))


def _make_mock_qc_app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/health")
    def health():
        return {"ok": True, "service": "qc"}

    @app.get("/api/harness-configs")
    def qc_harness_configs(request: Request):
        return {
            "source": "qc",
            "prefix": request.headers.get("x-forwarded-prefix", ""),
            "auth": request.headers.get("authorization", ""),
        }

    @app.get("/api/pipeline/templates")
    def qc_pipeline_templates(request: Request):
        return {"source": "qc", "templates": ["qc-preset"]}

    @app.get("/api/records")
    def qc_records(request: Request):
        if not request.headers.get("authorization"):
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="unauth")
        return {"source": "qc", "records": [], "auth": request.headers.get("authorization")}

    @app.get("/static/auth.js")
    def qc_static_auth():
        return {"file": "qc-auth.js"}

    @app.get("/qc")
    def qc_page(request: Request):
        return {"page": "qc", "prefix": request.headers.get("x-forwarded-prefix", "")}

    @app.get("/api/v2/comments")
    def qc_v2_comments(request: Request, run_id: str = "", case_id: str = ""):
        if not request.headers.get("authorization"):
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="unauth")
        return {
            "source": "qc",
            "run_id": run_id,
            "case_id": case_id,
            "auth": request.headers.get("authorization"),
        }

    @app.get("/api/v2/comments/summary")
    def qc_v2_comments_summary(request: Request, run_id: str = ""):
        if not request.headers.get("authorization"):
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="unauth")
        return {"source": "qc", "run_id": run_id, "cases": {}}

    @app.get("/api/submit-settings")
    def qc_submit_settings(request: Request):
        return {"source": "qc", "require_approval": True, "auth": request.headers.get("authorization", "")}

    @app.get("/api/submit-profiles")
    def qc_submit_profiles(request: Request):
        return {"source": "qc", "items": [], "auth": request.headers.get("authorization", "")}

    @app.get("/api/qc-profiles")
    def qc_qc_profiles(request: Request):
        return {"source": "qc", "items": [], "auth": request.headers.get("authorization", "")}

    @app.get("/api/qc-pipelines")
    def qc_qc_pipelines():
        return {"source": "qc", "items": [{"id": "oc_qc_v1118"}]}

    return app


def _make_mock_pipeline_app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/health")
    def health():
        return {"status": "ok", "service": "pipeline", "hive_batch_enabled": True}

    @app.get("/api/pipeline/templates")
    def pipeline_templates(request: Request):
        return {"source": "pipeline", "templates": {"direct-distillation": "apiVersion: pipeline/v2"}}

    @app.get("/api/pipeline/runs")
    def pipeline_runs(request: Request):
        if not request.headers.get("authorization"):
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="unauth")
        return {"source": "pipeline", "runs": [], "auth": request.headers.get("authorization")}

    @app.get("/static/auth.js")
    def pipeline_static_auth():
        return {"file": "pipeline-auth.js"}

    return app


def _make_mock_preview_app() -> FastAPI:
    app = FastAPI()

    @app.get("/ws/{token}/{path:path}")
    def preview(token: str, path: str):
        return {"service": "preview", "token": token, "path": path}

    return app


@pytest.fixture()
def hive_client(tmp_path, monkeypatch):
    db_path = tmp_path / "platform.db"
    from api.core import config, database, security
    from api.routers import auth as auth_router
    from api.routers import unified_gateway

    monkeypatch.setattr(config.settings, "DB_PATH", str(db_path))
    monkeypatch.setattr(config.settings, "SECRET_KEY", "test-unified-secret-key-0123456789")
    monkeypatch.setattr(config.settings, "ADMIN_USERNAME", "admin")
    monkeypatch.setattr(config.settings, "ADMIN_PASSWORD", "admin-secret-1")
    security.invalidate_user_cache()
    database.init_db_unlocked()
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
            ("admin", security.get_password_hash("admin-secret-1"), "admin"),
        )
        conn.execute(
            "INSERT INTO users (username, hashed_password, role) VALUES (?, ?, ?)",
            ("alice", security.get_password_hash("alice-secret-1"), "viewer"),
        )

    app = FastAPI()
    app.include_router(auth_router.router)
    app.include_router(unified_gateway.router)

    @app.get("/api/harness-configs")
    def hive_harness_configs():
        return {"source": "hive"}

    # 用 ASGI Transport 挂载 3 个内存下游服务，零网络依赖、纯离线验证路由防碰撞
    qc_transport = httpx.ASGITransport(app=_make_mock_qc_app())
    pipeline_transport = httpx.ASGITransport(app=_make_mock_pipeline_app())
    preview_transport = httpx.ASGITransport(app=_make_mock_preview_app())

    class _DispatchTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            host = f"{request.url.scheme}://{request.url.host}:{request.url.port}"
            if host == "http://qc.local:28090":
                return await qc_transport.handle_async_request(request)
            if host == "http://pipeline.local:28101":
                return await pipeline_transport.handle_async_request(request)
            if host == "http://preview.local:28096":
                return await preview_transport.handle_async_request(request)
            raise httpx.ConnectError("unknown host")

    monkeypatch.setenv("UNIFIED_QC_URL", "http://qc.local:28090")
    monkeypatch.setenv("UNIFIED_PIPELINE_URL", "http://pipeline.local:28101")
    monkeypatch.setenv("UNIFIED_QC_PREVIEW_URL", "http://preview.local:28096")
    monkeypatch.setenv("EXTERNAL_OBS_URL", "https://obs.example.test")
    monkeypatch.setenv("EXTERNAL_CONFIG_URL", "https://config.example.test")
    monkeypatch.setenv("EXTERNAL_TRAJ_URL", "https://traj.example.test")

    client_obj = httpx.AsyncClient(transport=_DispatchTransport())
    monkeypatch.setattr(unified_gateway, "_get_client", lambda: client_obj)

    with TestClient(app) as client:
        yield client


def test_hive_auth_cookie_logout_and_user_summary(hive_client):
    assert hive_client.get("/api/auth/mode").json() == {"mode": "hive", "login_url": "/#/login"}
    assert hive_client.get("/api/auth/me").status_code == 401
    assert hive_client.get("/api/unified/config").status_code == 401

    login = hive_client.post("/api/auth/login", json={"username": "admin", "password": "admin-secret-1"})
    assert login.status_code == 200
    body = login.json()
    assert body["username"] == "admin" and body["role"] == "admin"
    assert "hive_access_token" in login.cookies

    # 凭同源 Cookie（不显式传 Authorization 头）也能访问 /api/auth/me 与 /api/unified/config
    me = hive_client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["username"] == "admin"

    cfg = hive_client.get("/api/unified/config")
    assert cfg.status_code == 200
    cfg_data = cfg.json()
    assert cfg_data["auth_mode"] == "hive"
    assert cfg_data["modules"]["qc"]["enabled"] is True
    assert cfg_data["modules"]["pipeline"]["enabled"] is True
    assert [t["key"] for t in cfg_data["external_tools"]] == ["obs", "config", "traj"]
    assert all(t["readonly"] and t["enabled"] for t in cfg_data["external_tools"])

    summary = hive_client.get(f"/api/auth/users/{me.json()['id']}/summary")
    assert summary.status_code == 200
    assert summary.json()["username"] == "admin"
    assert "hashed_password" not in summary.json()

    # 登出清除 Cookie，随后访问恢复 401
    out = hive_client.post("/api/auth/logout")
    assert out.status_code == 200
    assert hive_client.get("/api/auth/me").status_code == 401


def test_gateway_zero_route_collision_and_cookie_forwarding(hive_client):
    # 1. 未登录透传下游业务 API 返回 401
    assert hive_client.get("/api/records").status_code == 401
    assert hive_client.get("/qc-app/api/records").status_code == 401
    assert hive_client.get("/api/pipeline/runs").status_code == 401
    assert hive_client.get("/pipeline-app/api/pipeline/runs").status_code == 401

    # 2. 冲突路由精确隔离：/api/harness-configs、/api/pipeline/templates、/static/auth.js
    assert hive_client.get("/api/harness-configs").json()["source"] == "hive"
    assert hive_client.get("/qc-app/api/harness-configs").json()["source"] == "qc"
    assert hive_client.get("/qc-app/api/harness-configs").json()["prefix"] == "/qc-app"

    assert hive_client.get("/qc-app/api/pipeline/templates").json()["source"] == "qc"
    assert hive_client.get("/pipeline-app/api/pipeline/templates").json()["source"] == "pipeline"
    assert hive_client.get("/api/pipeline/templates").json()["source"] == "pipeline"

    assert hive_client.get("/qc-app/static/auth.js").json()["file"] == "qc-auth.js"
    assert hive_client.get("/pipeline-app/static/auth.js").json()["file"] == "pipeline-auth.js"

    # 3. 预览代理与便捷页面直达
    prev = hive_client.get("/qc-preview/ws/tok123/index.html")
    assert prev.status_code == 200 and prev.json() == {"service": "preview", "token": "tok123", "path": "index.html"}
    qc_page = hive_client.get("/qc")
    assert qc_page.status_code == 200 and qc_page.json() == {"page": "qc", "prefix": "/qc-app"}

    # 4. 登录 HIVE 一次后，同源 Cookie 自动转为 Bearer 透传至 QC 与 PipelineSandbox
    login = hive_client.post("/api/auth/login", json={"username": "alice", "password": "alice-secret-1"})
    assert login.status_code == 200
    token = login.json()["access_token"]

    rec_resp = hive_client.get("/qc-app/api/records")
    assert rec_resp.status_code == 200
    assert rec_resp.json()["auth"] == f"Bearer {token}"

    run_resp = hive_client.get("/api/pipeline/runs")
    assert run_resp.status_code == 200
    assert run_resp.json()["auth"] == f"Bearer {token}"

    # 5. V2 评论 API 经 HIVE 统一入口直达透传至 QC Orchestrator 并携带 HIVE JWT
    c_resp = hive_client.get("/api/v2/comments", params={"run_id": "run-1", "case_id": "case-1"})
    assert c_resp.status_code == 200
    assert c_resp.json()["source"] == "qc"
    assert c_resp.json()["run_id"] == "run-1"
    assert c_resp.json()["auth"] == f"Bearer {token}"

    s_resp = hive_client.get("/api/v2/comments/summary", params={"run_id": "run-1"})
    assert s_resp.status_code == 200
    assert s_resp.json()["run_id"] == "run-1"

    # 6. TEAM-238 / TEAM-252 提交设置与模板库路由直达透传 + 系统设置总览入口
    st_resp = hive_client.get("/api/submit-settings")
    assert st_resp.status_code == 200
    assert st_resp.json()["source"] == "qc"
    assert st_resp.json()["auth"] == f"Bearer {token}"

    rp_resp = hive_client.get("/api/submit-profiles")
    assert rp_resp.status_code == 200 and rp_resp.json()["source"] == "qc"

    qp_resp = hive_client.get("/api/qc-profiles")
    assert qp_resp.status_code == 200 and qp_resp.json()["source"] == "qc"

    pl_resp = hive_client.get("/api/qc-pipelines")
    assert pl_resp.status_code == 200 and pl_resp.json()["source"] == "qc"


def test_settings_overview_includes_submit_and_funnel_links(hive_client, monkeypatch):
    import types
    fake_rp = types.ModuleType("api.routers.resource_pools")
    fake_rp.load_pools = lambda: {}
    monkeypatch.setitem(sys.modules, "api.routers.resource_pools", fake_rp)
    from api.routers import settings_overview
    ov_data = settings_overview.settings_overview({"username": "alice", "role": "operator"})
    ov_keys = {item["key"] for item in ov_data["items"]}
    assert {"submit_settings", "pipeline_funnel"} <= ov_keys


def test_unconfigured_upstream_returns_503(hive_client, monkeypatch):
    monkeypatch.setenv("UNIFIED_QC_URL", "")
    monkeypatch.setenv("UNIFIED_PIPELINE_URL", "")
    assert hive_client.get("/qc-app/api/health").status_code == 503
    assert hive_client.get("/pipeline-app/api/health").status_code == 503
