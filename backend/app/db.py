"""数据库引擎与会话工厂（SQLite WAL 起步，可切换 Postgres）。"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


class Base(DeclarativeBase):
    """SQLAlchemy 2.x 声明式基类。"""


def _sqlite_path(database_url: str) -> Path | None:
    """从 sqlite URL 提取文件路径（内存库返回 None）。"""
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        return None
    raw = database_url[len(prefix) :]
    if raw in ("", ":memory:") or raw.startswith("file::memory:"):
        return None
    return Path(raw)


def build_engine(database_url: str) -> Engine:
    """创建引擎；SQLite 打开 WAL 与外键约束。"""
    kwargs: dict[str, object] = {"pool_pre_ping": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}

    engine = create_engine(database_url, **kwargs)

    if database_url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            if _sqlite_path(database_url) is not None:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def prepare_database_dir(database_url: str) -> None:
    """确保 SQLite 文件所在目录存在。"""
    path = _sqlite_path(database_url)
    if path is not None and path.parent:
        path.parent.mkdir(parents=True, exist_ok=True)


def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """供脚本使用的事务上下文。"""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
