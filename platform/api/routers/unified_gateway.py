"""HIVE 统一入口网关路由（方案 A：统一入口 + HIVE 账号核心 V1）。

将分散的批跑子服务收敛到单一 HIVE 入口下，消除路径碰撞并透传统一 HIVE 登录态：
- 规范命名空间（零碰撞，供浏览器 UI 与子页面静态资源/API 使用）：
  - ``/qc-app/*``       → QC Orchestrator（录入/门禁/审批/传统后质检/成果视图）
  - ``/pipeline-app/*`` → PipelineSandbox（DAG 编排/组件中心/逐题监控）
  - ``/qc-preview/*``   → QC Workspace 静态产物预览服务
- 兼容直达入口（零与 HIVE 路由冲突）：
  - ``/qc``、``/console``、``/pipeline-runs``、``/pipeline-runs/{run_id}``
  - ``/api/qc``、``/api/records/*``、``/api/tasks/*``、``/api/workspace/*`` 等 QC 非冲突业务接口
  - ``/api/pipeline/*`` → PipelineSandbox 全部编排与组件门禁接口
- 冲突路由明确隔离：
  - ``/api/auth/*``、``/api/health``、``/api/harness-configs`` 归 HIVE 原生路由
  - QC 的 ``/api/harness-configs`` 与 ``/api/pipeline/templates`` 走 ``/qc-app/api/*``
  - 静态资源分别走 ``/assets/*``（HIVE）、``/qc-app/static/*``（QC）、``/pipeline-app/static/*``（PipelineSandbox）
"""
from __future__ import annotations

import os
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from ..core.config import settings
from ..core.security import get_current_user, resolve_token_from_request

router = APIRouter(tags=["unified-gateway"])

_HTTP_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "accept-encoding",
})
_RESPONSE_SKIP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "content-encoding",
})

_CLIENT: Optional[httpx.AsyncClient] = None


def _get_client() -> httpx.AsyncClient:
    global _CLIENT
    if _CLIENT is None or _CLIENT.is_closed:
        _CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=600.0, write=120.0, pool=10.0),
            follow_redirects=False,
            trust_env=False,
        )
    return _CLIENT


async def close_gateway_client() -> None:
    global _CLIENT
    if _CLIENT is not None and not _CLIENT.is_closed:
        await _CLIENT.aclose()
    _CLIENT = None


def _env_or_setting(key: str) -> str:
    env_val = os.environ.get(key)
    if env_val is not None:
        return env_val.strip().rstrip("/")
    return str(getattr(settings, key, "") or "").strip().rstrip("/")


def _qc_upstream() -> str:
    return _env_or_setting("UNIFIED_QC_URL")


def _pipeline_upstream() -> str:
    return _env_or_setting("UNIFIED_PIPELINE_URL")


def _preview_upstream() -> str:
    return _env_or_setting("UNIFIED_QC_PREVIEW_URL")


def _external_tools() -> list[dict]:
    specs = (
        ("obs", "OBS 浏览器", "EXTERNAL_OBS_URL", "只读浏览 OBS 轨迹与产物目录"),
        ("config", "任务配置查看", "EXTERNAL_CONFIG_URL", "只读查看任务配置 JSON"),
        ("traj", "轨迹回放", "EXTERNAL_TRAJ_URL", "只读回放 PGML 对话轨迹"),
    )
    items = []
    for key, label, env_key, desc in specs:
        url = _env_or_setting(env_key)
        items.append({
            "key": key,
            "label": label,
            "url": url,
            "enabled": bool(url),
            "readonly": True,
            "description": desc,
        })
    return items


@router.get("/api/unified/config")
def unified_config(user: dict = Depends(get_current_user)):
    """返回统一入口启用的子模块与外围只读工具外链（需已登录 HIVE）。"""
    qc_enabled = bool(_qc_upstream())
    pipeline_enabled = bool(_pipeline_upstream())
    preview_enabled = bool(_preview_upstream())
    return {
        "auth_mode": "hive",
        "user": {
            "id": user.get("id"),
            "username": user.get("username"),
            "role": user.get("role"),
        },
        "modules": {
            "qc": {
                "enabled": qc_enabled,
                "base_path": "/qc-app",
                "submit_path": "/qc-app/qc",
                "console_path": "/qc-app/console",
            },
            "pipeline": {
                "enabled": pipeline_enabled,
                "base_path": "/pipeline-app",
            },
            "qc_preview": {
                "enabled": preview_enabled,
                "base_path": "/qc-preview",
            },
        },
        "external_tools": _external_tools(),
    }


