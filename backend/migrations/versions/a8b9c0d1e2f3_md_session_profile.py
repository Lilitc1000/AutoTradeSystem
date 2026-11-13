"""F80-D：trade_accounts 增加账号级行情窗口 profile

Revision ID: a8b9c0d1e2f3
Revises: b7c8d9e0f1a2
Create Date: 2026-11-13

背景：SimNow 7x24 前置只在 16:00–次日 09:00 提供服务，而通用交易时段门控会
在日盘误连并持续 4097。此前用 ``CTP_MD_SESSION_PROFILES`` 环境变量按
account_id 配置，属于临时映射；正式方案把 profile 落到账号行，由 md_gateway
读取 active account 的配置。

本迁移只做结构变更：新增列、列默认 ``STANDARD``、取值约束。**不按账号名或
前置地址回填**——已有账号（包括历史 318）一律保持默认 ``STANDARD``，需要
``SIMNOW_7X24`` 的账号由使用者在账号编辑中显式设置，迁移不替用户猜测。
downgrade 仅删除列与约束，不改动账号业务数据。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a8b9c0d1e2f3"
down_revision: str | None = "b7c8d9e0f1a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "trade_accounts",
        sa.Column(
            "md_session_profile",
            sa.String(length=16),
            nullable=False,
            server_default="STANDARD",
        ),
    )
    op.create_check_constraint(
        "ck_trade_accounts_md_session_profile",
        "trade_accounts",
        "md_session_profile IN ('STANDARD','SIMNOW_7X24')",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_trade_accounts_md_session_profile",
        "trade_accounts",
        type_="check",
    )
    op.drop_column("trade_accounts", "md_session_profile")
