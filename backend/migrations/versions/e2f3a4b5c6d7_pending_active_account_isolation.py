"""F-82 A1-6c：PENDING 活动唯一索引加入账号隔离

Revision ID: e2f3a4b5c6d7
Revises: d1e2f3a4b5c6
Create Date: 2026-11-07

背景：6b 的 ``uq_pending_active`` 只含 (instance_id, symbol, contract,
direction)，同向唯一性跨账号生效——A 账号在途的 EXECUTING 会把 B 账号的
同向新意图挡掉（``on_conflict_do_nothing`` 静默丢单）。6c 要求账号隔离
（INV-82-15）：把 ``COALESCE(account_id, -1)`` 纳入唯一键。

NULL 语义：SHADOW 的 ``account_id`` 为 NULL，直接放进唯一索引会因 NULL
互不相等而失效，故用 ``COALESCE(..., -1)`` 归一（trade_accounts.id 恒正）。

downgrade 前检查「同实例同品种同合约同方向存在跨账号活动记录」；
有则 fail-closed 中止（必须先处理跨账号意图，不静默合并）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2f3a4b5c6d7"
down_revision: str | None = "d1e2f3a4b5c6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("uq_pending_active", table_name="strategy_pending_signals")
    op.execute(
        """
        CREATE UNIQUE INDEX uq_pending_active
        ON strategy_pending_signals
            (instance_id, symbol, contract, direction, COALESCE(account_id, -1))
        WHERE status IN ('PENDING', 'EXECUTING')
        """
    )


def downgrade() -> None:
    # fail-closed：跨账号同向活动记录回滚后必然违反旧唯一索引，先中止。
    op.execute(
        """
        DO $$
        DECLARE dup_count bigint;
        BEGIN
            SELECT count(*) INTO dup_count
            FROM (
                SELECT 1
                FROM strategy_pending_signals
                WHERE status IN ('PENDING', 'EXECUTING')
                GROUP BY instance_id, symbol, contract, direction
                HAVING count(*) > 1
            ) AS duplicated;
            IF dup_count > 0 THEN
                RAISE EXCEPTION
                    '无法回滚 e2f3a4b5c6d7：存在 % 组跨账号同向活动 PENDING，请先处理', dup_count;
            END IF;
        END $$;
        """
    )
    op.drop_index("uq_pending_active", table_name="strategy_pending_signals")
    op.create_index(
        "uq_pending_active",
        "strategy_pending_signals",
        ["instance_id", "symbol", "contract", "direction"],
        unique=True,
        postgresql_where=sa.text("status IN ('PENDING', 'EXECUTING')"),
    )
