"""Wave 2-A 修复轮：account_id 为 NULL 的成交按 trade_id 唯一

Revision ID: c4d5e6f7a8b9
Revises: f8a9b0c1d2e3
Create Date: 2026-11-05

P1-1：``uq_trades_account_trade_id`` 为普通多列唯一键，PostgreSQL 对 NULL
不视为相等——``account_id IS NULL`` 的历史/兼容成交可重复写入相同 trade_id。
本迁移增加部分唯一索引：

    CREATE UNIQUE INDEX uq_trades_legacy_trade_id
    ON trades (trade_id)
    WHERE trade_id IS NOT NULL AND account_id IS NULL;

迁移前先检查是否已存在重复 NULL 账号行；存在则 fail-closed 中止（不删除、
不合并、不改写账本），要求人工核对后再升级。审计计数写入 audit_log。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4d5e6f7a8b9"
down_revision: str | None = "f8a9b0c1d2e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 记录待索引的 NULL 账号成交总量（验收/运维可核对）。
    op.execute(
        """
        INSERT INTO audit_log (action, actor, detail, created_at)
        SELECT 'migration.wave2_legacy_trade_unique', 'migration',
               jsonb_build_object(
                   'table', 'trades',
                   'null_account_rows', count(*),
                   'duplicate_trade_id_groups', (
                       SELECT count(*) FROM (
                           SELECT trade_id FROM trades
                           WHERE account_id IS NULL AND trade_id IS NOT NULL
                           GROUP BY trade_id HAVING count(*) > 1
                       ) dup
                   )
               ),
               now()
        FROM trades
        WHERE account_id IS NULL AND trade_id IS NOT NULL
        HAVING count(*) > 0
        """
    )
    # 若存在重复 NULL 账号 trade_id，唯一索引无法建立：显式中止，
    # 绝不自动删除/合并账本行。
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT trade_id FROM trades
                WHERE account_id IS NULL AND trade_id IS NOT NULL
                GROUP BY trade_id HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION
                    '无法创建 uq_trades_legacy_trade_id：存在重复的 NULL 账号 trade_id，需人工核对后修复';
            END IF;
        END $$;
        """
    )
    op.create_index(
        "uq_trades_legacy_trade_id",
        "trades",
        ["trade_id"],
        unique=True,
        postgresql_where=sa.text("trade_id IS NOT NULL AND account_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_trades_legacy_trade_id", table_name="trades")
