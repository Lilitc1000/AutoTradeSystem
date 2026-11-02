"""backtest_trades 增加 symbol（M4-0）

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-11-02

回测交易明细需要按品种筛选/在 K 线上标注；contract 不能直接当 symbol 用。
已有行用空串回填，新写入由应用层填充。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e5f6a7b8c9"
down_revision: str | None = "c3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "backtest_trades",
        sa.Column("symbol", sa.String(length=32), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("backtest_trades", "symbol")
