"""Platform 平台支撑：ACL 单一强制点、审计、进程内缓存。"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.domain.interfaces import AccessMode, PlatformService, UserIdentity
from app.errors import AccessDeniedError
from app.models.entities import AuditLog


class PlatformServiceImpl(PlatformService):
    """``check_access`` 是全系统文件级授权的唯一强制点。

    MVP 规则：数据集默认仅 owner 可见；P2 的只读分享（share token）在同一
    函数内扩展，不允许其他路径绕过。
    """

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self.session_factory = session_factory
        self._cache: dict[str, tuple[float | None, Any]] = {}
        self._cache_lock = threading.Lock()

    # -- 授权 -----------------------------------------------------------
    def check_access(
        self,
        user: UserIdentity,
        *,
        owner_id: str,
        dataset_id: str,
        mode: AccessMode = "read",
    ) -> None:
        if not user or not user.id:
            raise AccessDeniedError()
        if user.id == owner_id:
            return
        # P0：非 owner 一律拒绝；P2 将在此接入只读分享 token（同一强制点）。
        raise AccessDeniedError()

    # -- 审计 -----------------------------------------------------------
    def audit(
        self,
        *,
        user_id: str | None,
        action: str,
        resource_type: str | None = None,
        resource_id: str | None = None,
        summary: Mapping[str, Any] | None = None,
    ) -> None:
        """写入 append-only 审计。审计摘要不落数据原文。"""
        with self.session_factory() as session:  # type: Session
            session.add(
                AuditLog(
                    user_id=user_id,
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    summary=dict(summary or {}),
                )
            )
            session.commit()

    # -- 缓存（P1 结果缓存的基础设施；P0 用进程内实现） -------------------
    def cache_get(self, key: str) -> Any | None:
        with self._cache_lock:
            item = self._cache.get(key)
            if item is None:
                return None
            expires_at, value = item
            if expires_at is not None and expires_at <= time.monotonic():
                self._cache.pop(key, None)
                return None
            return value

    def cache_set(self, key: str, value: Any, *, ttl_seconds: int | None = None) -> None:
        expires_at = time.monotonic() + ttl_seconds if ttl_seconds is not None else None
        with self._cache_lock:
            self._cache[key] = (expires_at, value)

    def cache_delete(self, key: str) -> None:
        with self._cache_lock:
            self._cache.pop(key, None)
