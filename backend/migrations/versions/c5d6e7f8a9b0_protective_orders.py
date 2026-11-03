"""保护单表（M4-G 止损/止盈）

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
Create Date: 2026-11-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c5d6e7f8a9b0"
down_revision: str | None = "b4c5d6e7f8a9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "protective_orders",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("protective_id", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("instance_id", sa.String(length=64), nullable=True),
        sa.Column("parent_order_id", sa.String(length=64), nullable=True),
        sa.Column("contract", sa.String(length=32), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("position_direction", sa.String(length=8), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("trigger_price", sa.Numeric(20, 8), nullable=False),
        sa.Column("trigger_when", sa.String(length=4), nullable=False),
        sa.Column("quantity", sa.Numeric(20, 4), nullable=False),
        sa.Column("trailing_mode", sa.String(length=16), nullable=False, server_default="NONE"),
        sa.Column("trail_distance", sa.Numeric(20, 8), nullable=True),
        sa.Column("trail_reference", sa.Numeric(20, 8), nullable=True),
        sa.Column("oco_group", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="ARMED"),
        sa.Column("created_by", sa.String(length=64), nullable=False, server_default="system"),
        sa.Column("triggered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("executed_order_id", sa.String(length=64), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["owner_id"], ["web_users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["account_id"], ["trade_accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("protective_id"),
        sa.CheckConstraint("quantity > 0", name="ck_protective_orders_quantity"),
        sa.CheckConstraint("trigger_price > 0", name="ck_protective_orders_trigger_price"),
    )
    op.create_index("ix_protective_orders_owner_id", "protective_orders", ["owner_id"], unique=False)
    op.create_index("ix_protective_orders_account_id", "protective_orders", ["account_id"], unique=False)
    op.create_index("ix_protective_orders_oco_group", "protective_orders", ["oco_group"], unique=False)
    op.create_index("ix_protective_orders_status", "protective_orders", ["status"], unique=False)
    op.create_index(
        "ix_protective_orders_owner_status", "protective_orders", ["owner_id", "status"], unique=False
    )
    op.create_index(
        "ix_protective_orders_account_status", "protective_orders", ["account_id", "status"], unique=False
    )


def downgrade() -> None:
    op.drop_table("protective_orders")
