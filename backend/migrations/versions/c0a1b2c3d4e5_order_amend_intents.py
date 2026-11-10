"""改单单飞租约表（W12-B1-C05）

Revision ID: c0a1b2c3d4e5
Revises: b016a2b3c4d5
Create Date: 2026-11-10

C05 复审：两个并发 amend 请求能同时读到 PENDING/SUBMITTED，各自撤单、
各自轮询到 CANCELLED 并以不同 signal_id 重下 → 重复下单。进程内锁在
多 worker 下无效，必须数据库级单飞：

- ``order_amend_intents`` 每行一次改单尝试；部分唯一索引
  ``uq_order_amend_intents_active`` 只约束 ``status = 'ACTIVE'``，
  并发 INSERT 只有一个成功，其余 409 ``ORDER_AMEND_IN_PROGRESS``；
- 终态行保留用于追溯，不参与互斥；
- ``expires_at`` 兜底进程崩溃：下一次抢占先用条件 UPDATE 把过期
  ACTIVE 置 EXPIRED，再 INSERT。

downgrade 直接删除租约表：表中只有运行期锁状态，审计事实在
``audit_log`` 的 ``order.amend.request/result``，回滚不丢账本。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c0a1b2c3d4e5"
down_revision: str | None = "b016a2b3c4d5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "order_amend_intents",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_id", sa.String(length=64), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("new_signal_id", sa.String(length=32), nullable=True),
        sa.Column(
            "status", sa.String(length=24), nullable=False, server_default="ACTIVE"
        ),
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
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id"], ["trade_accounts.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_order_amend_intents_active",
        "order_amend_intents",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("status = 'ACTIVE'"),
    )
    op.create_index(
        "ix_order_amend_intents_order_created",
        "order_amend_intents",
        ["order_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_order_amend_intents_order_created", table_name="order_amend_intents"
    )
    op.drop_index(
        "uq_order_amend_intents_active", table_name="order_amend_intents"
    )
    op.drop_table("order_amend_intents")
