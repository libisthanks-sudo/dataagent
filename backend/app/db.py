"""数据库引擎与会话工厂（SQLite WAL 起步，可切换 Postgres）。"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

# SQLite 单写者：同一进程序列化写事务，避免 20 并发下「先读后写」升级锁
# 触发 database is locked（busy_timeout 对同进程锁升级不生效）。
_WRITE_LOCK = threading.RLock()


@event.listens_for(Session, "before_flush")
def _acquire_sqlite_write_lock(
    session: Session, _flush_context: object, _instances: object
) -> None:
    if session.info.get("write_lock_held"):
        return
    if session.get_bind().dialect.name != "sqlite":
        return
    _WRITE_LOCK.acquire()
    session.info["write_lock_held"] = True


@event.listens_for(Session, "after_transaction_end")
def _release_sqlite_write_lock(session: Session, _transaction: object) -> None:
    # flush 的内部子事务结束时不释放（此时外层事务仍持有写锁）；
    # 仅在整个事务真正结束（commit / rollback / close）后释放。
    if session.in_transaction():
        return
    if session.info.pop("write_lock_held", False):
        _WRITE_LOCK.release()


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
        # 单请求可能同时持有 2 个会话（编排层 + 审计/预览），20 并发需要
        # 足够的连接槽位；SQLite 连接开销极低，放宽池上限避免排队自锁。
        if _sqlite_path(database_url) is not None:
            kwargs["pool_size"] = 20
            kwargs["max_overflow"] = 40

    engine = create_engine(database_url, **kwargs)

    if database_url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection, _connection_record) -> None:  # type: ignore[no-untyped-def]
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=15000")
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


def install_audit_guards(engine: Engine) -> None:
    """在 SQLite 上安装 append-only 触发器（架构文档 3 安全：审计表只增不改）。

    与 Alembic 迁移 0004 等价；``CREATE TRIGGER IF NOT EXISTS`` 保证重复执行安全。
    非 SQLite 数据库由迁移层按方言扩展（MVP 只支持 SQLite）。
    """
    if engine.dialect.name != "sqlite":
        return
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER IF NOT EXISTS audit_logs_no_update BEFORE UPDATE ON audit_logs "
            "BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only'); END"
        )
        connection.exec_driver_sql(
            "CREATE TRIGGER IF NOT EXISTS audit_logs_no_delete BEFORE DELETE ON audit_logs "
            "BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only'); END"
        )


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
