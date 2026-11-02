"""backtest_runs 任务化字段（M4-A）

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-11-02

回测从同步调用改为后台任务：记录请求快照、进度、取消标记、错误与起止时间。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e5f6a7b8c9d0"
down_revision: str | None = "d4e5f6a7b8c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "backtest_runs",
        sa.Column("progress", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "backtest_runs",
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("backtest_runs", sa.Column("error", sa.Text(), nullable=True))
    op.add_column(
        "backtest_runs",
        sa.Column("request", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        "backtest_runs",
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "backtest_runs",
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("backtest_runs", "finished_at")
    op.drop_column("backtest_runs", "started_at")
    op.drop_column("backtest_runs", "request")
    op.drop_column("backtest_runs", "error")
    op.drop_column("backtest_runs", "cancel_requested")
    op.drop_column("backtest_runs", "progress")
