"""sessions.metric_context：多轮指标上下文（P2 回修）

Revision ID: 0004_metric_context
Revises: 0003_shares
Create Date: 2026-12-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_metric_context"
down_revision: str | None = "0003_shares"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 多轮追问未点名指标时继承上一轮指标；NULL 表示会话尚无指标上下文
    op.add_column(
        "sessions",
        sa.Column("metric_context", sa.String(255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("sessions", "metric_context")
