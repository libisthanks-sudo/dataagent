"""Platform 模块测试：认证、ACL、审计、缓存、存储安全。"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.domain.interfaces import UserIdentity
from app.errors import AccessDeniedError, ConflictError, PayloadTooLargeError
from app.models.entities import AuditLog, AuthSession
from app.storage.local import LocalStorage


def test_password_hash_roundtrip(app) -> None:
    auth = app.state.auth
    hashed = auth.hash_password("correct horse battery")
    assert hashed != "correct horse battery"
    assert auth.verify_password("correct horse battery", hashed)
    assert not auth.verify_password("wrong", hashed)


def test_create_user_and_duplicate(app) -> None:
    auth = app.state.auth
    user = auth.create_user("A@Example.com", "A", "password123")
    assert user.email == "a@example.com"
    with pytest.raises(ConflictError):
        auth.create_user("a@example.com", "A2", "password123")


def test_session_lifecycle(app) -> None:
    auth = app.state.auth
    user = auth.create_user("session@example.com", "S", "password123")
    token, ttl = auth.start_session(user.id)
    assert ttl > 0
    resolved = auth.resolve_session(token)
    assert resolved is not None and resolved.id == user.id
    auth.revoke_session(token)
    assert auth.resolve_session(token) is None


def test_expired_session_rejected(app) -> None:
    auth = app.state.auth
    user = auth.create_user("expired@example.com", "E", "password123")
    token = "expired-token-value"
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with app.state.session_factory() as session:
        session.add(
            AuthSession(
                user_id=user.id,
                token_hash=token_hash,
                expires_at=datetime.now(UTC) - timedelta(hours=1),
            )
        )
        session.commit()
    assert auth.resolve_session(token) is None


def test_check_access_owner_and_denied(app) -> None:
    platform = app.state.platform
    owner = UserIdentity(id="u1", email="u1@example.com", display_name="U1")
    platform.check_access(owner, owner_id="u1", dataset_id="d1", mode="read")
    with pytest.raises(AccessDeniedError):
        platform.check_access(owner, owner_id="u2", dataset_id="d2", mode="read")


def test_audit_persists_entry(app) -> None:
    platform = app.state.platform
    platform.audit(
        user_id="u1",
        action="dataset.upload",
        resource_type="dataset",
        resource_id="d1",
        summary={"filename": "a.xlsx"},
    )
    with app.state.session_factory() as session:
        entry = session.scalar(select(AuditLog).where(AuditLog.action == "dataset.upload"))
        assert entry is not None
        assert entry.summary == {"filename": "a.xlsx"}


def test_cache_ttl() -> None:
    from app.domain.platform.service import PlatformServiceImpl

    cache = PlatformServiceImpl(session_factory=None)  # type: ignore[arg-type]
    cache.cache_set("k", {"v": 1}, ttl_seconds=60)
    assert cache.cache_get("k") == {"v": 1}
    cache.cache_set("expired", "x", ttl_seconds=-1)
    assert cache.cache_get("expired") is None
    cache.cache_delete("k")
    assert cache.cache_get("k") is None


def test_storage_rejects_path_traversal(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path / "storage")
    with pytest.raises(ValueError):
        storage.parquet_path("dataset", "../../etc/passwd")
    with pytest.raises(ValueError):
        storage.resolve("../outside")


def test_storage_size_limit_cleans_partial_file(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path / "storage")
    with pytest.raises(PayloadTooLargeError):
        storage.save_upload(_bytes_io(b"x" * 200), suffix=".csv", max_bytes=100)
    assert list((tmp_path / "storage" / "uploads").iterdir()) == []


def test_storage_empty_upload_rejected(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path / "storage")
    with pytest.raises(ValueError, match="为空"):
        storage.save_upload(_bytes_io(b""), suffix=".csv", max_bytes=100)


def _bytes_io(data: bytes):
    import io

    return io.BytesIO(data)
