"""B-02 P2：``strategy_order_intents`` 增加 resting LIMIT 持久化字段。

Revision ID: b1c2d3e4f5a6
Revises: a0b1c2d3e4f5
Create Date: 2026-12-19

P2 选择扩展现有意图表而不是另建 ``strategy_resting_orders``：ownership 占位、
活动唯一索引、outbox attach、重启收敛都围绕该表；新表需要双写并改所有拦截点。
旧行默认 ``order_kind='NEXT_OPEN'``，新增列均可空；``RESTING_LIMIT`` 行必须有
limit_price/ttl_bars/ttl_remaining/client_order_id 且 action='OPEN'。

降级纪律：存在 RESTING_LIMIT 或任何新增列非空数据时 fail-closed 拒绝降级，
避免静默丢失实盘挂单/撤单证据；空表可降级后再次 upgrade（可重入）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection

revision: str = "b1c2d3e4f5a6"
down_revision: str | None = "a0b1c2d3e4f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "strategy_order_intents"
_CLIENT_INDEX = "uq_strategy_intents_client_order_id"

_COLUMNS: tuple[tuple[str, sa.Column], ...] = (
    (
        "order_kind",
        sa.Column("order_kind", sa.String(length=16), nullable=False, server_default="NEXT_OPEN"),
    ),
    ("limit_price", sa.Column("limit_price", sa.Numeric(20, 8), nullable=True)),
    ("ttl_bars", sa.Column("ttl_bars", sa.Integer(), nullable=True)),
    ("ttl_remaining", sa.Column("ttl_remaining", sa.Integer(), nullable=True)),
    ("client_order_id", sa.Column("client_order_id", sa.String(length=32), nullable=True)),
    (
        "cancel_requested_at",
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
    ),
)

_CHECKS: tuple[tuple[str, str], ...] = (
    ("ck_strategy_intents_order_kind", "order_kind IN ('NEXT_OPEN', 'RESTING_LIMIT')"),
    ("ck_strategy_intents_limit_price", "limit_price IS NULL OR limit_price > 0"),
    (
        "ck_strategy_intents_ttl_bounds",
        "((ttl_bars IS NULL OR ttl_bars > 0) AND (ttl_remaining IS NULL OR ttl_remaining >= 0))",
    ),
    (
        "ck_strategy_intents_resting_fields",
        "order_kind = 'NEXT_OPEN' OR ("
        "action = 'OPEN' AND limit_price IS NOT NULL AND limit_price > 0 "
        "AND ttl_bars IS NOT NULL AND ttl_bars > 0 "
        "AND ttl_remaining IS NOT NULL AND ttl_remaining >= 0 "
        "AND client_order_id IS NOT NULL)",
    ),
)

_DATA_SQL = (
    "SELECT count(*) FROM strategy_order_intents WHERE "
    "order_kind <> 'NEXT_OPEN' OR limit_price IS NOT NULL OR ttl_bars IS NOT NULL "
    "OR ttl_remaining IS NOT NULL OR client_order_id IS NOT NULL OR cancel_requested_at IS NOT NULL"
)


def _column_exists(bind: Connection, name: str) -> bool:
    return bool(
        bind.execute(
            sa.text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = :table AND column_name = :column"
            ),
            {"table": _TABLE, "column": name},
        ).scalar()
    )


def _constraint_exists(bind: Connection, name: str) -> bool:
    return bool(
        bind.execute(
            sa.text(
                "SELECT 1 FROM pg_constraint WHERE conrelid = CAST(:table AS regclass) "
                "AND contype = 'c' AND conname = :name"
            ),
            {"table": _TABLE, "name": name},
        ).scalar()
    )


def _index_exists(bind: Connection, name: str) -> bool:
    return bool(
        bind.execute(
            sa.text(
                "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() "
                "AND tablename = :table AND indexname = :name"
            ),
            {"table": _TABLE, "name": name},
        ).scalar()
    )


def upgrade() -> None:
    bind = op.get_bind()
    for name, column in _COLUMNS:
        if not _column_exists(bind, name):
            op.add_column(_TABLE, column)
    for name, expression in _CHECKS:
        if not _constraint_exists(bind, name):
            op.create_check_constraint(name, _TABLE, expression)
    if not _index_exists(bind, _CLIENT_INDEX):
        op.create_index(
            _CLIENT_INDEX,
            _TABLE,
            ["instance_id", "client_order_id"],
            unique=True,
            postgresql_where=sa.text("client_order_id IS NOT NULL"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if _column_exists(bind, "order_kind"):
        rows = bind.execute(sa.text(_DATA_SQL)).scalar_one()
        if int(rows or 0) > 0:
            raise RuntimeError(
                "b1c2d3e4f5a6 downgrade 拒绝：strategy_order_intents 存在 resting LIMIT/新增字段数据 "
                f"（{rows} 行），删除列会丢失挂单生命周期证据；请先备份/迁移数据"
            )
    if _index_exists(bind, _CLIENT_INDEX):
        op.drop_index(_CLIENT_INDEX, table_name=_TABLE)
    for name, _expression in reversed(_CHECKS):
        if _constraint_exists(bind, name):
            op.drop_constraint(name, _TABLE, type_="check")
    for name, _column in reversed(_COLUMNS):
        if _column_exists(bind, name):
            op.drop_column(_TABLE, name)
