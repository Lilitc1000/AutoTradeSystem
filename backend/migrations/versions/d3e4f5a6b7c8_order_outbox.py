"""交易指令 DB outbox 表（O1-A）。

Revision ID: d3e4f5a6b7c8
Revises: c2d3e4f5a6b7
Create Date: 2026-11-22

只新增 ``order_outbox`` 表/约束/索引，不改既有表、无数据回填。字段与
``docs/agents/order-outbox-design.md`` §4 一致。

降级纪律（设计 §10.3）：生产不自动 drop 有数据的 outbox；本迁移在
``downgrade`` 时若表非空则 fail-closed，空表才删除（测试库/回滚演练）。

可重入：``Base.metadata.create_all`` 或历史手工变更可能已建出表，而
``alembic_version`` 仍停在旧版本；本迁移按「是否已存在」条件建表，避免
既有 MIG 测试 ``stamp 旧版本 → upgrade head`` 时 DuplicateTable。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d3e4f5a6b7c8"
down_revision: str | None = "c2d3e4f5a6b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "order_outbox"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT to_regclass('order_outbox')")).scalar() is not None:
        # 测试库由 create_all/stamp 组合先行建表；生产正常迁移不会走到这里。
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("outbox_id", sa.String(length=36), nullable=False),
        sa.Column("batch_id", sa.String(length=36), nullable=True),
        sa.Column("leg_no", sa.SmallInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("leg_count", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("instance_id", sa.String(length=64), nullable=False),
        sa.Column("signal_id", sa.String(length=32), nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("order_id", sa.String(length=64), nullable=False),
        sa.Column("contract", sa.String(length=32), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("offset", sa.String(length=16), nullable=False),
        sa.Column("quantity", sa.Numeric(20, 4), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("payload_version", sa.SmallInteger(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default="PENDING"
        ),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_owner", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_ack_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("terminal_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result_code", sa.String(length=64), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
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
            ["account_id"], ["trade_accounts.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("outbox_id", name="uq_order_outbox_id"),
        sa.UniqueConstraint("idempotency_key", name="uq_order_outbox_idem"),
        sa.CheckConstraint(
            "status IN ('PENDING','CLAIMED','PUBLISHED','ACKED','REJECTED',"
            "'EXPIRED','CANCELLED','DEAD')",
            name="status",
        ),
        sa.CheckConstraint(
            "source IN ('MANUAL','STRATEGY','ROLL','MANUAL_CLOSE')",
            name="source",
        ),
        sa.CheckConstraint("quantity > 0", name="qty"),
        sa.CheckConstraint("attempt_count >= 0", name="attempt"),
        sa.CheckConstraint(
            "leg_no >= 0 AND leg_count >= 1 AND leg_no < leg_count",
            name="leg",
        ),
        sa.CheckConstraint(
            "account_id IS NULL OR account_id > 0",
            name="account",
        ),
    )
    op.create_index(
        "ix_order_outbox_dispatch",
        _TABLE,
        ["status", "next_attempt_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('PENDING','PUBLISHED','CLAIMED')"),
    )
    op.create_index(
        "ix_order_outbox_ack_wait",
        _TABLE,
        ["last_published_at"],
        unique=False,
        postgresql_where=sa.text("status = 'PUBLISHED'"),
    )
    op.create_index(
        "ix_order_outbox_account_status",
        _TABLE,
        ["account_id", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_order_outbox_batch",
        _TABLE,
        ["batch_id", "leg_no"],
        unique=False,
        postgresql_where=sa.text("batch_id IS NOT NULL"),
    )
    op.create_index(
        "ix_order_outbox_source_status",
        _TABLE,
        ["source", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_order_outbox_expires",
        _TABLE,
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('PENDING','PUBLISHED','CLAIMED')"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    exists = bind.execute(
        sa.text("SELECT to_regclass(:name)"), {"name": f"public.{_TABLE}"}
    ).scalar()
    if exists is None:
        return
    rows = bind.execute(sa.text(f"SELECT count(*) FROM {_TABLE}")).scalar_one()
    if int(rows or 0) > 0:
        raise RuntimeError(
            "d3e4f5a6b7c8 downgrade 拒绝：order_outbox 非空"
            f"（{rows} 行）。非终态行删除会丢交易指令；请先人工处理/导出后再降级"
        )
    op.drop_table(_TABLE)
