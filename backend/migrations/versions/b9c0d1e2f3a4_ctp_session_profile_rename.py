"""F80-D：账号窗口字段 md_session_profile 正式更名为 ctp_session_profile

Revision ID: b9c0d1e2f3a4
Revises: a8b9c0d1e2f3
Create Date: 2026-11-13

背景：a8b9 引入的 ``md_session_profile`` 实际是 CTP 前置服务窗口，不仅
影响 md_gateway，也用于 trade_gateway 决定窗口外不启动/不重连交易 worker。
正式方案把列名改为 ``ctp_session_profile``，约束名同步重命名。

本迁移只做 rename，**不改任何账号值**：正式库已按用户配置把 318 设为
``SIMNOW_7X24``，rename 后原值原样保留；不按账号名/前置地址回填。
downgrade 反向 rename，列名与约束名恢复为 md_session_profile，数据不变。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b9c0d1e2f3a4"
down_revision: str | None = "a8b9c0d1e2f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_COLUMN = "md_session_profile"
_NEW_COLUMN = "ctp_session_profile"
_OLD_CONSTRAINT = "ck_trade_accounts_md_session_profile"
_NEW_CONSTRAINT = "ck_trade_accounts_ctp_session_profile"
_CHECK_SQL = "{column} IN ('STANDARD','SIMNOW_7X24')"


def upgrade() -> None:
    # 先删旧约束，再 rename 列，最后按新列名/新约束名重建；VALUES 不变。
    op.drop_constraint(_OLD_CONSTRAINT, "trade_accounts", type_="check")
    op.alter_column(
        "trade_accounts",
        _OLD_COLUMN,
        new_column_name=_NEW_COLUMN,
        existing_type=sa.String(length=16),
        existing_nullable=False,
        existing_server_default="STANDARD",
    )
    op.create_check_constraint(
        _NEW_CONSTRAINT,
        "trade_accounts",
        _CHECK_SQL.format(column=_NEW_COLUMN),
    )


def downgrade() -> None:
    op.drop_constraint(_NEW_CONSTRAINT, "trade_accounts", type_="check")
    op.alter_column(
        "trade_accounts",
        _NEW_COLUMN,
        new_column_name=_OLD_COLUMN,
        existing_type=sa.String(length=16),
        existing_nullable=False,
        existing_server_default="STANDARD",
    )
    op.create_check_constraint(
        _OLD_CONSTRAINT,
        "trade_accounts",
        _CHECK_SQL.format(column=_OLD_COLUMN),
    )
