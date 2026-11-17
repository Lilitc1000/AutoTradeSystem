"""B8-C3：``strategy_order_intents`` 增加 CODE 绝对止损/止盈价。

Revision ID: c3f4a5b6c7d8
Revises: b8b2c3d4e5f6
Create Date: 2026-11-17

背景：CODE ``ctx.open(stop_loss=..., take_profit=...)`` 是绝对价格，必须
随 OrderIntent 落库并透传到报单/保护单链路（C3 review P0）；此前表只有
``requested_lots``，没有保护价列，导致参数只能停留在内存。

降级纪律（F-108）：保护价是成交后建保护单的唯一证据，删除前若存在非 NULL
行则 fail-closed 拒绝降级，不做静默丢弃。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3f4a5b6c7d8"
down_revision: str | None = "b8b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "strategy_order_intents"
_COLUMNS = ("stop_loss_price", "take_profit_price")


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("stop_loss_price", sa.Numeric(20, 8), nullable=True))
    op.add_column(_TABLE, sa.Column("take_profit_price", sa.Numeric(20, 8), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT count(*) FROM strategy_order_intents "
            "WHERE stop_loss_price IS NOT NULL OR take_profit_price IS NOT NULL"
        )
    ).scalar_one()
    if int(rows or 0) > 0:
        raise RuntimeError(
            "c3f4a5b6c7d8 downgrade 拒绝：strategy_order_intents 存在带保护价的 intent "
            f"（{rows} 行），删除列会丢失保护单证据；请先备份/迁移数据"
        )
    for column in _COLUMNS:
        op.drop_column(_TABLE, column)
