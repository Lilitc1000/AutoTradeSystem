"""backtest_trades 增加逐笔成本明细（Wave RC-C2）

Revision ID: f4a5b6c7d8e9
Revises: a9b8c7d6e5f4
Create Date: 2026-11-21

只加列、不改旧数据（设计 §7）：
- ``slippage_cost``：逐笔滑点成本，MONEY 可空；旧任务/未记录为 NULL。
- ``fee_detail``：手续费构成 JSONB（模式/交易所标准/每手加收/今昨桶/最低费触发），
  旧任务/未记录为 NULL。不写 ``trades.commission``（实盘成交回报字段），
  不填 0 冒充缺失值。

降级：删除两列（列不存在时跳过）；旧任务无需回写。

可重入：``Base.metadata.create_all`` 或历史手工变更可能已建出列，而
``alembic_version`` 仍停在上一版本；本迁移按列是否存在条件 ADD/DROP，
不在迁移里做「先删列再重建」的重置（测试库/生产库混用状态均可升级）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection

revision: str = "f4a5b6c7d8e9"
down_revision: str | None = "a9b8c7d6e5f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "backtest_trades"
_COLUMN_NAMES = ("slippage_cost", "fee_detail")


def _column_types() -> dict[str, sa.types.TypeEngine[object]]:
    """每列独立构造，避免 Column 对象在多次 upgrade/downgrade 间复用。"""
    return {
        "slippage_cost": sa.Numeric(20, 8),
        "fee_detail": postgresql.JSONB(astext_type=sa.Text()),
    }


def _column_exists(bind: Connection, column_name: str) -> bool:
    """按当前 schema 检查列是否存在（覆盖 create_all 已建列的混用状态）。"""
    result = bind.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = :table AND column_name = :column"
        ),
        {"table": _TABLE, "column": column_name},
    ).scalar()
    return bool(result)


def upgrade() -> None:
    bind = op.get_bind()
    types = _column_types()
    for name in _COLUMN_NAMES:
        if not _column_exists(bind, name):
            op.add_column(_TABLE, sa.Column(name, types[name], nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    for name in reversed(_COLUMN_NAMES):
        if _column_exists(bind, name):
            op.drop_column(_TABLE, name)
