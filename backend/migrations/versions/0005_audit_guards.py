"""audit_logs：append-only 触发器（P3 加固）

Revision ID: 0005_audit_guards
Revises: 0004_metric_context
Create Date: 2026-12-09

审计表只允许 INSERT：任何 UPDATE / DELETE 由数据库触发器直接拒绝
（架构文档 3 安全：审计 append-only）。SQLite 触发器与
``app.db.install_audit_guards`` 等价。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005_audit_guards"
down_revision: str | None = "0004_metric_context"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        return
    op.execute(
        "CREATE TRIGGER IF NOT EXISTS audit_logs_no_update BEFORE UPDATE ON audit_logs "
        "BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only'); END"
    )
    op.execute(
        "CREATE TRIGGER IF NOT EXISTS audit_logs_no_delete BEFORE DELETE ON audit_logs "
        "BEGIN SELECT RAISE(ABORT, 'audit_logs is append-only'); END"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        return
    op.execute("DROP TRIGGER IF EXISTS audit_logs_no_update")
    op.execute("DROP TRIGGER IF EXISTS audit_logs_no_delete")
