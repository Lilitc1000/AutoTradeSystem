"""结算单自动拉取作业表 settlement_fetch_jobs（Wave S3-B）。

Revision ID: e9f0a1b2c3d4
Revises: a2b3c4d5e6f7
Create Date: 2026-11-25

additive 迁移：只新增独立队列表、约束与索引，不改既有结算/文档表。
作业只存调度元数据（账号/交易日/状态/租约/错误码/字节数/摘要），
**不得**含原文、客户号或任何凭证（INV-S3-01）。

降级纪律：只要存在任何行，``downgrade`` 必须 fail-closed 拒绝，避免静默
丢失“某账号某交易日已拉取/已耗尽”的审计事实；空表才允许删除。

可重入：测试库 ``Base.metadata.create_all`` 可能已建出本表而
``alembic_version`` 仍落后；升级按表是否存在跳过，降级同样幂等。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e9f0a1b2c3d4"
down_revision: str | None = "a2b3c4d5e6f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "settlement_fetch_jobs"
_DUE_INDEX = "ix_settlement_fetch_jobs_due"
_STATUSES = ("PENDING", "CLAIMED", "SUCCESS", "EMPTY", "EXHAUSTED", "CANCELLED")
_TRIGGERS = ("schedule", "restart", "login", "manual")


def _table_exists(bind: sa.engine.Connection) -> bool:
    return (
        bind.execute(
            sa.text("SELECT to_regclass('settlement_fetch_jobs')")
        ).scalar()
        is not None
    )


def _index_exists(bind: sa.engine.Connection, name: str) -> bool:
    return (
        bind.execute(
            sa.text(
                "SELECT 1 FROM pg_indexes "
                "WHERE tablename = :table AND indexname = :index"
            ),
            {"table": _TABLE, "index": name},
        ).scalar()
        is not None
    )


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    bind = op.get_bind()
    if _table_exists(bind):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("trading_day", sa.Date(), nullable=False),
        sa.Column(
            "source", sa.String(length=16), nullable=False, server_default="ctp"
        ),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default="PENDING"
        ),
        sa.Column(
            "priority", sa.SmallInteger(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "attempts", sa.SmallInteger(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "max_attempts",
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text("6"),
        ),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "window_deadline", sa.DateTime(timezone=True), nullable=False
        ),
        sa.Column("lease_owner", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "trigger",
            sa.String(length=16),
            nullable=False,
            server_default="schedule",
        ),
        sa.Column("last_error_code", sa.String(length=32), nullable=True),
        sa.Column("last_error_msg", sa.String(length=256), nullable=True),
        sa.Column("settlement_id", sa.BigInteger(), nullable=True),
        sa.Column("raw_bytes", sa.Integer(), nullable=True),
        sa.Column("raw_sha256", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["trade_accounts.id"],
            name="fk_settlement_fetch_jobs_account_id_trade_accounts",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "account_id",
            "trading_day",
            "source",
            name="uq_settlement_fetch_jobs",
        ),
        # alembic op.create_table 沿用 Base 命名约定
        # ``ck_%(table_name)s_%(constraint_name)s``。
        sa.CheckConstraint(
            f"status IN ({_sql_in(_STATUSES)})", name="status"
        ),
        sa.CheckConstraint(
            f"trigger IN ({_sql_in(_TRIGGERS)})", name="trigger"
        ),
    )
    op.create_index(
        _DUE_INDEX,
        _TABLE,
        ["status", sa.text("priority DESC"), "next_attempt_at"],
        unique=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind):
        return
    rows = bind.execute(sa.text(f"SELECT count(*) FROM {_TABLE}")).scalar_one()
    if int(rows or 0) > 0:
        raise RuntimeError(
            f"{revision} downgrade 拒绝：{_TABLE} 存在 {rows} 行作业记录。"
            "删除表会丢失结算单拉取审计事实，请先人工导出/处理后再降级"
        )
    if _index_exists(bind, _DUE_INDEX):
        op.drop_index(_DUE_INDEX, table_name=_TABLE)
    op.drop_table(_TABLE)