def _build_upstream_headers(request: Request, forwarded_prefix: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in _HOP_BY_HOP_HEADERS:
            continue
        headers[k] = v
    # 强制回环上游返回未压缩内容，由 HIVE 网关统一 GZip，避免双重/错配编码
    headers["Accept-Encoding"] = "identity"
    if forwarded_prefix:
        headers["X-Forwarded-Prefix"] = forwarded_prefix
    if request.headers.get("host"):
        headers["X-Forwarded-Host"] = request.headers["host"]
    headers["X-Forwarded-Proto"] = request.url.scheme or "http"
    # 若客户端仅携带同源 HIVE Cookie，自动补齐 Bearer 头以便下游路由统一鉴权
    if "authorization" not in {k.lower() for k in headers}:
        cookie_token = resolve_token_from_request(request)
        if cookie_token:
            headers["Authorization"] = f"Bearer {cookie_token}"
    return headers


def _filter_response_headers(upstream_headers: httpx.Headers, forwarded_prefix: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in upstream_headers.items():
        lk = k.lower()
        if lk in _RESPONSE_SKIP_HEADERS:
            continue
        if lk == "location" and forwarded_prefix and v.startswith("/") and not v.startswith(forwarded_prefix + "/"):
            v = forwarded_prefix + v
        out[k] = v
    return out


async def _proxy_request(
    request: Request,
    upstream_base: str,
    upstream_path: str,
    *,
    service_label: str,
    forwarded_prefix: str = "",
) -> Response:
    if not upstream_base:
        return JSONResponse(
            status_code=503,
            content={"detail": f"统一入口未配置下游服务 {service_label}"},
        )
    target_path = "/" + upstream_path.lstrip("/") if upstream_path else "/"
    target_url = f"{upstream_base}{target_path}"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    headers = _build_upstream_headers(request, forwarded_prefix)
    body = await request.body()
    client = _get_client()

    is_sse = (
        "text/event-stream" in (request.headers.get("accept") or "").lower()
        or target_path.startswith("/api/stream/")
    )
    try:
        if is_sse:
            req = client.build_request(
                method=request.method,
                url=target_url,
                headers=headers,
                content=body if body else None,
            )
            upstream_resp = await client.send(req, stream=True)
            resp_headers = _filter_response_headers(upstream_resp.headers, forwarded_prefix)

            async def _stream_body():
                try:
                    async for chunk in upstream_resp.aiter_bytes():
                        yield chunk
                finally:
                    await upstream_resp.aclose()

            return StreamingResponse(
                _stream_body(),
                status_code=upstream_resp.status_code,
                headers=resp_headers,
                media_type=upstream_resp.headers.get("content-type"),
            )

        upstream_resp = await client.request(
            method=request.method,
            url=target_url,
            headers=headers,
            content=body if body else None,
        )
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail=f"下游服务 {service_label} 响应超时") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"下游服务 {service_label} 不可达: {type(exc).__name__}") from exc

    resp_headers = _filter_response_headers(upstream_resp.headers, forwarded_prefix)
    return Response(
        content=upstream_resp.content,
        status_code=upstream_resp.status_code,
        headers=resp_headers,
    )


# ---------------------------------------------------------------------------
# 1. 规范命名空间路由（零冲突）
# ---------------------------------------------------------------------------
@router.api_route("/qc-app", methods=_HTTP_METHODS, include_in_schema=False)
@router.api_route("/qc-app/{path:path}", methods=_HTTP_METHODS, include_in_schema=False)
async def proxy_qc_app(request: Request, path: str = ""):
    return await _proxy_request(
        request, _qc_upstream(), path, service_label="qc-orchestrator", forwarded_prefix="/qc-app"
    )


@router.api_route("/pipeline-app", methods=_HTTP_METHODS, include_in_schema=False)
@router.api_route("/pipeline-app/{path:path}", methods=_HTTP_METHODS, include_in_schema=False)
async def proxy_pipeline_app(request: Request, path: str = ""):
    return await _proxy_request(
        request, _pipeline_upstream(), path, service_label="pipeline-sandbox", forwarded_prefix="/pipeline-app"
    )


