"""本地账号认证（bcrypt + 会话 Cookie）。

``AuthProvider`` 接口为组织 SSO / OIDC 预留：只要实现同一协议，
API 层与领域层无需改动。
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

import bcrypt
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.domain.interfaces import AuthProvider, UserIdentity
from app.errors import ConflictError
from app.models.entities import AuthSession, User

_BCRYPT_MAX_BYTES = 72


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _ensure_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class LocalAuthProvider(AuthProvider):
    """bcrypt 密码 + 服务端会话表的认证实现。"""

    def __init__(self, session_factory: sessionmaker[Session], settings: Settings) -> None:
        self.session_factory = session_factory
        self.settings = settings
        # 邮箱不存在时也执行一次 bcrypt 校验，降低时序侧信道
        self._dummy_hash = bcrypt.hashpw(
            b"dataagent-dummy-password", bcrypt.gensalt(rounds=settings.bcrypt_rounds)
        ).decode("utf-8")

    # -- 密码 -----------------------------------------------------------
    def hash_password(self, password: str) -> str:
        encoded = password.encode("utf-8")
        if len(encoded) > _BCRYPT_MAX_BYTES:
            raise ValueError("密码过长（bcrypt 最多支持 72 字节）")
        return bcrypt.hashpw(encoded, bcrypt.gensalt(rounds=self.settings.bcrypt_rounds)).decode(
            "utf-8"
        )

    def verify_password(self, password: str, password_hash: str) -> bool:
        encoded = password.encode("utf-8")
        if len(encoded) > _BCRYPT_MAX_BYTES:
            encoded = encoded[:_BCRYPT_MAX_BYTES]
        try:
            return bcrypt.checkpw(encoded, password_hash.encode("utf-8"))
        except ValueError:
            return False

    # -- 用户 -----------------------------------------------------------
    def create_user(self, email: str, display_name: str, password: str) -> UserIdentity:
        normalized_email = email.strip().lower()
        with self.session_factory() as session:  # type: Session
            existing = session.scalar(select(User).where(User.email == normalized_email))
            if existing is not None:
                raise ConflictError("该邮箱已注册", details={"email": normalized_email})
            user = User(
                email=normalized_email,
                display_name=display_name.strip() or normalized_email.split("@")[0],
                password_hash=self.hash_password(password),
            )
            session.add(user)
            session.commit()
            return UserIdentity(id=user.id, email=user.email, display_name=user.display_name)

    def authenticate(self, email: str, password: str) -> UserIdentity | None:
        normalized_email = email.strip().lower()
        with self.session_factory() as session:  # type: Session
            user = session.scalar(select(User).where(User.email == normalized_email))
            if user is None:
                self.verify_password(password, self._dummy_hash)
                return None
            if not self.verify_password(password, user.password_hash):
                return None
            return UserIdentity(id=user.id, email=user.email, display_name=user.display_name)

    def get_user(self, user_id: str) -> UserIdentity | None:
        with self.session_factory() as session:  # type: Session
            user = session.get(User, user_id)
            if user is None:
                return None
            return UserIdentity(id=user.id, email=user.email, display_name=user.display_name)

    # -- 会话 -----------------------------------------------------------
    def start_session(self, user_id: str) -> tuple[str, int]:
        token = secrets.token_urlsafe(32)
        ttl = self.settings.session_ttl_seconds
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl)
        with self.session_factory() as session:  # type: Session
            session.add(
                AuthSession(user_id=user_id, token_hash=_hash_token(token), expires_at=expires_at)
            )
            session.commit()
        return token, ttl

    def resolve_session(self, token: str) -> UserIdentity | None:
        if not token:
            return None
        with self.session_factory() as session:  # type: Session
            record = session.scalar(
                select(AuthSession).where(AuthSession.token_hash == _hash_token(token))
            )
            if record is None:
                return None
            if _ensure_utc(record.expires_at) <= datetime.now(UTC):
                session.delete(record)
                session.commit()
                return None
            user = session.get(User, record.user_id)
            if user is None:
                return None
            return UserIdentity(id=user.id, email=user.email, display_name=user.display_name)

    def revoke_session(self, token: str) -> None:
        if not token:
            return
        with self.session_factory() as session:  # type: Session
            record = session.scalar(
                select(AuthSession).where(AuthSession.token_hash == _hash_token(token))
            )
            if record is not None:
                session.delete(record)
                session.commit()

    def purge_expired_sessions(self) -> int:
        """清理过期会话（可由运维脚本/定时任务调用）。"""
        with self.session_factory() as session:  # type: Session
            expired = session.scalars(
                select(AuthSession).where(AuthSession.expires_at <= datetime.now(UTC))
            ).all()
            for record in expired:
                session.delete(record)
            session.commit()
            return len(expired)


__all__ = ["LocalAuthProvider"]
