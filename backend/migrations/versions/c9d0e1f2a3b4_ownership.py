"""strategies/strategy_instances/backtest_runs 增加 owner_id（多用户基础）

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-11-02

M4-B 先做单管理员运行时，但数据模型从第一天按多用户做：
- 策略、实例、回测任务归属创建者；
- API 查询按 owner 隔离；admin 可看全部；
- 现有行 owner_id 为空（历史数据，admin 可见）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9d0e1f2a3b4"
down_revision: str | None = "b8c9d0e1f2a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table in ("strategies", "strategy_instances", "backtest_runs"):
        op.add_column(table, sa.Column("owner_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            f"fk_{table}_owner_id_web_users",
            table,
            "web_users",
            ["owner_id"],
            ["id"],
            ondelete="CASCADE",
        )
        op.create_index(f"ix_{table}_owner_id", table, ["owner_id"], unique=False)


def downgrade() -> None:
    for table in ("backtest_runs", "strategy_instances", "strategies"):
        op.drop_index(f"ix_{table}_owner_id", table_name=table)
        op.drop_constraint(f"fk_{table}_owner_id_web_users", table, type_="foreignkey")
        op.drop_column(table, "owner_id")
