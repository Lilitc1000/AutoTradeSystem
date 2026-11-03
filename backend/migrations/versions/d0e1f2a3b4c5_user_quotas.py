"""用户状态/实盘授权/配额（M4-F-1）

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2026-11-03

M4-F-1 为多用户管理打基础：
- web_users.status 控制禁用登录；
- web_users.live_enabled 控制 LIVE 实盘实例创建/启动；
- user_quotas 限制策略、版本、实例、每日回测与单实例订阅数。
旧管理员默认 live_enabled=true，避免升级后管理员被自己的权限闸门挡住。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d0e1f2a3b4c5"
down_revision: str | None = "c9d0e1f2a3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "web_users",
        sa.Column("status", sa.String(length=16), nullable=False, server_default="active"),
    )
    op.add_column(
        "web_users",
        sa.Column("live_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.execute("UPDATE web_users SET live_enabled = true WHERE role = 'admin'")

    op.create_table(
        "user_quotas",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("max_strategies", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("max_versions_per_strategy", sa.Integer(), nullable=False, server_default="50"),
        sa.Column("max_instances", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("max_live_instances", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("max_daily_backtests", sa.Integer(), nullable=False, server_default="20"),
        sa.Column("max_symbols_per_instance", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["user_id"], ["web_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_user_quotas_user_id"),
    )


def downgrade() -> None:
    op.drop_table("user_quotas")
    op.drop_column("web_users", "live_enabled")
    op.drop_column("web_users", "status")
