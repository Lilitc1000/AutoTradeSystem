"""trade_accounts (M3-e)

Revision ID: 8e4dedeaab12
Revises: 0001
Create Date: 2026-10-20 06:23:30.612574
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '8e4dedeaab12'
down_revision: str | None = '0001'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 原迁移为空，导致全新库在 c3 改 trade_accounts 约束时表不存在。
    op.create_table(
        "trade_accounts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("broker_id", sa.String(length=16), nullable=False, server_default="9999"),
        sa.Column("user_id", sa.String(length=32), nullable=False),
        sa.Column("encrypted_password", sa.Text(), nullable=False),
        sa.Column("app_id", sa.String(length=32), nullable=False, server_default="simnow_client_test"),
        sa.Column("encrypted_auth_code", sa.Text(), nullable=False, server_default=""),
        sa.Column("md_front", sa.String(length=128), nullable=False),
        sa.Column("trade_front", sa.String(length=128), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_test_ok", sa.Boolean(), nullable=True),
        sa.Column("last_test_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_test_msg", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_trade_accounts"),
        sa.UniqueConstraint("broker_id", "user_id", name="uq_trade_accounts_broker_user"),
    )
    op.create_index(
        "ix_trade_accounts_active", "trade_accounts", ["is_active"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_trade_accounts_active", table_name="trade_accounts")
    op.drop_table("trade_accounts")
