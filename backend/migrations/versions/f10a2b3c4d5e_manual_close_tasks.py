"""人工平仓异步任务表（F-10 / F10-A）

Revision ID: f10a2b3c4d5e
Revises: c1d2e3f4a5b6
Create Date: 2026-11-12

只新增三张表与索引，无数据回填、不改既有表。生产不降级；开发库回滚前
必须确认没有 PENDING/RUNNING/RETRY_WAIT 任务（仍会被执行器领取）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f10a2b3c4d5e"
down_revision: str | None = "c1d2e3f4a5b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "manual_close_tasks",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.String(length=32), nullable=False),
        sa.Column("client_request_id", sa.String(length=64), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("owner_id", sa.Integer(), nullable=True),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("contract", sa.String(length=32), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("close_direction", sa.String(length=8), nullable=False),
        sa.Column("position_direction", sa.String(length=8), nullable=False),
        sa.Column("requested_quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("price_type", sa.String(length=8), nullable=False),
        sa.Column("limit_price", sa.Numeric(20, 8), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="PENDING"),
        sa.Column("plan_state", sa.String(length=16), nullable=False, server_default="UNPLANNED"),
        sa.Column("total_planned", sa.Numeric(18, 4), nullable=False, server_default="0"),
        sa.Column("total_filled", sa.Numeric(18, 4), nullable=False, server_default="0"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retryable_failure_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("wait_round_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result_remaining", sa.Numeric(18, 4), nullable=True),
        sa.Column("result_remaining_source", sa.String(length=16), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("broker_snapshot_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_owner", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["account_id"], ["trade_accounts.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id"),
        sa.UniqueConstraint("client_request_id"),
        sa.CheckConstraint("requested_quantity > 0", name="requested"),
        sa.CheckConstraint(
            "total_planned >= 0 AND total_planned <= requested_quantity",
            name="planned",
        ),
        sa.CheckConstraint(
            "total_filled >= 0 AND total_filled <= total_planned",
            name="filled",
        ),
    )
    op.create_index(
        "ix_manual_close_tasks_account_id", "manual_close_tasks", ["account_id"], unique=False
    )
    op.create_index(
        "uq_manual_close_tasks_active",
        "manual_close_tasks",
        ["account_id", "contract", "position_direction"],
        unique=True,
        postgresql_where=sa.text("status IN ('PENDING','RUNNING','RETRY_WAIT')"),
    )
    op.create_index(
        "ix_manual_close_tasks_status_next_retry",
        "manual_close_tasks",
        ["status", "next_retry_at"],
        unique=False,
    )
    op.create_index(
        "ix_manual_close_tasks_account_created",
        "manual_close_tasks",
        ["account_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "manual_close_legs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("leg_no", sa.Integer(), nullable=False),
        sa.Column("offset", sa.String(length=16), nullable=False),
        sa.Column("planned_quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("filled_quantity", sa.Numeric(18, 4), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="PLANNED"),
        sa.Column("current_attempt_no", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_order_id", sa.String(length=64), nullable=True),
        sa.Column("last_signal_id", sa.String(length=32), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.ForeignKeyConstraint(["task_id"], ["manual_close_tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id", "leg_no", name="uq_manual_close_legs_task_leg"),
        sa.CheckConstraint("planned_quantity > 0", name="planned"),
        sa.CheckConstraint(
            "filled_quantity >= 0 AND filled_quantity <= planned_quantity",
            name="filled",
        ),
    )
    op.create_index("ix_manual_close_legs_task_id", "manual_close_legs", ["task_id"], unique=False)

    op.create_table(
        "manual_close_attempts",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("leg_id", sa.Integer(), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("signal_id", sa.String(length=32), nullable=False),
        sa.Column("round_id", sa.String(length=16), nullable=False),
        sa.Column("order_id", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="PUBLISHING"),
        sa.Column("requested_quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("filled_quantity", sa.Numeric(18, 4), nullable=False, server_default="0"),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.ForeignKeyConstraint(["task_id"], ["manual_close_tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["leg_id"], ["manual_close_legs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key"),
        sa.UniqueConstraint("leg_id", "attempt_no", name="uq_manual_close_attempts_leg_attempt"),
        sa.CheckConstraint("attempt_no > 0", name="attempt_no"),
        sa.CheckConstraint("requested_quantity > 0", name="requested"),
        sa.CheckConstraint(
            "filled_quantity >= 0 AND filled_quantity <= requested_quantity",
            name="filled",
        ),
    )
    op.create_index(
        "ix_manual_close_attempts_task_id", "manual_close_attempts", ["task_id"], unique=False
    )
    op.create_index(
        "ix_manual_close_attempts_leg_id", "manual_close_attempts", ["leg_id"], unique=False
    )


def downgrade() -> None:
    # 先删子表；三表均为 additive，无既有数据依赖。
    op.drop_table("manual_close_attempts")
    op.drop_table("manual_close_legs")
    op.drop_table("manual_close_tasks")