@router.api_route("/qc-preview/{path:path}", methods=["GET", "HEAD", "OPTIONS"], include_in_schema=False)
async def proxy_qc_preview(request: Request, path: str = ""):
    # 若未单独配置 UNIFIED_QC_PREVIEW_URL，回落到 UNIFIED_QC_URL（主站同样挂有 /ws/{token}/{path}）
    upstream = _preview_upstream() or _qc_upstream()
    return await _proxy_request(
        request, upstream, path, service_label="qc-preview", forwarded_prefix="/qc-preview"
    )


# ---------------------------------------------------------------------------
# 2. 便捷页面直达入口（单端口无缝打开原 /qc、/console、/pipeline-runs）
# ---------------------------------------------------------------------------
@router.get("/qc", include_in_schema=False)
async def direct_qc_page(request: Request):
    return await _proxy_request(
        request, _qc_upstream(), "qc", service_label="qc-orchestrator", forwarded_prefix="/qc-app"
    )


@router.get("/console", include_in_schema=False)
async def direct_console_page(request: Request):
    return await _proxy_request(
        request, _qc_upstream(), "console", service_label="qc-orchestrator", forwarded_prefix="/qc-app"
    )


@router.get("/pipeline-runs", include_in_schema=False)
@router.get("/pipeline-runs/{run_id}", include_in_schema=False)
async def direct_pipeline_runs_page(request: Request, run_id: str = ""):
    sub = f"pipeline-runs/{run_id}" if run_id else "pipeline-runs"
    return await _proxy_request(
        request, _pipeline_upstream(), sub, service_label="pipeline-sandbox", forwarded_prefix="/pipeline-app"
    )


# ---------------------------------------------------------------------------
# 3. 非冲突 API 透传入口（支持统一端口直调 QC 与 PipelineSandbox 业务接口）
# ---------------------------------------------------------------------------
@router.api_route("/api/pipeline/{path:path}", methods=_HTTP_METHODS, include_in_schema=False)
async def proxy_pipeline_api(request: Request, path: str):
    return await _proxy_request(
        request, _pipeline_upstream(), f"api/pipeline/{path}", service_label="pipeline-sandbox"
    )


_QC_API_ROUTES = (
    "/api/qc",
    "/api/qc/count-tasks",
    "/api/hive-config-templates",
    "/api/hive-config-templates/{path:path}",
    "/api/version",
    "/api/records",
    "/api/records/{path:path}",
    "/api/submissions",
    "/api/task-queues",
    "/api/loopback/summary",
    "/api/progress-snapshots",
    "/api/filter-views",
    "/api/filter-views/{path:path}",
    "/api/decomposer/{path:path}",
    "/api/instance-options",
    "/api/sync",
    "/api/submit-all",
    "/api/lego/{path:path}",
    "/api/default-template",
    "/api/submit-profiles",
    "/api/submit-profiles/{path:path}",
    "/api/qc-profiles",
    "/api/qc-profiles/{path:path}",
    "/api/submit-settings",
    "/api/qc-pipelines",
    "/api/submit-gate/{path:path}",
    "/api/auto-submit-toggle",
    "/api/pipeline-jobs/{path:path}",
    "/api/pipeline-gate/{path:path}",
    "/api/pipelines",
    "/api/pipelines/{path:path}",
    "/api/scripts",
    "/api/tasks",
    "/api/tasks/{path:path}",
    "/api/stream/tasks",
    "/api/check-path",
    "/api/merge/{path:path}",
    "/api/archive",
    "/api/archive/{path:path}",
    "/api/workspace/{path:path}",
    "/api/v2/comments",
    "/api/v2/comments/{path:path}",
)


def _register_qc_api_passthrough() -> None:
    for route_pattern in _QC_API_ROUTES:
        async def _handler(request: Request, path: str = "", _pat: str = route_pattern):
            return await _proxy_request(
                request,
                _qc_upstream(),
                request.url.path.lstrip("/"),
                service_label="qc-orchestrator",
            )

        router.add_api_route(
            route_pattern,
            _handler,
            methods=_HTTP_METHODS,
            include_in_schema=False,
        )


_register_qc_api_passthrough()
