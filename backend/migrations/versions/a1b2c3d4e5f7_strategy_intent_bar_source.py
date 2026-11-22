"""CTP-C：``strategy_order_intents`` 增加 bar 来源 ``bar_source``。

Revision ID: a1b2c3d4e5f7
Revises: f4a5b6c7d8e9
Create Date: 2026-11-22

背景（``docs/features/system-trading.md``「CTP bar / 策略选源 / 保护单回退」、
``docs/features/inventory.md`` §8.8）：LIVE 策略按本账号
CTP final 优先、缺失时经宽限回退 TQ；每次评估所用 bar 的来源必须随
OrderIntent 落库，才能复核「这笔开仓用的是 CTP 还是 TQ 回退」。
可空只兼容 migration 前历史行与回测；LIVE 活动 OPEN 由运行期保证有值。

降级纪律（F-108）：bar 来源是回退决策的审计证据，删除前若存在非 NULL
行则 fail-closed 拒绝降级，不做静默丢弃。

可重入：``Base.metadata.create_all`` 或历史手工变更可能已建出列/约束，而
``alembic_version`` 仍停在上一版本；本迁移按「是否已存在」条件 ADD/DROP，
不在迁移里做「先删再建」的重置（测试库/生产库混用状态均可升级）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection

revision: str = "a1b2c3d4e5f7"
down_revision: str | None = "f4a5b6c7d8e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "strategy_order_intents"
_COLUMN = "bar_source"
_CONSTRAINT = "ck_strategy_intents_bar_source"


def _column_exists(bind: Connection) -> bool:
    result = bind.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = :table AND column_name = :column"
        ),
        {"table": _TABLE, "column": _COLUMN},
    ).scalar()
    return bool(result)


def _constraint_exists(bind: Connection) -> bool:
    result = bind.execute(
        sa.text(
            # Alembic 命名约定会给 CHECK 约束加 ``ck_<table>_`` 前缀；
            # 这里按约束定义关键字匹配，兼容 create_all/手工建表的实际名。
            "SELECT 1 FROM pg_constraint "
            "WHERE conrelid = CAST(:table AS regclass) "
            "AND contype = 'c' AND conname LIKE :name"
        ),
        {"table": _TABLE, "name": f"%{_COLUMN}%"},
    ).scalar()
    return bool(result)


def upgrade() -> None:
    bind = op.get_bind()
    if not _column_exists(bind):
        op.add_column(
            _TABLE, sa.Column(_COLUMN, sa.String(length=16), nullable=True)
        )
    if not _constraint_exists(bind):
        op.create_check_constraint(
            _CONSTRAINT,
            _TABLE,
            "bar_source IS NULL OR bar_source IN ('ctp', 'tq', 'tq_fallback')",
        )


def downgrade() -> None:
    bind = op.get_bind()
    if not _column_exists(bind):
        if _constraint_exists(bind):
            op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
        return
    rows = bind.execute(
        sa.text(
            "SELECT count(*) FROM strategy_order_intents WHERE bar_source IS NOT NULL"
        )
    ).scalar_one()
    if int(rows or 0) > 0:
        raise RuntimeError(
            "a1b2c3d4e5f7 downgrade 拒绝：strategy_order_intents 存在带 bar 来源的 intent "
            f"（{rows} 行），删除列会丢失 CTP/TQ 回退证据；请先备份/迁移数据"
        )
    if _constraint_exists(bind):
        op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.drop_column(_TABLE, _COLUMN)
