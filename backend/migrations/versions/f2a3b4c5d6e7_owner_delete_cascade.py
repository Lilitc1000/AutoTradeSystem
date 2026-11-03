"""删除用户时级联策略/版本/实例/回测成交（M4-F-1 收口）

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
Create Date: 2026-11-03

web_users 删除会级联 strategies/strategy_instances/backtest_runs；
但这些表的子表 FK 没有级联，导致删除有策略的用户时 500。
补齐子表级联，保证用户删除可用且不留孤儿数据。
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "f2a3b4c5d6e7"
down_revision: str | None = "e1f2a3b4c5d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(
        "fk_strategy_versions_strategy_pk_strategies",
        "strategy_versions",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_strategy_versions_strategy_pk_strategies",
        "strategy_versions",
        "strategies",
        ["strategy_pk"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint(
        "fk_strategy_instances_strategy_pk_strategies",
        "strategy_instances",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_strategy_instances_strategy_pk_strategies",
        "strategy_instances",
        "strategies",
        ["strategy_pk"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint(
        "fk_strategy_instances_strategy_version_pk_strategy_versions",
        "strategy_instances",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_strategy_instances_strategy_version_pk_strategy_versions",
        "strategy_instances",
        "strategy_versions",
        ["strategy_version_pk"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint(
        "fk_backtest_trades_run_pk_backtest_runs",
        "backtest_trades",
        type_="foreignkey",
    )
    op.create_foreign_key(
        "fk_backtest_trades_run_pk_backtest_runs",
        "backtest_trades",
        "backtest_runs",
        ["run_pk"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    for table, name, cols, ref_table, ref_cols in (
        ("strategy_versions", "fk_strategy_versions_strategy_pk_strategies", ["strategy_pk"], "strategies", ["id"]),
        ("strategy_instances", "fk_strategy_instances_strategy_pk_strategies", ["strategy_pk"], "strategies", ["id"]),
        (
            "strategy_instances",
            "fk_strategy_instances_strategy_version_pk_strategy_versions",
            ["strategy_version_pk"],
            "strategy_versions",
            ["id"],
        ),
        ("backtest_trades", "fk_backtest_trades_run_pk_backtest_runs", ["run_pk"], "backtest_runs", ["id"]),
    ):
        op.drop_constraint(name, table, type_="foreignkey")
        op.create_foreign_key(name, table, ref_table, cols, ref_cols)
