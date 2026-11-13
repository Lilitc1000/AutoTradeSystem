"""orders 增加柜台报单时间/交易日（P2-05）

Revision ID: a9b0c1d2e3f4
Revises: d2e3f4a5b6c7
Create Date: 2026-11-14

订单展示需要同时保留两类时间：
- 柜台时间：CTP ``InsertTime``（HH:MM:SS 原样，无日期）与 ``TradingDay``
  （YYYYMMDD，7x24 仿真可能是虚拟交易日）；
- 本地接收时间：沿用既有 ``created_at``，不改语义、不做时区换算。

两列均可空：旧行、外部订单、成交兜底占位行可能没有柜台字段。降级直接
删除两列（仅新增可空列，无数据回填，可逆）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9b0c1d2e3f4"
down_revision: str | None = "d2e3f4a5b6c7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "orders", sa.Column("broker_insert_time", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "orders", sa.Column("broker_trading_day", sa.String(length=8), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("orders", "broker_trading_day")
    op.drop_column("orders", "broker_insert_time")
