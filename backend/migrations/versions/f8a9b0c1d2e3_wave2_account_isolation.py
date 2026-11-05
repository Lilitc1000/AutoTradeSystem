"""Wave 2-A：Trade/DailyPnl/Settlement 按账号隔离

Revision ID: f8a9b0c1d2e3
Revises: e7f8a9b0c1d2
Create Date: 2026-11-04

- trades 增加 account_id（从 orders.account_id 回填）；唯一键由全局
  trade_id 改为 (account_id, trade_id)——CTP TradeID 只在账户会话内唯一。
- daily_pnl 增加 account_id（实例历史订单唯一非空账号可回填；歧义/无账号
  保留 NULL 并写 audit_log）；唯一键改为 (account_id, instance_id, date)。
- settlements 增加 account_id（source=ctp:<id>/ctp:<user_id> 可解析回填；
  手工来源保留 NULL）；唯一键改为 (account_id, date, source)。

历史 NULL 行显式保留，不删除、不猜测归属；迁移结束后在 audit_log 写入
未归属行计数，供验收/运维核对。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f8a9b0c1d2e3"
down_revision: str | None = "e7f8a9b0c1d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _record_unresolved(table: str, reason: str) -> None:
    op.execute(
        f"""
        INSERT INTO audit_log (action, actor, detail, created_at)
        SELECT 'migration.wave2_account_unresolved', 'migration',
               jsonb_build_object(
                   'table', '{table}',
                   'reason', '{reason}',
                   'count', count(*),
                   'min_id', min(id),
                   'max_id', max(id)
               ),
               now()
        FROM {table}
        WHERE account_id IS NULL
        HAVING count(*) > 0
        """
    )


def upgrade() -> None:
    # ---------------------------------------------------------------- trades
    op.add_column("trades", sa.Column("account_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_trades_account_id_trade_accounts",
        "trades",
        "trade_accounts",
        ["account_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_trades_account_id", "trades", ["account_id"])
    op.execute(
        """
        UPDATE trades t
        SET account_id = o.account_id
        FROM orders o
        WHERE t.order_pk = o.id
          AND t.account_id IS NULL
          AND o.account_id IS NOT NULL
        """
    )
    op.drop_constraint("uq_trades_trade_id", "trades", type_="unique")
    op.create_unique_constraint(
        "uq_trades_account_trade_id", "trades", ["account_id", "trade_id"]
    )
    _record_unresolved("trades", "order_account_null_or_trade_unlinked")

    # ---------------------------------------------------------------- daily_pnl
    op.add_column("daily_pnl", sa.Column("account_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_daily_pnl_account_id_trade_accounts",
        "daily_pnl",
        "trade_accounts",
        ["account_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_daily_pnl_account_id", "daily_pnl", ["account_id"])
    # 仅当实例的全部历史订单只对应一个非空账号时才回填；多账号/无订单保持 NULL。
    op.execute(
        """
        UPDATE daily_pnl d
        SET account_id = x.account_id
        FROM (
            SELECT instance_id, min(account_id) AS account_id
            FROM orders
            WHERE account_id IS NOT NULL
            GROUP BY instance_id
            HAVING count(DISTINCT account_id) = 1
        ) x
        WHERE d.instance_id = x.instance_id
          AND d.account_id IS NULL
        """
    )
    op.drop_constraint("uq_daily_pnl_instance_date", "daily_pnl", type_="unique")
    op.create_unique_constraint(
        "uq_daily_pnl_account_instance_date",
        "daily_pnl",
        ["account_id", "instance_id", "date"],
    )
    _record_unresolved("daily_pnl", "instance_account_ambiguous_or_unknown")

    # ---------------------------------------------------------------- settlements
    op.add_column("settlements", sa.Column("account_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_settlements_account_id_trade_accounts",
        "settlements",
        "trade_accounts",
        ["account_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_settlements_account_id", "settlements", ["account_id"])
    # ctp:<account_id> 直接命中；再按 ctp:<user_id> 且 user_id 唯一时回填。
    op.execute(
        """
        UPDATE settlements s
        SET account_id = substring(s.source from '^ctp:([0-9]+)$')::bigint
        WHERE s.account_id IS NULL
          AND s.source ~ '^ctp:[0-9]+$'
          AND EXISTS (
              SELECT 1 FROM trade_accounts ta
              WHERE ta.id = substring(s.source from '^ctp:([0-9]+)$')::bigint
          )
        """
    )
    op.execute(
        """
        UPDATE settlements s
        SET account_id = ta.id
        FROM trade_accounts ta
        WHERE s.account_id IS NULL
          AND s.source ~ '^ctp:.+$'
          AND ta.user_id = substring(s.source from '^ctp:(.+)$')
          AND (
              SELECT count(*) FROM trade_accounts t2
              WHERE t2.user_id = ta.user_id
          ) = 1
        """
    )
    op.drop_constraint("uq_settlements_date_source", "settlements", type_="unique")
    op.create_unique_constraint(
        "uq_settlements_account_date_source",
        "settlements",
        ["account_id", "date", "source"],
    )
    _record_unresolved("settlements", "manual_source_or_account_unresolved")


def downgrade() -> None:
    # 回滚前检查：新唯一键允许多账号同 trade_id/date+source/instance+date 的行，
    # 旧全局唯一键会冲突。这里显式失败，绝不静默删除/合并历史账本。
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT trade_id FROM trades
                WHERE trade_id IS NOT NULL
                GROUP BY trade_id HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION '无法降级：存在跨账号相同 trade_id 的成交行（不删除账本）';
            END IF;
            IF EXISTS (
                SELECT 1 FROM daily_pnl
                GROUP BY instance_id, date HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION '无法降级：存在同实例同日期的多账号 daily_pnl 行';
            END IF;
            IF EXISTS (
                SELECT 1 FROM settlements
                GROUP BY date, source HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION '无法降级：存在同日期同来源的多账号 settlements 行';
            END IF;
        END $$;
        """
    )
    op.drop_constraint("uq_trades_account_trade_id", "trades", type_="unique")
    op.drop_constraint("uq_daily_pnl_account_instance_date", "daily_pnl", type_="unique")
    op.drop_constraint(
        "uq_settlements_account_date_source", "settlements", type_="unique"
    )
    op.create_unique_constraint("uq_trades_trade_id", "trades", ["trade_id"])
    op.create_unique_constraint(
        "uq_daily_pnl_instance_date", "daily_pnl", ["instance_id", "date"]
    )
    op.create_unique_constraint(
        "uq_settlements_date_source", "settlements", ["date", "source"]
    )
    op.drop_index("ix_settlements_account_id", table_name="settlements")
    op.drop_constraint(
        "fk_settlements_account_id_trade_accounts", "settlements", type_="foreignkey"
    )
    op.drop_column("settlements", "account_id")
    op.drop_index("ix_daily_pnl_account_id", table_name="daily_pnl")
    op.drop_constraint(
        "fk_daily_pnl_account_id_trade_accounts", "daily_pnl", type_="foreignkey"
    )
    op.drop_column("daily_pnl", "account_id")
    op.drop_index("ix_trades_account_id", table_name="trades")
    op.drop_constraint(
        "fk_trades_account_id_trade_accounts", "trades", type_="foreignkey"
    )
    op.drop_column("trades", "account_id")
