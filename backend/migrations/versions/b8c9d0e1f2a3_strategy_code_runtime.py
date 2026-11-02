"""策略代码/版本/实例运行字段（M4-B）

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-11-02

- strategies 保存当前代码/参数 schema；
- strategy_versions 冻结每次保存的代码快照（只增不改）；
- strategy_instances 关联版本，保存订阅、状态、策略自定义 state；
- strategy_logs 保存策略运行日志（恢复事件也写这里/audit_log）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b8c9d0e1f2a3"
down_revision: str | None = "a7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "strategies",
        sa.Column("name", sa.String(length=64), nullable=False, server_default=""),
    )
    op.add_column("strategies", sa.Column("code", sa.Text(), nullable=True))
    op.add_column("strategies", sa.Column("params_schema", postgresql.JSONB(), nullable=True))
    op.add_column(
        "strategies",
        sa.Column("status", sa.String(length=16), nullable=False, server_default="DRAFT"),
    )

    op.add_column("strategy_versions", sa.Column("code", sa.Text(), nullable=True))
    op.add_column("strategy_versions", sa.Column("code_hash", sa.String(length=64), nullable=True))
    op.add_column("strategy_versions", sa.Column("params_schema", postgresql.JSONB(), nullable=True))
    op.add_column("strategy_versions", sa.Column("changelog", sa.Text(), nullable=True))

    op.add_column(
        "strategy_instances",
        sa.Column("strategy_version_pk", sa.Integer(), nullable=True),
    )
    op.create_foreign_key(
        "fk_strategy_instances_strategy_version_pk_strategy_versions",
        "strategy_instances",
        "strategy_versions",
        ["strategy_version_pk"],
        ["id"],
    )
    op.add_column(
        "strategy_instances",
        sa.Column("status", sa.String(length=16), nullable=False, server_default="STOPPED"),
    )
    op.add_column(
        "strategy_instances",
        sa.Column("subscriptions", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "strategy_instances",
        sa.Column("state", postgresql.JSONB(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "strategy_instances",
        sa.Column("last_bar_ts", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "strategy_instances",
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("strategy_instances", sa.Column("last_error", sa.Text(), nullable=True))
    op.add_column(
        "strategy_instances",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )

    op.create_table(
        "strategy_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("instance_id", sa.String(length=64), nullable=False),
        sa.Column("level", sa.String(length=16), nullable=False, server_default="INFO"),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id", name="pk_strategy_logs"),
    )
    op.create_index(
        "ix_strategy_logs_instance_ts",
        "strategy_logs",
        ["instance_id", "ts"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_strategy_logs_instance_ts", table_name="strategy_logs")
    op.drop_table("strategy_logs")
    op.drop_column("strategy_instances", "updated_at")
    op.drop_column("strategy_instances", "last_error")
    op.drop_column("strategy_instances", "last_heartbeat_at")
    op.drop_column("strategy_instances", "last_bar_ts")
    op.drop_column("strategy_instances", "state")
    op.drop_column("strategy_instances", "subscriptions")
    op.drop_column("strategy_instances", "status")
    op.drop_constraint(
        "fk_strategy_instances_strategy_version_pk_strategy_versions",
        "strategy_instances",
        type_="foreignkey",
    )
    op.drop_column("strategy_instances", "strategy_version_pk")
    op.drop_column("strategy_versions", "changelog")
    op.drop_column("strategy_versions", "params_schema")
    op.drop_column("strategy_versions", "code_hash")
    op.drop_column("strategy_versions", "code")
    op.drop_column("strategies", "status")
    op.drop_column("strategies", "params_schema")
    op.drop_column("strategies", "code")
    op.drop_column("strategies", "name")
