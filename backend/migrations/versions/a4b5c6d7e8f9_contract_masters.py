"""权威合约主数据表（contract_masters）。

Revision ID: a4b5c6d7e8f9
Revises: f2b3c4d5e6f7
Create Date: 2026-12-30

只新增 ``contract_masters`` 表/约束/索引，不改既有 ``instruments`` 等表：
- ``(symbol, contract)`` 唯一；按 contract 与 (symbol, is_trading, expire_date) 建查询索引；
- 生命周期/日期由 CTP 权威、TQ 补涨跌停等日参数；合并逻辑在应用层；
- ``source``/``source_ts``/``updated_at``/``raw`` 记录来源与审计摘要。

可重入：测试库可能由 ``Base.metadata.create_all`` 或 ``stamp 旧版本 → upgrade``
先行建表；本迁移按表是否存在条件建表，避免 DuplicateTable。
降级：本表是合约主数据缓存/派生视图，downgrade 直接删除表（不触及既有业务表）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a4b5c6d7e8f9"
down_revision: str | None = "f2b3c4d5e6f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "contract_masters"


def _table_exists(bind: sa.engine.Connection) -> bool:
    return bind.execute(sa.text("SELECT to_regclass(:name)"), {"name": f"public.{_TABLE}"}).scalar() is not None


def upgrade() -> None:
    bind = op.get_bind()
    if _table_exists(bind):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("exchange", sa.String(length=16), nullable=False),
        sa.Column("contract", sa.String(length=32), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("tick_size", sa.Numeric(20, 8), nullable=True),
        sa.Column("multiplier", sa.Numeric(20, 8), nullable=True),
        sa.Column("open_date", sa.Date(), nullable=True),
        sa.Column("expire_date", sa.Date(), nullable=True),
        sa.Column("life_phase", sa.String(length=16), nullable=True),
        sa.Column("is_trading", sa.Boolean(), nullable=True),
        sa.Column("upper_limit", sa.Numeric(20, 8), nullable=True),
        sa.Column("lower_limit", sa.Numeric(20, 8), nullable=True),
        sa.Column("max_limit_order_volume", sa.Integer(), nullable=True),
        sa.Column("min_limit_order_volume", sa.Integer(), nullable=True),
        sa.Column("margin_rate", sa.Numeric(10, 6), nullable=True),
        sa.Column("source", sa.String(length=16), nullable=False, server_default="TQ"),
        sa.Column("source_ts", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("raw", postgresql.JSONB(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_contract_masters"),
        sa.UniqueConstraint("symbol", "contract", name="uq_contract_masters_symbol_contract"),
        sa.CheckConstraint("tick_size IS NULL OR tick_size > 0", name="tick_size"),
        sa.CheckConstraint("multiplier IS NULL OR multiplier > 0", name="multiplier"),
    )
    op.create_index("ix_contract_masters_contract", _TABLE, ["contract"], unique=False)
    op.create_index(
        "ix_contract_masters_symbol_trading",
        _TABLE,
        ["symbol", "is_trading", "expire_date"],
        unique=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    if _table_exists(bind):
        op.drop_table(_TABLE)
