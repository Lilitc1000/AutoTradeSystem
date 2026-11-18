"""C5 P0：``strategy_position_ownership`` 增加发单前占位量 ``reserved_qty``。

Revision ID: e8f9a0b1c2d3
Revises: c3f4a5b6c7d8
Create Date: 2026-11-18

背景：IR/CODE 多实例同账号同品种并发开仓时，订单在 ownership 落库前已发到
柜台；两个成交争用 ``uq_strategy_ownership_active``，后到者成交但无归属
（柜台有仓、ownership 缺失，2026-11-18 C5 验收事故）。

本迁移只加一列：发单前把 ``(account_id, symbol)`` 以占位形式写入 ownership
（``remaining_qty=0``、``reserved_qty=数量``），复用活动唯一索引实现原子
占位/阻断；成交后投影清 0，拒单/取消释放。旧行默认 0，行为不变。

降级纪律（F-108）：占位是“已发单未成交”的唯一证据，删除列前若存在
``reserved_qty > 0`` 的活动行则 fail-closed 拒绝降级。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8f9a0b1c2d3"
down_revision: str | None = "c3f4a5b6c7d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "strategy_position_ownership"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(
            "reserved_qty",
            sa.Numeric(20, 4),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "ck_strategy_ownership_reserved_qty",
        _TABLE,
        "reserved_qty >= 0 AND reserved_qty <= opened_qty",
    )


def downgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT count(*) FROM strategy_position_ownership "
            "WHERE released_at IS NULL AND reserved_qty > 0"
        )
    ).scalar_one()
    if int(rows or 0) > 0:
        raise RuntimeError(
            "e8f9a0b1c2d3 downgrade 拒绝：strategy_position_ownership 存在占位行 "
            f"（{rows} 行，已发单未成交），删除 reserved_qty 会丢失发单证据；"
            "请先等待成交/取消并释放占位"
        )
    op.drop_constraint(
        "ck_strategy_ownership_reserved_qty", _TABLE, type_="check"
    )
    op.drop_column(_TABLE, "reserved_qty")
