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

from alembic import op

revision: str = "b0c1d2e3f4a5"
down_revision: str | None = "f0a1b2c3d4e5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 迁移用例会在“已到 head 的模板库”上 stamp 回旧 revision 重放迁移，
    # 此时索引/列已不存在；DDL 必须幂等，不能因历史模板移除后的重放失败。
    op.execute("DROP INDEX IF EXISTS uq_strategies_owner_template_key")
    op.execute("ALTER TABLE strategies DROP COLUMN IF EXISTS source_template_key")
    op.execute("UPDATE strategy_versions SET changelog = '初始版本' WHERE changelog = '默认模板副本'")


def downgrade() -> None:
    # 同理，重放/部分回退时索引或列可能已存在；幂等重建空列与索引。
    op.execute("ALTER TABLE strategies ADD COLUMN IF NOT EXISTS source_template_key VARCHAR(64)")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_strategies_owner_template_key "
        "ON strategies (owner_id, source_template_key) "
        "WHERE source_template_key IS NOT NULL"
    )
