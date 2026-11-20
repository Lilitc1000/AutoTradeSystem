"""换月计划与腿表、ownership/保护单迁移列（Wave RC-F1）

Revision ID: c7d8e9f0a1b2
Revises: b3c4d5e6f7a8
Create Date: 2026-11-20

只新增 ``roll_plans`` / ``roll_legs`` 与两处 additive 列（设计 §6.1）：

- ``protective_orders.roll_plan_id`` / ``roll_source_protective_id``；
- ``strategy_position_ownership.rolling_plan_id`` / ``closed_for_roll_qty``。

不 seed 数据、不改既有行；``closed_for_roll_qty`` 旧行默认 0。
降级纪律（F-108）：计划/腿是本批唯一账本证据，``downgrade`` 前若存在任何
``roll_plans`` 行或非空 ``rolling_plan_id`` 则 fail-closed，拒绝静默丢账。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7d8e9f0a1b2"
down_revision: str | None = "b3c4d5e6f7a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PLAN_STATUSES = (
    "DETECTED",
    "PRECHECK_BLOCKED",
    "PRECHECK_OK",
    "WAITING_EXEC_BAR",
    "PROTECTIVE_SUSPENDING",
    "CLOSE_SUBMITTED",
    "CLOSE_PARTIAL",
    "CLOSE_FILLED",
    "OPEN_SUBMITTED",
    "OPEN_PARTIAL",
    "OPEN_FILLED",
    "PROTECTIVE_REBUILDING",
    "PROTECTIVE_REBUILT",
    "COMPLETED",
    "MANUAL_REQUIRED",
    "CANCELLED",
)
_LEG_STATUSES = ("PENDING", "SUBMITTED", "PARTIAL", "FILLED", "REJECTED", "CANCELLED", "FAILED")
_LEG_GROUPS = ("STRATEGY", "MANUAL")
_LEG_TYPES = ("CLOSE_OLD", "OPEN_NEW", "PROTECTIVE_CANCEL", "PROTECTIVE_REBUILD")


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    op.create_table(
        "roll_plans",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("plan_id", sa.String(length=32), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("old_contract", sa.String(length=32), nullable=False),
        sa.Column("new_contract", sa.String(length=32), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("trigger_source", sa.String(length=24), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="DETECTED"),
        sa.Column("ownership_kind", sa.String(length=16), nullable=False),
        sa.Column("planned_qty", sa.Numeric(20, 4), nullable=False, server_default="0"),
        sa.Column("strategy_qty", sa.Numeric(20, 4), nullable=False, server_default="0"),
        sa.Column("manual_qty", sa.Numeric(20, 4), nullable=False, server_default="0"),
        sa.Column("external_qty", sa.Numeric(20, 4), nullable=False, server_default="0"),
        sa.Column("cost_unknown_qty", sa.Numeric(20, 4), nullable=False, server_default="0"),
        sa.Column("reduced_qty", sa.Numeric(20, 4), nullable=False, server_default="0"),
        sa.Column("close_filled", sa.Numeric(20, 4), nullable=False, server_default="0"),
        sa.Column("open_filled", sa.Numeric(20, 4), nullable=False, server_default="0"),
        sa.Column("cost_basis_source", sa.String(length=16), nullable=True),
        sa.Column("cost_basis_price", sa.Numeric(20, 8), nullable=True),
        sa.Column("event_ts", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_ts", sa.DateTime(timezone=True), nullable=True),
        sa.Column("target_exec_bar_ts", sa.DateTime(timezone=True), nullable=True),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["owner_id"], ["web_users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["account_id"], ["trade_accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("plan_id"),
        sa.CheckConstraint(f"status IN ({_sql_in(_PLAN_STATUSES)})", name="status"),
        sa.CheckConstraint(
            "trigger_source IN ('validated_event', 'manual', 'backtest')",
            name="trigger_source",
        ),
        sa.CheckConstraint(
            "ownership_kind IN ('STRATEGY', 'MANUAL', 'MIXED')",
            name="ownership_kind",
        ),
        sa.CheckConstraint("direction IN ('LONG', 'SHORT')", name="direction"),
        sa.CheckConstraint(
            "planned_qty >= 0 AND strategy_qty >= 0 AND manual_qty >= 0 "
            "AND external_qty >= 0 AND cost_unknown_qty >= 0 AND reduced_qty >= 0",
            name="quantities",
        ),
        sa.CheckConstraint("external_qty <= manual_qty", name="external_le_manual"),
        sa.CheckConstraint(
            "close_filled >= 0 AND close_filled <= planned_qty",
            name="close_filled",
        ),
        sa.CheckConstraint(
            "open_filled >= 0 AND open_filled + reduced_qty <= planned_qty",
            name="open_filled",
        ),
        sa.CheckConstraint("attempts >= 0", name="attempts"),
    )
    op.create_index("ix_roll_plans_owner_id", "roll_plans", ["owner_id"], unique=False)
    op.create_index("ix_roll_plans_account_id", "roll_plans", ["account_id"], unique=False)
    op.create_index("ix_roll_plans_status", "roll_plans", ["status"], unique=False)
    op.create_index(
        "uq_roll_plans_active",
        "roll_plans",
        ["account_id", "symbol", "old_contract", "new_contract"],
        unique=True,
        postgresql_where=sa.text("status NOT IN ('COMPLETED', 'MANUAL_REQUIRED', 'CANCELLED')"),
    )
    op.create_index(
        "ix_roll_plans_owner_status_detected",
        "roll_plans",
        ["owner_id", "status", sa.text("detected_at DESC")],
        unique=False,
    )

    op.create_table(
        "roll_legs",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("plan_id", sa.BigInteger(), nullable=False),
        sa.Column("leg_group", sa.String(length=16), nullable=False),
        sa.Column("leg_type", sa.String(length=24), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("contract", sa.String(length=32), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("quantity", sa.Numeric(20, 4), nullable=False),
        sa.Column("filled_qty", sa.Numeric(20, 4), nullable=False, server_default="0"),
        sa.Column("cost_basis_source", sa.String(length=16), nullable=True),
        sa.Column("cost_basis_price", sa.Numeric(20, 8), nullable=True),
        sa.Column("order_id", sa.String(length=64), nullable=True),
        sa.Column("protective_id", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="PENDING"),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["plan_id"], ["roll_plans.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("plan_id", "leg_group", "leg_type", "contract", "seq", name="uq_roll_legs_identity"),
        sa.CheckConstraint(f"leg_group IN ({_sql_in(_LEG_GROUPS)})", name="leg_group"),
        sa.CheckConstraint(f"leg_type IN ({_sql_in(_LEG_TYPES)})", name="leg_type"),
        sa.CheckConstraint(f"status IN ({_sql_in(_LEG_STATUSES)})", name="leg_status"),
        sa.CheckConstraint("direction IN ('LONG', 'SHORT')", name="leg_direction"),
        sa.CheckConstraint("quantity > 0", name="leg_quantity"),
        sa.CheckConstraint("filled_qty >= 0 AND filled_qty <= quantity", name="leg_filled"),
        sa.CheckConstraint("seq >= 0", name="leg_seq"),
        sa.CheckConstraint("attempts >= 0", name="leg_attempts"),
    )
    op.create_index("ix_roll_legs_plan_id", "roll_legs", ["plan_id"], unique=False)

    op.add_column("protective_orders", sa.Column("roll_plan_id", sa.String(length=32), nullable=True))
    op.add_column(
        "protective_orders",
        sa.Column("roll_source_protective_id", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_protective_orders_roll_plan_id",
        "protective_orders",
        ["roll_plan_id"],
        unique=False,
    )

    op.add_column(
        "strategy_position_ownership",
        sa.Column("rolling_plan_id", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "strategy_position_ownership",
        sa.Column(
            "closed_for_roll_qty",
            sa.Numeric(20, 4),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "ck_strategy_ownership_closed_for_roll_qty",
        "strategy_position_ownership",
        "closed_for_roll_qty >= 0 AND closed_for_roll_qty <= opened_qty",
    )
    op.create_index(
        "ix_strategy_position_ownership_rolling_plan_id",
        "strategy_position_ownership",
        ["rolling_plan_id"],
        unique=False,
    )


def downgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT count(*) FROM roll_plans")).scalar_one()
    if int(rows or 0) > 0:
        raise RuntimeError("roll_plans 存在数据，拒绝降级：换月计划是唯一账本证据（F-108）")
    rows = bind.execute(
        sa.text("SELECT count(*) FROM strategy_position_ownership WHERE rolling_plan_id IS NOT NULL")
    ).scalar_one()
    if int(rows or 0) > 0:
        raise RuntimeError("strategy_position_ownership 存在 rolling_plan_id，拒绝降级")

    op.drop_index("ix_strategy_position_ownership_rolling_plan_id", table_name="strategy_position_ownership")
    op.drop_constraint(
        "ck_strategy_ownership_closed_for_roll_qty",
        "strategy_position_ownership",
        type_="check",
    )
    op.drop_column("strategy_position_ownership", "closed_for_roll_qty")
    op.drop_column("strategy_position_ownership", "rolling_plan_id")

    op.drop_index("ix_protective_orders_roll_plan_id", table_name="protective_orders")
    op.drop_column("protective_orders", "roll_source_protective_id")
    op.drop_column("protective_orders", "roll_plan_id")

    op.drop_table("roll_legs")
    op.drop_table("roll_plans")
