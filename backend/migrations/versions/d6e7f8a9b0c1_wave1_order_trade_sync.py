"""Wave 1-A：订单三件套 + 成交幂等与成交日期

Revision ID: d6e7f8a9b0c1
Revises: c5d6e7f8a9b0
Create Date: 2026-11-04

- orders 增加 order_ref/front_id/session_id（可空，OnRtnOrder 回报后回填）；
  撤单与对账必须按 FrontID+SessionID+OrderRef 三件套定位，禁止 order_id 尾号。
- trades 增加 trade_id（柜台成交唯一号）与 trade_date（CTP TradeDate）。
  trade_id 唯一约束按验收契约先做全局唯一，空值允许多行；
  Wave 2 引入 account_id 隔离后再评估改为 (account_id, trade_id)。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d6e7f8a9b0c1"
down_revision: str | None = "c5d6e7f8a9b0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("order_ref", sa.String(length=16), nullable=True))
    op.add_column("orders", sa.Column("front_id", sa.Integer(), nullable=True))
    op.add_column("orders", sa.Column("session_id", sa.Integer(), nullable=True))
    op.add_column("trades", sa.Column("trade_id", sa.String(length=64), nullable=True))
    op.add_column("trades", sa.Column("trade_date", sa.String(length=8), nullable=True))
    op.create_unique_constraint("uq_trades_trade_id", "trades", ["trade_id"])


def downgrade() -> None:
    op.drop_constraint("uq_trades_trade_id", "trades", type_="unique")
    op.drop_column("trades", "trade_date")
    op.drop_column("trades", "trade_id")
    op.drop_column("orders", "session_id")
    op.drop_column("orders", "front_id")
    op.drop_column("orders", "order_ref")
