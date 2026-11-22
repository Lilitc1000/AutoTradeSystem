"""CTP-D：``protective_orders`` 增加触发行情来源与报价时间。

Revision ID: c2d3e4f5a6b7
Revises: a1b2c3d4e5f7
Create Date: 2026-11-22

背景（``docs/features/system-trading.md``「CTP bar / 策略选源 / 保护单回退」、
``docs/features/inventory.md`` §8.8）：保护单在 CTP MD 健康时
用 CTP tick 触发；MD 不健康但 TQ 快照 ≤5s 且同合约时允许 reduce-only 回退。
触发成功必须留下「用的是哪一路行情、报价时间是多少」的审计证据。

降级纪律（F-108）：触发来源是回退决策证据，删除前若存在非 NULL 行则
fail-closed 拒绝降级，不做静默丢弃。

可重入：``Base.metadata.create_all`` 或历史手工变更可能已建出列/约束，而
``alembic_version`` 仍停在上一版本；本迁移按「是否已存在」条件 ADD/DROP。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection

revision: str = "c2d3e4f5a6b7"
down_revision: str | None = "a1b2c3d4e5f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "protective_orders"
_SOURCE_COLUMN = "trigger_quote_source"
_TS_COLUMN = "trigger_quote_ts"
_CONSTRAINT = "ck_protective_orders_trigger_quote_source"


def _column_exists(bind: Connection, column: str) -> bool:
    result = bind.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = :table AND column_name = :column"
        ),
        {"table": _TABLE, "column": column},
    ).scalar()
    return bool(result)


def _constraint_exists(bind: Connection) -> bool:
    result = bind.execute(
        sa.text(
            "SELECT 1 FROM pg_constraint "
            "WHERE conrelid = CAST(:table AS regclass) "
            "AND contype = 'c' AND conname LIKE :name"
        ),
        {"table": _TABLE, "name": f"%{_SOURCE_COLUMN}%"},
    ).scalar()
    return bool(result)


def upgrade() -> None:
    bind = op.get_bind()
    if not _column_exists(bind, _SOURCE_COLUMN):
        op.add_column(
            _TABLE, sa.Column(_SOURCE_COLUMN, sa.String(length=16), nullable=True)
        )
    if not _column_exists(bind, _TS_COLUMN):
        op.add_column(
            _TABLE,
            sa.Column(_TS_COLUMN, sa.DateTime(timezone=True), nullable=True),
        )
    if not _constraint_exists(bind):
        op.create_check_constraint(
            _CONSTRAINT,
            _TABLE,
            "trigger_quote_source IS NULL OR "
            "trigger_quote_source IN ('ctp', 'tq_fallback')",
        )


def downgrade() -> None:
    bind = op.get_bind()
    if not _column_exists(bind, _SOURCE_COLUMN):
        if _constraint_exists(bind):
            op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
        return
    rows = bind.execute(
        sa.text(
            f"SELECT count(*) FROM {_TABLE} WHERE {_SOURCE_COLUMN} IS NOT NULL"
        )
    ).scalar_one()
    if int(rows or 0) > 0:
        raise RuntimeError(
            "c2d3e4f5a6b7 downgrade 拒绝：protective_orders 存在带触发行情来源的行 "
            f"（{rows} 行），删除列会丢失 CTP/TQ 回退证据；请先备份/迁移数据"
        )
    if _constraint_exists(bind):
        op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.drop_column(_TABLE, _SOURCE_COLUMN)
    if _column_exists(bind, _TS_COLUMN):
        op.drop_column(_TABLE, _TS_COLUMN)
