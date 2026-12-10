"""删除 trades 的 NULL 账号历史部分唯一索引。

Revision ID: a0b1c2d3e4f5
Revises: e8f9a0b1c2d4
Create Date: 2026-12-10

背景（G-09-E）：``uq_trades_legacy_trade_id`` 只服务迁移前 ``account_id IS
NULL`` 的历史成交。开发库已确认 ``trades.account_id IS NULL`` 为 0 行，且
当前成交落库契约要求 account_id 必填，继续保留该索引会纵容 NULL 账号数据。

upgrade：直接 drop 该部分唯一索引；``(account_id, trade_id)`` 唯一约束保留。
downgrade：按原定义重建部分唯一索引（若回退后重新出现重复 NULL trade_id，
数据库会拒绝重建，需人工核对，绝不自动删改账本）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a0b1c2d3e4f5"
down_revision: str | None = "e8f9a0b1c2d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "uq_trades_legacy_trade_id"
_TABLE = "trades"


def upgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {_INDEX}")


def downgrade() -> None:
    op.create_index(
        _INDEX,
        _TABLE,
        ["trade_id"],
        unique=True,
        postgresql_where=sa.text("trade_id IS NOT NULL AND account_id IS NULL"),
    )
