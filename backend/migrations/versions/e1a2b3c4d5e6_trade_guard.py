"""交易保护（Trade Guard）最小数据模型。

Revision ID: e1a2b3c4d5e6
Revises: d9e0f1a2b3c4
Create Date: 2026-12-30

只新增三张表与索引，不改既有表、无数据回填：
- ``account_trade_guards``：账号 1:1 保护配置（阈值 + 程序化实盘确认）；
- ``trade_controls``：全局/账号控制状态（scope_key = GLOBAL / ACCOUNT:<id>）；
- ``trade_order_attempts``：真实报单/撤单尝试（PENDING/SUBMITTED/UNKNOWN）。

可重入：测试库可能由 ``Base.metadata.create_all`` 或 ``stamp 旧版本 → upgrade``
先行建表；本迁移按表是否存在条件建表，避免 DuplicateTable。
降级 fail-closed：任一新表仍有数据时拒绝删除（计数/确认/控制审计证据），
需先备份/导出并人工清理后才允许降级；空表可正常回滚重建。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e1a2b3c4d5e6"
down_revision: str | None = "d9e0f1a2b3c4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("trade_order_attempts", "account_trade_guards", "trade_controls")


def _table_exists(bind: sa.engine.Connection, table: str) -> bool:
    return bind.execute(sa.text("SELECT to_regclass(:name)"), {"name": f"public.{table}"}).scalar() is not None


def _create_account_trade_guards(bind: sa.engine.Connection) -> None:
    if _table_exists(bind, "account_trade_guards"):
        return
    op.create_table(
        "account_trade_guards",
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("config", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("programmatic_approved", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("approval_reference", sa.String(length=255), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["trade_accounts.id"],
            name="fk_account_trade_guards_account_id_trade_accounts",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("account_id", name="pk_account_trade_guards"),
    )


def _create_trade_controls(bind: sa.engine.Connection) -> None:
    if _table_exists(bind, "trade_controls"):
        return
    op.create_table(
        "trade_controls",
        sa.Column("scope_key", sa.String(length=32), nullable=False),
        sa.Column("mode", sa.String(length=16), nullable=False, server_default="ACTIVE"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("updated_by", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.PrimaryKeyConstraint("scope_key", name="pk_trade_controls"),
        sa.CheckConstraint("mode IN ('ACTIVE','SUSPEND_OPEN','HALT_ALL')", name="mode"),
        sa.CheckConstraint("version >= 1", name="version"),
    )


def _create_trade_order_attempts(bind: sa.engine.Connection) -> None:
    if _table_exists(bind, "trade_order_attempts"):
        return
    op.create_table(
        "trade_order_attempts",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("attempt_id", sa.String(length=160), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("action", sa.String(length=8), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="PENDING"),
        sa.Column("trading_day", sa.Date(), nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("contract", sa.String(length=32), nullable=True),
        sa.Column("symbol", sa.String(length=32), nullable=True),
        sa.Column("exchange", sa.String(length=16), nullable=True),
        sa.Column("direction", sa.String(length=8), nullable=True),
        sa.Column("offset", sa.String(length=16), nullable=True),
        sa.Column("price_type", sa.String(length=8), nullable=True),
        sa.Column("price", sa.Numeric(20, 8), nullable=True),
        sa.Column("quantity", sa.Numeric(20, 4), nullable=True),
        sa.Column("order_id", sa.String(length=64), nullable=True),
        sa.Column("instance_id", sa.String(length=64), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("detail", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["trade_accounts.id"],
            name="fk_trade_order_attempts_account_id_trade_accounts",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_trade_order_attempts"),
        sa.UniqueConstraint("attempt_id", name="uq_trade_order_attempts_attempt_id"),
        sa.CheckConstraint("action IN ('ORDER','CANCEL')", name="action"),
        sa.CheckConstraint("status IN ('PENDING','SUBMITTED','UNKNOWN')", name="status"),
        sa.CheckConstraint("quantity IS NULL OR quantity > 0", name="quantity"),
    )
    op.create_index(
        "ix_trade_order_attempts_account_id",
        "trade_order_attempts",
        ["account_id"],
        unique=False,
    )
    op.create_index(
        "ix_trade_order_attempts_account_submitted",
        "trade_order_attempts",
        ["account_id", "submitted_at"],
        unique=False,
    )
    op.create_index(
        "ix_trade_order_attempts_account_day_action",
        "trade_order_attempts",
        ["account_id", "trading_day", "action"],
        unique=False,
    )
    op.create_index(
        "ix_trade_order_attempts_dup",
        "trade_order_attempts",
        ["account_id", "action", "contract", "submitted_at"],
        unique=False,
    )


def upgrade() -> None:
    bind = op.get_bind()
    _create_account_trade_guards(bind)
    _create_trade_controls(bind)
    _create_trade_order_attempts(bind)


def downgrade() -> None:
    bind = op.get_bind()
    non_empty: dict[str, int] = {}
    for table in _TABLES:
        if _table_exists(bind, table):
            count = int(bind.execute(sa.text(f'SELECT count(*) FROM "{table}"')).scalar_one() or 0)
            if count > 0:
                non_empty[table] = count
    if non_empty:
        raise RuntimeError(
            "e1a2b3c4d5e6 downgrade 拒绝：Trade Guard 表仍有数据 "
            f"{non_empty}；删除会丢失报撤单计数/程序化确认/控制状态审计证据，"
            "请先备份/导出并人工清理后再降级"
        )
    for table in _TABLES:
        if _table_exists(bind, table):
            op.drop_table(table)
