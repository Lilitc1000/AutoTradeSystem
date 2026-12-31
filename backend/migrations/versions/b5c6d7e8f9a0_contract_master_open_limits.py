"""合约主数据开仓限额列（open_*）及 TQ raw 回填。

Revision ID: b5c6d7e8f9a0
Revises: a4b5c6d7e8f9
Create Date: 2026-12-31

- ``contract_masters`` 新增 TQ 开仓限额日参数列（可空 NUMERIC(20,4)）：
  ``open_limit`` / ``open_max_limit_order_volume`` /
  ``open_min_limit_order_volume`` / ``open_max_market_order_volume`` /
  ``open_min_market_order_volume``；
- 从既有行 ``raw->'TQ'`` 中安全回填（空串/NaN/非正数 → NULL），可重入；
- 不改既有 ``max_limit_order_volume``/``min_limit_order_volume`` 语义；
- downgrade 仅删除本迁移新增列，``raw`` 与既有列保持不动。
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "b5c6d7e8f9a0"
down_revision: str | None = "a4b5c6d7e8f9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "contract_masters"
_COLUMNS = (
    "open_limit",
    "open_max_limit_order_volume",
    "open_min_limit_order_volume",
    "open_max_market_order_volume",
    "open_min_market_order_volume",
)


def _table_exists(bind: sa.engine.Connection) -> bool:
    return bind.execute(sa.text("SELECT to_regclass(:name)"), {"name": f"public.{_TABLE}"}).scalar() is not None


def _positive_decimal(raw: Any) -> str | None:
    """TQ 原始值 → 正数 Numeric 文本；空/NULL/NaN/非正数/非法 → None。"""
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = Decimal(text)
    except (ArithmeticError, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    return str(value)


def upgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind):
        return
    for column in _COLUMNS:
        op.execute(sa.text(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS {column} NUMERIC(20, 4)"))
    # 仅回填仍为 NULL 的列，避免重放迁移覆盖已更新的 TQ 主数据；raw 保留不动。
    rows = bind.execute(sa.text(f"SELECT id, raw->'TQ' AS tq FROM {_TABLE} WHERE raw ? 'TQ'")).mappings().all()
    assignments = ", ".join(f"{column} = COALESCE({column}, CAST(:{column} AS NUMERIC))" for column in _COLUMNS)
    statement = sa.text(f"UPDATE {_TABLE} SET {assignments} WHERE id = :row_id")
    for row in rows:
        tq = row["tq"]
        if not isinstance(tq, dict):
            continue
        values = {column: _positive_decimal(tq.get(column)) for column in _COLUMNS}
        if all(value is None for value in values.values()):
            continue
        bind.execute(statement, {"row_id": row["id"], **values})


def downgrade() -> None:
    bind = op.get_bind()
    if not _table_exists(bind):
        return
    for column in reversed(_COLUMNS):
        op.execute(sa.text(f"ALTER TABLE {_TABLE} DROP COLUMN IF EXISTS {column}"))
