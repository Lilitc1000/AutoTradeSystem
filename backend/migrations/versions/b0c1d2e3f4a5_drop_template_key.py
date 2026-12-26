"""移除模板来源列与单副本唯一索引（模板特性下线）。

Revision ID: b0c1d2e3f4a5
Revises: f0a1b2c3d4e5
Create Date: 2026-12-26

- 删除部分唯一索引 ``uq_strategies_owner_template_key`` 与列
  ``strategies.source_template_key``。
- 既有默认策略/其它策略行保留，成为普通策略；不删除任何策略或版本；
  既有 seed 版本的 changelog ``默认模板副本`` 归一为 ``初始版本``。
- downgrade 只重建空列与索引：历史来源 key 已不再使用、无法恢复；
  不重新执行任何 seed。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b0c1d2e3f4a5"
down_revision: str | None = "f0a1b2c3d4e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("uq_strategies_owner_template_key", table_name="strategies")
    op.drop_column("strategies", "source_template_key")
    op.execute("UPDATE strategy_versions SET changelog = '初始版本' WHERE changelog = '默认模板副本'")


def downgrade() -> None:
    op.add_column(
        "strategies",
        sa.Column("source_template_key", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "uq_strategies_owner_template_key",
        "strategies",
        ["owner_id", "source_template_key"],
        unique=True,
        postgresql_where=sa.text("source_template_key IS NOT NULL"),
    )
