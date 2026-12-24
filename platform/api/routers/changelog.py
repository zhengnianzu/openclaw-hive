# -*- coding: utf-8 -*-
"""HIVE 版本号与版本更新日志（Changelog）只读端点。

- ``GET /api/changelog`` —— 当前版本号 + 发布日期 + 倒序历史版本变更清单
- ``GET /api/changelog/version`` —— 仅当前版本号与发布日期（顶栏徽标 / 探活脚本用）

数据单一事实源在 ``api/services/changelog.py``，本模块只做鉴权与序列化，
不落库、不缓存、无写操作。需要登录态（与 settings_overview 等 HIVE 业务接口一致）。

注意：不占用 ``/api/version`` —— 它在统一入口网关里已作为 QC Orchestrator 的透传路由
（见 ``unified_gateway.py`` 的 ``_QC_API_ROUTES``），因此 HIVE 自身版本端点挂在
``/api/changelog`` 下，不会改变既有 `/qc-app/api/version` 的生产版本指纹语义。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from ..core.security import get_current_user
from ..services import changelog as changelog_service

router = APIRouter(prefix="/api/changelog", tags=["changelog"])


@router.get("")
def get_changelog(user: dict = Depends(get_current_user)):
    """返回 `{version, version_tag, released_at, categories, releases}`。"""
    return changelog_service.get_version_info()


@router.get("/version")
def get_changelog_version(user: dict = Depends(get_current_user)):
    """返回 `{version, version_tag, released_at}`。"""
    return changelog_service.get_current_version()
