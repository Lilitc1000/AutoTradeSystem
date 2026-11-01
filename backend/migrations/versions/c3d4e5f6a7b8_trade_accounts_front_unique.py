"""trade_accounts 唯一约束改为 broker+user+trade_front

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-11-02

同一 SimNow 资金账号需要同时保存 7x24 与仿真两套前置（交易前置不同）。
原 (broker_id, user_id) 唯一约束会把第二套挡成 500；改为交易前置参与唯一。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "c3d4e5f6a7b8"
down_revision: str | None = "b2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("uq_trade_accounts_broker_user", "trade_accounts", type_="unique")
    op.create_unique_constraint(
        "uq_trade_accounts_broker_user_front",
        "trade_accounts",
        ["broker_id", "user_id", "trade_front"],
    )


def downgrade() -> None:
    op.drop_constraint("uq_trade_accounts_broker_user_front", "trade_accounts", type_="unique")
    op.create_unique_constraint(
        "uq_trade_accounts_broker_user",
        "trade_accounts",
        ["broker_id", "user_id"],
    )
