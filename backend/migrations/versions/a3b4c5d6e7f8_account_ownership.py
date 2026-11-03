"""交易账号 owner / 每用户激活 / 订单账号归属（M4-F-3）

Revision ID: a3b4c5d6e7f8
Revises: f2a3b4c5d6e7
Create Date: 2026-11-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3b4c5d6e7f8"
down_revision: str | None = "f2a3b4c5d6e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("trade_accounts", sa.Column("owner_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_trade_accounts_owner_id_web_users",
        "trade_accounts",
        "web_users",
        ["owner_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_trade_accounts_owner_id", "trade_accounts", ["owner_id"], unique=False)
    # 历史账号归到首个管理员，避免升级后没有 owner 的账号无法被普通用户识别。
    op.execute(
        "UPDATE trade_accounts SET owner_id = ("
        " SELECT id FROM web_users WHERE role = 'admin' ORDER BY id LIMIT 1"
        ") WHERE owner_id IS NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_trade_accounts_owner_active "
        "ON trade_accounts (owner_id) WHERE is_active AND owner_id IS NOT NULL"
    )
    op.add_column("orders", sa.Column("account_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_orders_account_id_trade_accounts",
        "orders",
        "trade_accounts",
        ["account_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_orders_account_id", "orders", ["account_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_orders_account_id", table_name="orders")
    op.drop_constraint("fk_orders_account_id_trade_accounts", "orders", type_="foreignkey")
    op.drop_column("orders", "account_id")
    op.execute("DROP INDEX IF EXISTS uq_trade_accounts_owner_active")
    op.drop_index("ix_trade_accounts_owner_id", table_name="trade_accounts")
    op.drop_constraint("fk_trade_accounts_owner_id_web_users", "trade_accounts", type_="foreignkey")
    op.drop_column("trade_accounts", "owner_id")
