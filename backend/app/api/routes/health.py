"""健康检查。"""

from __future__ import annotations

from fastapi import APIRouter

from app import __version__

router = APIRouter(tags=["health"])


@router.get("/healthz", summary="健康检查")
def healthz() -> dict[str, str]:
    return {"status": "ok", "version": __version__}
