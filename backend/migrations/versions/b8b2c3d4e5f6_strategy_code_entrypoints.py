"""B8-A 补丁：幂等补齐 ``strategy_versions.code_entrypoints``。

Revision ID: b8b2c3d4e5f6
Revises: b8a1c2d3e4f5
Create Date: 2026-11-17

背景：``b8a1c2d3e4f5`` 已在部分环境被 stamp 为 head，但实际 DDL 未落库
（迁移中途失败或外部手工 stamp），``strategy_versions.code_entrypoints``
缺失，导致创建/读取策略时 ``UndefinedColumnError``。已应用的
``b8a1c2d3e4f5`` 保持不动，本迁移只补这一列。

幂等与降级纪律：
- upgrade：列已存在时整体 no-op（不修改列定义、不覆盖数据）；缺失才以
  ``JSONB NULL`` 补建。列已存在但类型/可空性不符时 fail-closed，不静默修。
- downgrade：no-op，**不删除列**——该列本就在 ``b8a1c2d3e4f5`` 的定义内，
  保留后 schema 与 b8a1 一致，数据原样保留；且 b8a1 的 downgrade 会无条件
  drop 该列，若此处先删会导致降级链断裂。没有不可重建数据的丢失风险（F-108）。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Row

revision: str = "b8b2c3d4e5f6"
down_revision: str | None = "b8a1c2d3e4f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "strategy_versions"
_COLUMN = "code_entrypoints"


def _column_row() -> Row[Any] | None:
    """返回目标列的元数据行（不存在时 None）；表缺失即视为迁移链异常。"""
    bind = op.get_bind()
    table_oid = bind.execute(
        sa.text("SELECT to_regclass(:name)"), {"name": f"public.{_TABLE}"}
    ).scalar()
    if table_oid is None:
        raise RuntimeError(f"无法执行 {revision}：{_TABLE} 表不存在，迁移链状态异常")
    return bind.execute(
        sa.text(
            """
            SELECT format_type(a.atttypid, a.atttypmod) AS column_type,
                   a.attnotnull AS not_null
            FROM pg_attribute AS a
            JOIN pg_class AS c ON c.oid = a.attrelid
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relname = :table
              AND a.attname = :column
              AND a.attnum > 0
              AND NOT a.attisdropped
            """
        ),
        {"table": _TABLE, "column": _COLUMN},
    ).first()


def upgrade() -> None:
    existing = _column_row()
    if existing is not None:
        if existing.column_type != "jsonb" or existing.not_null:
            raise RuntimeError(
                f"无法执行 {revision}：{_TABLE}.{_COLUMN} 已存在但类型/可空性不符"
                f"（type={existing.column_type}, not_null={existing.not_null}），拒绝静默修复"
            )
        # 已存在（正常 b8a1 环境或本迁移已执行）：不重复建列，也不改写他人列。
        return
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    # 不删列：该列属于 b8a1c2d3e4f5 的 schema 定义，保留后降级到 b8a1 仍然一致；
    # b8a1 的 downgrade 会自行 drop 该列，此处提前删除会破坏降级链。
    return
