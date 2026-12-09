"""只读分享 / 回放视图路由（docs/api.md 4.8 / 4.9）。

- ``POST /api/sessions/{id}/share`` 在 sessions 路由中创建 token；
- ``GET /api/share/{token}`` 返回分享数据面（轨迹 + 已存结果 + 确定性回放）；
- ``GET /share/{token}`` 是分享链接本身：有前端构建产物时返回 SPA（前端渲染
  只读视图），否则直接返回 JSON 数据面。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse

api_router = APIRouter(prefix="/share", tags=["share"])
public_router = APIRouter(tags=["share"])


@api_router.get("/{token}", summary="只读分享数据（轨迹 + 回放结果）")
def get_share_data(token: str, request: Request) -> dict[str, Any]:
    return request.app.state.orchestrator.share_payload(token)


@public_router.get("/share/{token}", include_in_schema=False)
def get_share_view(token: str, request: Request) -> Any:
    """分享链接：优先返回 SPA 入口，由前端渲染只读回放视图。"""
    settings = request.app.state.settings
    dist = Path(settings.frontend_dist) if settings.frontend_dist is not None else None
    if dist is not None and (dist / "index.html").is_file():
        return FileResponse(dist / "index.html")
    return request.app.state.orchestrator.share_payload(token)


__all__ = ["api_router", "public_router"]
