"""结算单原始持仓留档：settlements.settlement_positions

Revision ID: b3c4d5e6f7a8
Revises: f9a0b1c2d3e4
Create Date: 2026-11-19

背景：结算单导入只保留对账摘要 ``diff_summary``，原始持仓明细（合约/
方向/手数/均价）未落库，事后无法按结算单重算或核对历史。本迁移新增
nullable JSONB ``settlement_positions`` 留档该明细。

兼容旧行：历史行不回填，保持 NULL，语义为 ``source_missing``（当时未
留存原始明细，禁止推测/伪造）；新导入即使无持仓也写 ``[]``。
downgrade 删除该列会丢失留档，存在非 NULL 行时 fail-closed。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b3c4d5e6f7a8"
down_revision: str | None = "f9a0b1c2d3e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "settlements"
_COLUMN = "settlement_positions"


def upgrade() -> None:
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(f"SELECT count(*) FROM {_TABLE} WHERE {_COLUMN} IS NOT NULL")
    ).scalar_one()
    if int(rows or 0) > 0:
        raise RuntimeError(
            f"b3c4d5e6f7a8 downgrade 拒绝：{_TABLE} 存在 {rows} 行原始持仓留档，"
            f"删除 {_COLUMN} 会丢失结算单明细，无法以后重算；请先备份/迁移留档"
        )
    op.drop_column(_TABLE, _COLUMN)
