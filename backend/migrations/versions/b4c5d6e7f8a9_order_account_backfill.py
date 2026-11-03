"""历史订单回填账号（M4-F-3）

Revision ID: b4c5d6e7f8a9
Revises: a3b4c5d6e7f8
Create Date: 2026-11-03
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "b4c5d6e7f8a9"
down_revision: str | None = "a3b4c5d6e7f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 单卡升级时只有一个激活账号；把旧订单归到它，避免多账号对账把历史成交误判为差异。
    op.execute(
        "UPDATE orders SET account_id = ("
        " SELECT id FROM trade_accounts WHERE is_active ORDER BY id LIMIT 1"
        ") WHERE account_id IS NULL"
    )


def downgrade() -> None:
    # 不回滚数据归属（历史事实）；只保留结构回滚由上一迁移负责。
    pass
