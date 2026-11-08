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

downgrade（F-108）：删除 ``trades/daily_pnl/settlements.account_id`` 前先统计
非 NULL 行并写 audit；有数据时默认 fail-closed，只有显式设置
``ATS_ALLOW_ACCOUNT_SCOPE_DOWNGRADE=1`` 且 ``ATS_DOWNGRADE_BACKUP_CONFIRMED=1``
才继续删除，绝不静默删除/合并账本。被拒绝时 blocked 审计走独立连接提交，
迁移事务回滚后仍可追溯。
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from typing import TypedDict

import sqlalchemy as sa
from alembic import op

revision: str = "f8a9b0c1d2e3"
down_revision: str | None = "e7f8a9b0c1d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCOPE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("trades", "account_id"),
    ("daily_pnl", "account_id"),
    ("settlements", "account_id"),
)
_ALLOW_ENV = "ATS_ALLOW_ACCOUNT_SCOPE_DOWNGRADE"
_BACKUP_ENV = "ATS_DOWNGRADE_BACKUP_CONFIRMED"
_ACTOR_ENV = "ATS_DOWNGRADE_ACTOR"
_BLOCKED_ACTION = "migration.account_scope_downgrade_blocked"
_DOWNGRADE_ACTION = "migration.account_scope_downgrade"


class _ScopeCount(TypedDict):
    table: str
    column: str
    count: int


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


def _scope_counts() -> list[_ScopeCount]:
    """统计待删除账号归属列的非 NULL 行数（只读，不改数据）。"""
    bind = op.get_bind()
    counts: list[_ScopeCount] = []
    for table, column in _SCOPE_COLUMNS:
        count = bind.execute(
            sa.text(f"SELECT count(*) FROM {table} WHERE {column} IS NOT NULL")
        ).scalar_one()
        counts.append({"table": table, "column": column, "count": count})
    return counts


def _scope_auth() -> dict[str, bool]:
    return {
        "allow_env": os.getenv(_ALLOW_ENV) == "1",
        "backup_confirmed_env": os.getenv(_BACKUP_ENV) == "1",
    }


def _scope_actor() -> str:
    # audit_log.actor 是 varchar(64)，超长值截断，避免审计写入失败。
    return (os.getenv(_ACTOR_ENV) or "migration")[:64]


def _write_audit(action: str, detail: dict[str, object]) -> None:
    """在迁移事务内写审计（与降级动作同生共死）。"""
    op.get_bind().execute(
        sa.text(
            "INSERT INTO audit_log (action, actor, detail, created_at) "
            "VALUES (:action, :actor, CAST(:detail AS jsonb), now())"
        ),
        {
            "action": action,
            "actor": _scope_actor(),
            "detail": json.dumps(detail, ensure_ascii=False),
        },
    )


def _write_audit_committed(action: str, detail: dict[str, object]) -> None:
    """用独立连接提交审计：blocked 分支随后抛错回滚迁移事务，审计必须留痕。"""
    engine = getattr(op.get_bind(), "engine", None)
    if engine is None:  # offline 模式没有真实连接
        return
    with engine.connect() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO audit_log (action, actor, detail, created_at) "
                "VALUES (:action, :actor, CAST(:detail AS jsonb), now())"
            ),
            {
                "action": action,
                "actor": _scope_actor(),
                "detail": json.dumps(detail, ensure_ascii=False),
            },
        )
        connection.commit()


def _blocked_message(counts: list[_ScopeCount], total: int) -> str:
    detail = ", ".join(
        f"{row['table']}.{row['column']}={row['count']}" for row in counts
    )
    return (
        f"无法回滚 {revision}：仍有 {total} 行账号归属数据（{detail}），"
        "删除这些列会丢失账本归属，已中止且未删除任何行。"
        f"如已完成备份并确认，请显式设置 {_ALLOW_ENV}=1 与 {_BACKUP_ENV}=1 后重试。"
    )


def _guard_account_scope_downgrade() -> None:
    counts = _scope_counts()
    total = sum(int(row["count"]) for row in counts)
    auth = _scope_auth()
    detail: dict[str, object] = {
        "revision": revision,
        "tables": counts,
        "total_count": total,
        "auth": auth,
        "actor": _scope_actor(),
    }
    if total == 0:
        detail["reason"] = "no_account_scope_rows"
        _write_audit(_DOWNGRADE_ACTION, detail)
        return
    if not (auth["allow_env"] and auth["backup_confirmed_env"]):
        detail["reason"] = "blocked_missing_explicit_opt_in"
        _write_audit_committed(_BLOCKED_ACTION, detail)
        raise RuntimeError(_blocked_message(counts, total))
    detail["reason"] = "explicit_opt_in_with_backup_confirmed"
    _write_audit(_DOWNGRADE_ACTION, detail)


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
    # F-108：删除 account_id 前统计非 NULL 行；有数据默认 fail-closed，
    # 只有双开关 + 备份确认才允许继续（不删除/合并任何账本行）。
    _guard_account_scope_downgrade()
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
