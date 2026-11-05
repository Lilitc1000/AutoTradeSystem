"""Wave 1 保护单参数持久化

Revision ID: e7f8a9b0c1d2
Revises: d6e7f8a9b0c1
Create Date: 2026-11-04

- orders 增加 stop_loss_price/take_profit_price/trailing_mode/trail_distance
  （全部可空）：保护单参数在提交时落库，重启/补拉后仍能从订单表恢复，
  不再依赖 CtpTradeGateway 的内存映射。
- 旧订单没有保护单参数，保持 NULL；只有 OPEN 且参数非空时才会重建保护单。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e7f8a9b0c1d2"
down_revision: str | None = "d6e7f8a9b0c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("stop_loss_price", sa.Numeric(20, 8), nullable=True))
    op.add_column("orders", sa.Column("take_profit_price", sa.Numeric(20, 8), nullable=True))
    op.add_column("orders", sa.Column("trailing_mode", sa.String(length=16), nullable=True))
    op.add_column("orders", sa.Column("trail_distance", sa.Numeric(20, 8), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "trail_distance")
    op.drop_column("orders", "trailing_mode")
    op.drop_column("orders", "take_profit_price")
    op.drop_column("orders", "stop_loss_price")
