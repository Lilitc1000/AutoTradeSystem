"""B-016：策略实例绑定交易账号与环境快照

Revision ID: b016a2b3c4d5
Revises: b015c1d2e3f4
Create Date: 2026-11-08

背景（docs/features/wave-a1-high-risk-design.md §2B）：
用户实例不再选择 SHADOW/SIM/LIVE，而是在 ``start_instance`` 时绑定该 owner
当前激活的交易账号，由账号 ``effective_environment`` 决定仿真/实盘。

- ``account_id``：启动绑定点唯一写入，停止后保留“最后绑定账号”；FK
  ``ON DELETE SET NULL``，历史实例不回填（无法可靠推断启动时账号）。
- ``execution_environment``：启动时快照（SIM/LIVE），仅供展示/审计/巡检初筛；
  出口与配额每次按绑定账号实时重算，不信任快照。
- ``bound_at``：最近一次绑定时间。
- ``mode`` 保留 NOT NULL 作为 legacy 占位，新实例写 SIM，不参与任何判定。

downgrade 采用 fail-closed（backend.md 改造纪律 / F-108）：存在非 NULL 的
``account_id`` 或 ``execution_environment`` 时中止降级并列出明细；必须先由
人工确认并停用实例、清理绑定后才允许删除列，避免静默丢失实例归属。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b016a2b3c4d5"
down_revision: str | None = "b015c1d2e3f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "strategy_instances",
        sa.Column("account_id", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_strategy_instances_account_id",
        "strategy_instances",
        "trade_accounts",
        ["account_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_strategy_instances_account_id",
        "strategy_instances",
        ["account_id"],
    )
    op.add_column(
        "strategy_instances",
        sa.Column("execution_environment", sa.String(length=8), nullable=True),
    )
    op.create_check_constraint(
        "ck_strategy_instances_exec_env",
        "strategy_instances",
        "execution_environment IN ('SIM','LIVE')",
    )
    op.add_column(
        "strategy_instances",
        sa.Column("bound_at", sa.DateTime(timezone=True), nullable=True),
    )
    # 不回填 account_id/execution_environment：历史实例无法可靠推断启动时账号。
    # 首次启动由 start_instance 重新绑定当前 active 账号并写环境快照。


def downgrade() -> None:
    # 有绑定数据时不得静默删除列：实例归属是账本风险信息，必须人工确认。
    op.execute(
        """
        DO $$
        DECLARE bound_count bigint;
        DECLARE bound_rows text;
        BEGIN
            SELECT count(*) INTO bound_count
            FROM strategy_instances
            WHERE account_id IS NOT NULL
               OR execution_environment IS NOT NULL;
            IF bound_count > 0 THEN
                SELECT string_agg(
                           instance_id || ':' || coalesce(account_id::text, '-')
                           || ':' || coalesce(execution_environment, '-'),
                           ', ' ORDER BY instance_id
                       )
                INTO bound_rows
                FROM (
                    SELECT instance_id, account_id, execution_environment
                    FROM strategy_instances
                    WHERE account_id IS NOT NULL
                       OR execution_environment IS NOT NULL
                    ORDER BY instance_id
                    LIMIT 20
                ) AS bound;
                RAISE EXCEPTION
                    '无法回滚 b016a2b3c4d5：存在 % 行实例账号绑定（%），请先停止并确认实例归属后再降级',
                    bound_count, bound_rows;
            END IF;
        END $$;
        """
    )
    op.drop_column("strategy_instances", "bound_at")
    op.drop_constraint(
        "ck_strategy_instances_exec_env", "strategy_instances", type_="check"
    )
    op.drop_column("strategy_instances", "execution_environment")
    op.drop_index("ix_strategy_instances_account_id", table_name="strategy_instances")
    op.drop_constraint(
        "fk_strategy_instances_account_id", "strategy_instances", type_="foreignkey"
    )
    op.drop_column("strategy_instances", "account_id")
