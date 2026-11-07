"""F-82 A1-6b：PENDING 信号表 + 品种级跳空阈值

Revision ID: d1e2f3a4b5c6
Revises: c4d5e6f7a8b9
Create Date: 2026-11-07

设计 §1A.4 / D-82-12：
- 新表 ``strategy_pending_signals``：final 后不可交易信号的唯一真相；
  ``signal_id`` 唯一 + 部分唯一索引 ``uq_pending_active``（同实例同品种
  同合约同方向至多一个活动意图）。
- ``instruments.gap_limits`` JSONB：品种级跳空阈值，为空回退策略参数/全局默认。

无数据回填、不改既有列。downgrade 删除表前若仍有 PENDING/EXECUTING
记录则 fail-closed 中止（须先导出/处理，见设计 §1A.10 与 F-108 纪律）；
终态历史行删除前写 audit_log 计数留痕。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d1e2f3a4b5c6"
down_revision: str | None = "c4d5e6f7a8b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "instruments",
        sa.Column("gap_limits", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )

    op.create_table(
        "strategy_pending_signals",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("pending_id", sa.String(length=64), nullable=False),
        sa.Column("instance_id", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("strategy_version_pk", sa.Integer(), nullable=True),
        sa.Column("signal_id", sa.String(length=32), nullable=False),
        sa.Column("signal_reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("contract", sa.String(length=32), nullable=False),
        sa.Column("interval_minutes", sa.Integer(), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("intent_hint", sa.String(length=16), nullable=False, server_default="UNKNOWN"),
        sa.Column("signal_ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("signal_bar_close", sa.Numeric(20, 8), nullable=False),
        sa.Column("atr14_at_signal", sa.Numeric(20, 8), nullable=True),
        sa.Column("gap_atr_mult", sa.Numeric(12, 8), nullable=False),
        sa.Column("gap_pct", sa.Numeric(12, 8), nullable=False),
        sa.Column("stop_loss", sa.Numeric(20, 8), nullable=True),
        sa.Column("take_profit", sa.Numeric(20, 8), nullable=True),
        sa.Column("trailing_mode", sa.String(length=16), nullable=True),
        sa.Column("trail_distance", sa.Numeric(20, 8), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="PENDING"),
        sa.Column("first_price", sa.Numeric(20, 8), nullable=True),
        sa.Column("gap_abs", sa.Numeric(20, 8), nullable=True),
        sa.Column("gap_ratio", sa.Numeric(20, 8), nullable=True),
        sa.Column("gap_mode", sa.String(length=8), nullable=True),
        sa.Column("order_ids", sa.Text(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("risk_rule", sa.String(length=32), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")
        ),
        sa.CheckConstraint("interval_minutes > 0", name="ck_pending_interval_minutes"),
        sa.CheckConstraint("gap_atr_mult > 0", name="ck_pending_gap_atr_mult"),
        sa.CheckConstraint("gap_pct > 0", name="ck_pending_gap_pct"),
        sa.ForeignKeyConstraint(["owner_id"], ["web_users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["account_id"], ["trade_accounts.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["strategy_version_pk"], ["strategy_versions.id"], ondelete="SET NULL"
        ),
        sa.UniqueConstraint("pending_id"),
        sa.UniqueConstraint("signal_id"),
    )
    op.create_index(
        "ix_pending_instance_status",
        "strategy_pending_signals",
        ["instance_id", "status"],
    )
    op.create_index(
        "ix_strategy_pending_signals_instance_id",
        "strategy_pending_signals",
        ["instance_id"],
    )
    op.create_index(
        "ix_strategy_pending_signals_status", "strategy_pending_signals", ["status"]
    )
    op.create_index(
        "uq_pending_active",
        "strategy_pending_signals",
        ["instance_id", "symbol", "contract", "direction"],
        unique=True,
        postgresql_where=sa.text("status IN ('PENDING', 'EXECUTING')"),
    )
    op.create_index(
        "ix_pending_expires",
        "strategy_pending_signals",
        ["expires_at"],
        postgresql_where=sa.text("status = 'PENDING'"),
    )


def downgrade() -> None:
    # fail-closed：活动意图尚未导出/处理时绝不删表（设计 §1A.10 / F-108）。
    op.execute(
        """
        DO $$
        DECLARE active_count bigint;
        BEGIN
            SELECT count(*) INTO active_count
            FROM strategy_pending_signals
            WHERE status IN ('PENDING', 'EXECUTING');
            IF active_count > 0 THEN
                RAISE EXCEPTION
                    '无法回滚 d1e2f3a4b5c6：仍有 % 条 PENDING/EXECUTING 记录，请先导出/处理', active_count;
            END IF;
        END $$;
        """
    )
    # 终态历史行删除前留审计计数（不删除真实账本以外的运行数据，只做迁移留痕）。
    op.execute(
        """
        INSERT INTO audit_log (action, actor, detail, created_at)
        SELECT 'migration.strategy_pending_signals_dropped', 'migration',
               jsonb_build_object(
                   'table', 'strategy_pending_signals',
                   'total_rows', count(*),
                   'pending_rows', count(*) FILTER (WHERE status = 'PENDING'),
                   'executing_rows', count(*) FILTER (WHERE status = 'EXECUTING')
               ),
               now()
        FROM strategy_pending_signals
        HAVING count(*) > 0
        """
    )
    op.drop_index("ix_pending_expires", table_name="strategy_pending_signals")
    op.drop_index("uq_pending_active", table_name="strategy_pending_signals")
    op.drop_index(
        "ix_strategy_pending_signals_status", table_name="strategy_pending_signals"
    )
    op.drop_index(
        "ix_strategy_pending_signals_instance_id",
        table_name="strategy_pending_signals",
    )
    op.drop_index("ix_pending_instance_status", table_name="strategy_pending_signals")
    op.drop_table("strategy_pending_signals")
    op.drop_column("instruments", "gap_limits")
