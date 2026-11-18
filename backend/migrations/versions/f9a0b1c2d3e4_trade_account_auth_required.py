"""账号级认证开关：trade_accounts.auth_required

Revision ID: f9a0b1c2d3e4
Revises: e8f9a0b1c2d3
Create Date: 2026-11-18

背景：SimNow 等看穿式认证柜台要求 AppID/AuthCode；NSight 等柜台不要求。
开关必须落在账号行，由使用者显式选择，**不按 BrokerID 或前置地址猜测**。

本迁移只做结构变更：新增列、默认 true（SimNow 语义），存量账号一律保持
true，不自动替 NSight 账号关闭；需要 false 的账号由使用者在创建/编辑时
显式设置。downgrade 仅删除列，不改动账号业务数据。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f9a0b1c2d3e4"
down_revision: str | None = "e8f9a0b1c2d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "trade_accounts",
        sa.Column(
            "auth_required",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )


def downgrade() -> None:
    op.drop_column("trade_accounts", "auth_required")
