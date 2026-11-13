"""P2-10：DailyPnl/Settlement 历史 NULL 账号行补部分唯一索引

Revision ID: d2e3f4a5b6c7
Revises: b9c0d1e2f3a4
Create Date: 2026-11-13

背景：
- Wave 2-A 把唯一键改为 ``(account_id, instance_id, date)`` /
  ``(account_id, date, source)``，但 PostgreSQL 的唯一约束不约束 NULL：
  历史 ``account_id IS NULL`` 行仍可在并发下重复写入同一业务键。
- 本迁移为 NULL 账号行补部分唯一索引：
  - ``daily_pnl (instance_id, date) WHERE account_id IS NULL``
  - ``settlements (date, source) WHERE account_id IS NULL``

历史 NULL 行处理（不删账本）：
- 创建索引前先检查重复 NULL 组。若已存在重复，直接 fail-closed 并给出
  表名/键/计数/ID 范围；绝不自动删除、合并或猜测归属。
- 需要人工确认重复行后再决定业务处置（保留哪行/如何归属），然后重跑迁移。
- 无重复时写入一条 audit_log 记录本次检查与索引创建（计数可复核）。

downgrade：仅删除这两个部分唯一索引并写审计；不触碰任何行，完全可逆。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2e3f4a5b6c7"
down_revision: str | None = "b9c0d1e2f3a4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DAILY_INDEX = "uq_daily_pnl_instance_date_null_account"
_SETTLEMENT_INDEX = "uq_settlements_date_source_null_account"
_UPGRADE_ACTION = "migration.null_account_partial_unique"
_DOWNGRADE_ACTION = "migration.null_account_partial_unique_downgrade"

_DUPLICATE_QUERIES: tuple[tuple[str, str, str], ...] = (
    (
        "daily_pnl",
        """
        SELECT instance_id, date, count(*) AS n, min(id) AS min_id, max(id) AS max_id
        FROM daily_pnl
        WHERE account_id IS NULL
        GROUP BY instance_id, date
        HAVING count(*) > 1
        ORDER BY n DESC, instance_id, date
        LIMIT 10
        """,
        "instance_id/date",
    ),
    (
        "settlements",
        """
        SELECT date, source, count(*) AS n, min(id) AS min_id, max(id) AS max_id
        FROM settlements
        WHERE account_id IS NULL
        GROUP BY date, source
        HAVING count(*) > 1
        ORDER BY n DESC, date, source
        LIMIT 10
        """,
        "date/source",
    ),
)


def _duplicate_rows(sql: str) -> list[dict[str, object]]:
    """返回重复 NULL 组的样本行（只读，不修改账本）。"""
    bind = op.get_bind()
    rows = bind.execute(sa.text(sql)).mappings().all()
    return [dict(row) for row in rows]


def _assert_no_duplicate_null_rows() -> None:
    """存在重复 NULL 账本行时 fail-closed，绝不自动删数据。"""
    problems: list[str] = []
    for table, sql, key_desc in _DUPLICATE_QUERIES:
        rows = _duplicate_rows(sql)
        if rows:
            sample = "; ".join(
                f"{key_desc} 组 n={row['n']} id={row['min_id']}..{row['max_id']}"
                for row in rows
            )
            problems.append(f"{table}: {len(rows)} 组重复（{sample}）")
    if problems:
        raise RuntimeError(
            "P2-10 迁移中止：历史 NULL account_id 账本行存在重复，"
            "不自动删除/合并任何行；请人工确认归属后重跑。"
            + " | ".join(problems)
        )


def _write_audit(action: str, detail: str) -> None:
    op.execute(
        f"""
        INSERT INTO audit_log (action, actor, detail, created_at)
        VALUES ('{action}', 'migration',
                jsonb_build_object('migration', '{revision}', 'detail', '{detail}'),
                now())
        """
    )


def upgrade() -> None:
    _assert_no_duplicate_null_rows()
    op.create_index(
        _DAILY_INDEX,
        "daily_pnl",
        ["instance_id", "date"],
        unique=True,
        postgresql_where=sa.text("account_id IS NULL"),
    )
    op.create_index(
        _SETTLEMENT_INDEX,
        "settlements",
        ["date", "source"],
        unique=True,
        postgresql_where=sa.text("account_id IS NULL"),
    )
    _write_audit(
        _UPGRADE_ACTION,
        f"created {_DAILY_INDEX},{_SETTLEMENT_INDEX} after duplicate NULL check passed",
    )


def downgrade() -> None:
    op.drop_index(_SETTLEMENT_INDEX, table_name="settlements")
    op.drop_index(_DAILY_INDEX, table_name="daily_pnl")
    _write_audit(
        _DOWNGRADE_ACTION,
        f"dropped {_DAILY_INDEX},{_SETTLEMENT_INDEX}; no rows changed",
    )
