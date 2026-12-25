"""Rolling Universe（自动跟踪品种范围）持久化表。

Revision ID: f0a1b2c3d4e5
Revises: b1c2d3e4f5a6
Create Date: 2026-12-26

注：设计稿拟用 revision ``c2d3e4f5a6b7``，但该 ID 已被历史迁移
``c2d3e4f5a6b7_protective_trigger_quote.py`` 占用；沿用会造成 Alembic
revision 重复/环检测失败，故使用唯一新 ID ``f0a1b2c3d4e5``（down_revision
仍为当前 head ``b1c2d3e4f5a6``）。

A 批只建表/约束/索引，不实现调度/回测/实盘应用逻辑：

- ``universe_snapshots``：不可变快照，UNIQUE(policy_hash, as_of_trading_day)、
  UNIQUE(snapshot_hash)；``members`` 存完整成员摘要（含分数）；
- ``universe_snapshot_items``：每品种 item（全量注册品种，含 NOT_CANDIDATE）；
- ``strategy_instance_universes``：实例当前/预置状态与单调 revision；
- ``strategy_instance_universe_applications``：每实例每日至多一条（CAS 状态机）；
- ``strategy_instance_universe_releases``：已移出且已释放审计（幂等唯一键）。

降级纪律（INV-RU-18）：只要上述任一表存在数据即 fail-closed ``RuntimeError``；
空表才允许 drop，drop 后可重新 upgrade（可重入）。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Connection

revision: str = "f0a1b2c3d4e5"
down_revision: str | None = "b1c2d3e4f5a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = (
    "universe_snapshots",
    "universe_snapshot_items",
    "strategy_instance_universes",
    "strategy_instance_universe_applications",
    "strategy_instance_universe_releases",
)
# 降级前检查：任一表有行即拒绝（保住快照/实例状态/应用/释放证据）。
_GUARD_TABLES = (
    "universe_snapshots",
    "universe_snapshot_items",
    "strategy_instance_universes",
    "strategy_instance_universe_applications",
    "strategy_instance_universe_releases",
)
_JSONB_EMPTY = sa.text("'[]'::jsonb")


def _table_exists(bind: Connection, table: str) -> bool:
    return bool(
        bind.execute(
            sa.text(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = :t"
            ),
            {"t": table},
        ).scalar()
    )


def _index_exists(bind: Connection, name: str) -> bool:
    return bool(
        bind.execute(
            sa.text("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = :n"),
            {"n": name},
        ).scalar()
    )


def upgrade() -> None:
    bind = op.get_bind()

    if not _table_exists(bind, "universe_snapshots"):
        op.create_table(
            "universe_snapshots",
            sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column("policy_hash", sa.String(length=64), nullable=False),
            sa.Column("as_of_trading_day", sa.Date(), nullable=False),
            sa.Column("effective_trading_day", sa.Date(), nullable=False),
            sa.Column("policy", postgresql.JSONB(), nullable=False),
            sa.Column("members", postgresql.JSONB(), nullable=False, server_default=_JSONB_EMPTY),
            sa.Column("member_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("candidate_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("catalog_digest", sa.String(length=64), nullable=False),
            sa.Column("input_digest", sa.String(length=64), nullable=False),
            sa.Column("snapshot_hash", sa.String(length=64), nullable=False),
            sa.Column("evaluated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.CheckConstraint("member_count >= 0", name="ck_universe_snapshots_member_count"),
            sa.CheckConstraint("candidate_count >= 0", name="ck_universe_snapshots_candidate_count"),
            sa.PrimaryKeyConstraint("id", name="pk_universe_snapshots"),
            sa.UniqueConstraint("policy_hash", "as_of_trading_day", name="uq_universe_snapshots_policy_as_of"),
            sa.UniqueConstraint("snapshot_hash", name="uq_universe_snapshots_snapshot_hash"),
        )
        op.create_index("ix_universe_snapshots_as_of", "universe_snapshots", ["as_of_trading_day"], unique=False)

    if not _table_exists(bind, "universe_snapshot_items"):
        op.create_table(
            "universe_snapshot_items",
            sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column("snapshot_id", sa.BigInteger(), nullable=False),
            sa.Column("symbol", sa.String(length=32), nullable=False),
            sa.Column("name", sa.String(length=64), nullable=True),
            sa.Column("eligibility_group", sa.String(length=16), nullable=False),
            sa.Column("decision", sa.String(length=16), nullable=False),
            sa.Column("reason_code", sa.String(length=64), nullable=False),
            sa.Column("reason_detail", sa.Text(), nullable=True),
            sa.Column("multiplier", sa.Numeric(precision=20, scale=8), nullable=True),
            sa.Column("observed_days", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("total_turnover_yuan", sa.Text(), nullable=True),
            sa.Column("avg_turnover_yuan", sa.Text(), nullable=True),
            sa.Column("threshold_yuan", sa.BigInteger(), nullable=False),
            sa.Column("window_start", sa.Date(), nullable=False),
            sa.Column("window_end", sa.Date(), nullable=False),
            sa.Column("window_bars", postgresql.JSONB(), nullable=False, server_default=_JSONB_EMPTY),
            sa.Column("input_digest", sa.String(length=64), nullable=False),
            sa.CheckConstraint(
                "decision IN ('MEMBER', 'EXCLUDED', 'NOT_CANDIDATE')",
                name="ck_universe_snapshot_items_decision",
            ),
            sa.CheckConstraint("observed_days >= 0", name="ck_universe_snapshot_items_observed_days"),
            sa.CheckConstraint("threshold_yuan > 0", name="ck_universe_snapshot_items_threshold"),
            sa.ForeignKeyConstraint(
                ["snapshot_id"],
                ["universe_snapshots.id"],
                name="fk_universe_snapshot_items_snapshot_id",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_universe_snapshot_items"),
            sa.UniqueConstraint("snapshot_id", "symbol", name="uq_universe_snapshot_items_snapshot_symbol"),
        )

    if not _table_exists(bind, "strategy_instance_universes"):
        op.create_table(
            "strategy_instance_universes",
            sa.Column("instance_id", sa.String(length=64), nullable=False),
            sa.Column("policy_hash", sa.String(length=64), nullable=False),
            sa.Column("policy", postgresql.JSONB(), nullable=False),
            sa.Column("current_application_id", sa.BigInteger(), nullable=True),
            sa.Column("staged_application_id", sa.BigInteger(), nullable=True),
            sa.Column("initialized_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("initial_seed_allowed", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("active_symbols", postgresql.JSONB(), nullable=False, server_default=_JSONB_EMPTY),
            sa.Column("exit_only_symbols", postgresql.JSONB(), nullable=False, server_default=_JSONB_EMPTY),
            sa.Column("staged_members", postgresql.JSONB(), nullable=False, server_default=_JSONB_EMPTY),
            sa.Column("staged_removed", postgresql.JSONB(), nullable=False, server_default=_JSONB_EMPTY),
            sa.Column("entry_blocked", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("entry_blocked_reason", sa.Text(), nullable=True),
            sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("last_evaluated_for", sa.Date(), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.CheckConstraint("revision >= 0", name="ck_strategy_instance_universes_revision"),
            sa.ForeignKeyConstraint(
                ["instance_id"],
                ["strategy_instances.instance_id"],
                name="fk_strategy_instance_universes_instance_id",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("instance_id", name="pk_strategy_instance_universes"),
        )

    if not _table_exists(bind, "strategy_instance_universe_applications"):
        op.create_table(
            "strategy_instance_universe_applications",
            sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column("instance_id", sa.String(length=64), nullable=False),
            sa.Column("snapshot_id", sa.BigInteger(), nullable=True),
            sa.Column("policy_hash", sa.String(length=64), nullable=False),
            sa.Column("as_of_trading_day", sa.Date(), nullable=False),
            sa.Column("effective_trading_day", sa.Date(), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default=sa.text("'PENDING'")),
            sa.Column("target_members", postgresql.JSONB(), nullable=False, server_default=_JSONB_EMPTY),
            sa.Column("deferred_members", postgresql.JSONB(), nullable=False, server_default=_JSONB_EMPTY),
            sa.Column("applied_active", postgresql.JSONB(), nullable=False, server_default=_JSONB_EMPTY),
            sa.Column("applied_exit_only", postgresql.JSONB(), nullable=False, server_default=_JSONB_EMPTY),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("staged_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.CheckConstraint(
                "status IN ('PENDING', 'APPLIED', 'BLOCKED_GLOBAL', 'MISSED', 'CANCELLED', 'SUPERSEDED')",
                name="ck_strategy_instance_universe_apps_status",
            ),
            sa.ForeignKeyConstraint(
                ["instance_id"],
                ["strategy_instances.instance_id"],
                name="fk_strategy_instance_universe_apps_instance_id",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["snapshot_id"],
                ["universe_snapshots.id"],
                name="fk_strategy_instance_universe_apps_snapshot_id",
                ondelete="RESTRICT",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_strategy_instance_universe_applications"),
            sa.UniqueConstraint("instance_id", "effective_trading_day", name="uq_strategy_instance_universe_apps_day"),
        )
        op.create_index(
            "ix_strategy_instance_universe_apps_instance_status",
            "strategy_instance_universe_applications",
            ["instance_id", "status"],
            unique=False,
        )

    if not _table_exists(bind, "strategy_instance_universe_releases"):
        op.create_table(
            "strategy_instance_universe_releases",
            sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
            sa.Column("instance_id", sa.String(length=64), nullable=False),
            sa.Column("symbol", sa.String(length=32), nullable=False),
            sa.Column("removed_effective_day", sa.Date(), nullable=False),
            sa.Column("released_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.ForeignKeyConstraint(
                ["instance_id"],
                ["strategy_instances.instance_id"],
                name="fk_strategy_instance_universe_releases_instance_id",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_strategy_instance_universe_releases"),
            sa.UniqueConstraint(
                "instance_id", "symbol", "removed_effective_day", name="uq_strategy_instance_universe_releases_key"
            ),
        )
        op.create_index(
            "ix_strategy_instance_universe_releases_instance",
            "strategy_instance_universe_releases",
            ["instance_id"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    counts: dict[str, int] = {}
    for table in _GUARD_TABLES:
        if _table_exists(bind, table):
            counts[table] = int(bind.execute(sa.text(f'SELECT count(*) FROM "{table}"')).scalar_one() or 0)
    non_empty = {table: count for table, count in counts.items() if count > 0}
    if non_empty:
        raise RuntimeError(
            "f0a1b2c3d4e5 downgrade 拒绝：Rolling Universe 表仍有数据 "
            f"{non_empty}；删除会丢失快照/实例 universe 状态/应用/释放审计，请先备份/迁移"
        )
    for table in reversed(_TABLES):
        if _table_exists(bind, table):
            op.drop_table(table)
