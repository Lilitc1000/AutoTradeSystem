"""B8-A：Strategy PLAN/IR v1 契约、运行态表与旧 pending 归档。

Revision ID: b8a1c2d3e4f5
Revises: b7d2e3f4a5b6
Create Date: 2026-11-15

本迁移只做数据模型与硬切换（不切换运行时）：

1. ``strategy_versions`` 增加 ``kind/plan/plan_schema_version/plan_hash/ir/
   ir_schema_version/compiled_hash/preset_ref``；历史版本统一回填 ``LEGACY``
   （只读，不可启动/重跑）。
2. ``strategy_instances`` 增加 PLAN/IR 快照、事件水位与 runtime 快照列；
   历史实例 ``runtime_kind='LEGACY'``、``last_event_seq=0``。
3. 新建 ``strategy_symbol_states`` / ``strategy_position_ownership`` /
   ``strategy_state_events`` / ``strategy_order_intents`` 及索引；intent 表
   **没有 TTL/EXPIRED 列**（单根执行窗口，INV-EX-02）。
4. ``strategy_pending_signals`` 重命名为 ``strategy_pending_signals_archive``：
   旧表只读归档，不存在活动双表/双写。应用代码对旧表的删除/替换在 B8-E。
5. migration 发现任何在线实例（STARTING/RECOVERING/RUNNING/DRAINING）整体
   fail-closed：切换是硬停运，禁止“边跑边迁”。DRAINING 仍在消费减仓/保护单，
   同样不得在迁移窗口继续写旧 pending 表。

downgrade 纪律（F-108）：
- 四张新表或归档表有数据时拒绝降级；
- 新契约版本（``kind<>'LEGACY'`` 或 PLAN/IR/hash 非空）时拒绝降级，避免
  删除无法从旧版本重新推断的 PLAN/IR 快照；
- 实例快照/事件水位/runtime 快照有值（或 runtime_kind 非 LEGACY）时拒绝降级。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b8a1c2d3e4f5"
down_revision: str | None = "b7d2e3f4a5b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ONLINE_INSTANCE_STATUSES = ("STARTING", "RECOVERING", "RUNNING", "DRAINING")
_NEW_TABLES = (
    "strategy_symbol_states",
    "strategy_position_ownership",
    "strategy_state_events",
    "strategy_order_intents",
)
_OLD_PENDING = "strategy_pending_signals"
_ARCHIVE_PENDING = "strategy_pending_signals_archive"


def _raise_if_active_instances() -> None:
    bind = op.get_bind()
    count, ids = bind.execute(
        sa.text(
            """
            SELECT count(*), string_agg(instance_id, ', ' ORDER BY instance_id)
            FROM (
                SELECT instance_id FROM strategy_instances
                WHERE status IN :statuses
                ORDER BY instance_id
                LIMIT 20
            ) AS active
            """
        ).bindparams(sa.bindparam("statuses", expanding=True)),
        {"statuses": list(_ONLINE_INSTANCE_STATUSES)},
    ).one()
    if count:
        b8_revision = "b8a1c2d3e4f5"
        raise RuntimeError(
            f"无法执行 {b8_revision}：仍有 {count} 个活动策略实例（{ids}）；"
            "切换为硬停运，请先停止所有实例再升级"
        )


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _add_index_prefix(table: str, prefix: str) -> None:
    """给表的所有索引加前缀（释放 schema 全局索引名）。"""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT indexname FROM pg_indexes "
            "WHERE schemaname = 'public' AND tablename = :table AND indexname NOT LIKE :pattern ESCAPE '\\'"
        ),
        {"table": table, "pattern": f"{prefix}\\_%"},
    ).scalars()
    for name in list(rows):
        new_name = f"{prefix}_{name}"[:63]
        bind.execute(
            sa.text(f"ALTER INDEX {_quote_ident(name)} RENAME TO {_quote_ident(new_name)}")
        )


def _remove_index_prefix(table: str, prefix: str) -> None:
    """去掉表索引的指定前缀（downgrade 恢复原名）。"""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT indexname FROM pg_indexes "
            "WHERE schemaname = 'public' AND tablename = :table AND indexname LIKE :pattern ESCAPE '\\'"
        ),
        {"table": table, "pattern": f"{prefix}\\_%"},
    ).scalars()
    for name in list(rows):
        new_name = name.removeprefix(f"{prefix}_")
        bind.execute(
            sa.text(f"ALTER INDEX {_quote_ident(name)} RENAME TO {_quote_ident(new_name)}")
        )


def _rename_pending_to_archive() -> None:
    bind = op.get_bind()
    exists = bind.execute(sa.text("SELECT to_regclass('public.strategy_pending_signals')")).scalar()
    archive = bind.execute(
        sa.text("SELECT to_regclass('public.strategy_pending_signals_archive')")
    ).scalar()
    if archive is not None:
        raise RuntimeError(
            "无法执行 b8a1c2d3e4f5：归档表 strategy_pending_signals_archive 已存在，"
            "拒绝覆盖/重复归档"
        )
    if exists is None:
        raise RuntimeError(
            "无法执行 b8a1c2d3e4f5：旧待处理表 strategy_pending_signals 不存在，"
            "迁移链状态异常"
        )
    # 只重命名，不复制、不删除；索引名统一加 archive_ 前缀，释放旧名。
    op.rename_table(_OLD_PENDING, _ARCHIVE_PENDING)
    _add_index_prefix(_ARCHIVE_PENDING, "archive")


def _table_row_count(table: str) -> int:
    bind = op.get_bind()
    return int(bind.execute(sa.text(f"SELECT count(*) FROM {_quote_ident(table)}")).scalar_one())


def _rename_archive_to_pending() -> None:
    bind = op.get_bind()
    archive = bind.execute(
        sa.text("SELECT to_regclass('public.strategy_pending_signals_archive')")
    ).scalar()
    if archive is None:
        raise RuntimeError(
            "无法回滚 b8a1c2d3e4f5：归档表 strategy_pending_signals_archive 不存在"
        )
    # 测试库/异常环境可能因 create_all 残留同名旧表或 stale 表。降级不得静默
    # 覆盖/删除任何非空表：stale 非空或旧表名被非空表占用时整体 fail-closed。
    stale_exists = bind.execute(
        sa.text("SELECT to_regclass('public.strategy_pending_signals_stale')")
    ).scalar()
    if stale_exists is not None:
        stale_count = _table_row_count("strategy_pending_signals_stale")
        if stale_count:
            raise RuntimeError(
                "无法回滚 b8a1c2d3e4f5：strategy_pending_signals_stale 仍有"
                f" {stale_count} 行数据，拒绝删除；请先导出/确认并清理"
            )
        bind.execute(sa.text("DROP TABLE strategy_pending_signals_stale"))
    old_exists = bind.execute(sa.text("SELECT to_regclass('public.strategy_pending_signals')")).scalar()
    if old_exists is not None:
        old_count = _table_row_count(_OLD_PENDING)
        if old_count:
            raise RuntimeError(
                "无法回滚 b8a1c2d3e4f5：旧表名 strategy_pending_signals 已被"
                f" {old_count} 行数据占用，拒绝挪走/覆盖；请先导出/确认并清理"
            )
        # 生产迁移后旧表名不存在，不会走到本分支；残留空表不删除，保留为 *_stale。
        op.rename_table(_OLD_PENDING, "strategy_pending_signals_stale")
        _add_index_prefix("strategy_pending_signals_stale", "stale")
    _remove_index_prefix(_ARCHIVE_PENDING, "archive")
    op.rename_table(_ARCHIVE_PENDING, _OLD_PENDING)


def upgrade() -> None:
    _raise_if_active_instances()

    # ---- strategy_versions：契约快照列（历史行回填 LEGACY）
    op.add_column(
        "strategy_versions",
        sa.Column("kind", sa.String(length=16), nullable=False, server_default="LEGACY"),
    )
    op.add_column("strategy_versions", sa.Column("plan", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column("strategy_versions", sa.Column("plan_schema_version", sa.Integer(), nullable=True))
    op.add_column("strategy_versions", sa.Column("plan_hash", sa.String(length=64), nullable=True))
    op.add_column("strategy_versions", sa.Column("ir", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column("strategy_versions", sa.Column("ir_schema_version", sa.Integer(), nullable=True))
    op.add_column("strategy_versions", sa.Column("compiled_hash", sa.String(length=64), nullable=True))
    op.add_column(
        "strategy_versions", sa.Column("preset_ref", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    # CODE 入口映射（rule_id → 类名）必须持久化：详情/版本与新版复用都读此列，
    # 禁止前端按源码类声明顺序猜测。LEGACY/IR 为 null。
    op.add_column(
        "strategy_versions",
        sa.Column("code_entrypoints", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        "ck_strategy_versions_kind",
        "strategy_versions",
        "kind IN ('IR', 'CODE', 'LEGACY')",
    )
    op.execute("UPDATE strategy_versions SET kind = 'LEGACY' WHERE kind IS NULL")

    # ---- strategy_instances：冻结快照 + 事件水位 + runtime 调度快照
    op.add_column(
        "strategy_instances",
        sa.Column("plan_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column("strategy_instances", sa.Column("plan_hash", sa.String(length=64), nullable=True))
    op.add_column("strategy_instances", sa.Column("plan_schema_version", sa.Integer(), nullable=True))
    op.add_column(
        "strategy_instances",
        sa.Column("ir_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column("strategy_instances", sa.Column("ir_schema_version", sa.Integer(), nullable=True))
    op.add_column("strategy_instances", sa.Column("compiled_hash", sa.String(length=64), nullable=True))
    op.add_column(
        "strategy_instances",
        sa.Column("last_event_seq", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column("strategy_instances", sa.Column("runtime_kind", sa.String(length=16), nullable=True))
    op.add_column(
        "strategy_instances",
        sa.Column("runtime_config", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        "ck_strategy_instances_runtime_kind",
        "strategy_instances",
        "runtime_kind IS NULL OR runtime_kind IN ('IR', 'CODE', 'LEGACY')",
    )
    # 历史实例没有 PLAN/IR 运行时：显式标记 LEGACY，启动入口必须 fail-closed。
    op.execute(
        """
        UPDATE strategy_instances
        SET runtime_kind = 'LEGACY', last_event_seq = 0
        WHERE runtime_kind IS NULL
        """
    )

    # ---- per-(symbol, rule) 状态
    op.create_table(
        "strategy_symbol_states",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("instance_id", sa.String(length=64), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("rule_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("machine_state", sa.String(length=64), nullable=True),
        sa.Column("phase", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("state", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default="{}"),
        sa.Column("last_bars", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default="{}"),
        sa.Column("cooldown", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default="{}"),
        sa.Column("data_gap", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("error_state", sa.String(length=16), nullable=False, server_default="NORMAL"),
        sa.Column("last_event_seq", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "instance_id", "symbol", "rule_id", name="uq_strategy_symbol_states_instance_symbol_rule"
        ),
        sa.CheckConstraint(
            "error_state IN ('NORMAL', 'DATA_GAP', 'ERROR', 'PAUSED')",
            name="ck_strategy_symbol_states_error_state",
        ),
    )
    op.create_index(
        "ix_strategy_symbol_states_instance_gap", "strategy_symbol_states", ["instance_id", "data_gap"]
    )
    op.create_index(
        "ix_strategy_symbol_states_instance_updated", "strategy_symbol_states", ["instance_id", "updated_at"]
    )

    # ---- 持仓归属（活动唯一：COALESCE(account_id,-1) + symbol）
    op.create_table(
        "strategy_position_ownership",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("instance_id", sa.String(length=64), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("contract", sa.String(length=32), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("rule_id", sa.String(length=64), nullable=False),
        sa.Column("opened_qty", sa.Numeric(20, 4), nullable=False),
        sa.Column("remaining_qty", sa.Numeric(20, 4), nullable=False),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("release_reason", sa.String(length=32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("opened_qty > 0", name="ck_strategy_ownership_opened_qty"),
        sa.CheckConstraint(
            "remaining_qty >= 0 AND remaining_qty <= opened_qty",
            name="ck_strategy_ownership_remaining_qty",
        ),
        sa.CheckConstraint("direction IN ('LONG', 'SHORT')", name="ck_strategy_ownership_direction"),
    )
    op.create_index(
        "uq_strategy_ownership_active",
        "strategy_position_ownership",
        [sa.text("COALESCE(account_id, -1)"), "symbol"],
        unique=True,
        postgresql_where=sa.text("released_at IS NULL"),
    )
    op.create_index(
        "ix_strategy_ownership_instance_symbol", "strategy_position_ownership", ["instance_id", "symbol"]
    )

    # ---- 状态事件（append-only）
    op.create_table(
        "strategy_state_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("instance_id", sa.String(length=64), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("severity", sa.String(length=8), nullable=False, server_default="INFO"),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("bar_close_ts", sa.DateTime(timezone=True), nullable=True),
        sa.Column("symbol", sa.String(length=32), nullable=True),
        sa.Column("rule_id", sa.String(length=64), nullable=True),
        sa.Column("timeframe", sa.String(length=8), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("schema_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default="{}"),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("instance_id", "seq", name="uq_strategy_state_events_instance_seq"),
        sa.CheckConstraint(
            "severity IN ('INFO', 'WARNING', 'ERROR', 'P0')",
            name="ck_strategy_state_events_severity",
        ),
        sa.CheckConstraint("schema_version >= 1", name="ck_strategy_state_events_schema_version"),
    )
    op.create_index("ix_strategy_state_events_instance_ts", "strategy_state_events", ["instance_id", "ts"])
    op.create_index(
        "ix_strategy_state_events_instance_symbol_ts", "strategy_state_events", ["instance_id", "symbol", "ts"]
    )
    op.create_index(
        "ix_strategy_state_events_instance_rule_ts", "strategy_state_events", ["instance_id", "rule_id", "ts"]
    )
    op.create_index(
        "ix_strategy_state_events_instance_type_ts", "strategy_state_events", ["instance_id", "event_type", "ts"]
    )

    # ---- OrderIntent（唯一活动表；无 TTL/EXPIRED 列）
    op.create_table(
        "strategy_order_intents",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("intent_id", sa.String(length=64), nullable=False),
        sa.Column("intent_key", sa.String(length=64), nullable=False),
        sa.Column("instance_id", sa.String(length=64), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("rule_id", sa.String(length=64), nullable=False),
        sa.Column("symbol", sa.String(length=32), nullable=False),
        sa.Column("contract", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=8), nullable=False),
        sa.Column("direction", sa.String(length=8), nullable=False),
        sa.Column("quantity_mode", sa.String(length=16), nullable=False),
        sa.Column("requested_lots", sa.Integer(), nullable=True),
        sa.Column("signal_bar_close_ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("signal_bar_close", sa.Numeric(20, 8), nullable=False),
        sa.Column("signal_timeframe", sa.String(length=8), nullable=False),
        sa.Column("execution_timeframe", sa.String(length=8), nullable=False),
        sa.Column("execution_open_ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="PENDING"),
        sa.Column("cancel_reason", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("order_ids", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("intent_id", name="uq_strategy_order_intents_intent_id"),
        sa.UniqueConstraint("intent_key", name="uq_strategy_order_intents_intent_key"),
        sa.CheckConstraint("action IN ('OPEN', 'CLOSE', 'CANCEL')", name="ck_strategy_intents_action"),
        sa.CheckConstraint("direction IN ('LONG', 'SHORT')", name="ck_strategy_intents_direction"),
        sa.CheckConstraint(
            "quantity_mode IN ('RISK', 'FIXED', 'ALL')", name="ck_strategy_intents_quantity_mode"
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'EXECUTING', 'EXECUTED', 'CANCELLED', 'REJECTED', "
            "'SUPERSEDED', 'UNKNOWN')",
            name="ck_strategy_intents_status",
        ),
        sa.CheckConstraint(
            "requested_lots IS NULL OR requested_lots > 0", name="ck_strategy_intents_requested_lots"
        ),
    )
    op.create_index(
        "uq_strategy_intent_active",
        "strategy_order_intents",
        ["instance_id", "symbol", "action", sa.text("COALESCE(account_id, -1)")],
        unique=True,
        postgresql_where=sa.text("status IN ('PENDING', 'EXECUTING', 'UNKNOWN')"),
    )
    op.create_index(
        "ix_strategy_intents_instance_status", "strategy_order_intents", ["instance_id", "status"]
    )
    op.create_index(
        "ix_strategy_intents_pending_open_ts",
        "strategy_order_intents",
        ["execution_open_ts"],
        postgresql_where=sa.text("status = 'PENDING'"),
    )

    # ---- 旧 pending 归档（硬切换：旧名不存在，无活动双表）
    _rename_pending_to_archive()


def downgrade() -> None:
    bind = op.get_bind()

    # 1) 新表有数据拒绝降级（状态/归属/事件/intent 属不可重建数据）。
    for table in _NEW_TABLES:
        count = bind.execute(sa.text(f'SELECT count(*) FROM "{table}"')).scalar_one()
        if count:
            raise RuntimeError(
                f"无法回滚 b8a1c2d3e4f5：{table} 仍有 {count} 行运行态数据，"
                "请先导出/确认并清理后再降级"
            )

    # 2) 归档表非空拒绝降级（归档只读，不能恢复成旧活动 pending 表）。
    archive_count = bind.execute(
        sa.text('SELECT count(*) FROM "strategy_pending_signals_archive"')
    ).scalar_one()
    if archive_count:
        raise RuntimeError(
            f"无法回滚 b8a1c2d3e4f5：旧 pending 归档仍有 {archive_count} 行，"
            "请先导出/确认并清理后再降级"
        )

    # 3) 新契约版本（PLAN/IR/hash 快照）拒绝降级：删除后无法重新推断。
    contract_rows = bind.execute(
        sa.text(
            """
            SELECT count(*) FROM strategy_versions
            WHERE kind <> 'LEGACY'
               OR plan IS NOT NULL
               OR ir IS NOT NULL
               OR plan_hash IS NOT NULL
               OR compiled_hash IS NOT NULL
               OR preset_ref IS NOT NULL
               OR code_entrypoints IS NOT NULL
            """
        )
    ).scalar_one()
    if contract_rows:
        raise RuntimeError(
            f"无法回滚 b8a1c2d3e4f5：存在 {contract_rows} 个 PLAN/IR 契约版本，"
            "降级会丢失不可重建的快照"
        )

    # 4) 实例快照/事件水位/runtime 快照有值拒绝降级。
    instance_rows = bind.execute(
        sa.text(
            """
            SELECT count(*) FROM strategy_instances
            WHERE plan_snapshot IS NOT NULL
               OR ir_snapshot IS NOT NULL
               OR plan_hash IS NOT NULL
               OR compiled_hash IS NOT NULL
               OR runtime_config IS NOT NULL
               OR last_event_seq <> 0
               OR (runtime_kind IS NOT NULL AND runtime_kind <> 'LEGACY')
            """
        )
    ).scalar_one()
    if instance_rows:
        raise RuntimeError(
            f"无法回滚 b8a1c2d3e4f5：存在 {instance_rows} 个实例带 PLAN/IR 快照或事件水位，"
            "降级会丢失运行态"
        )

    # 5) 恢复旧表名（归档为空），再删除新表/列。
    _rename_archive_to_pending()
    for table in reversed(_NEW_TABLES):
        op.drop_table(table)
    op.drop_constraint("ck_strategy_instances_runtime_kind", "strategy_instances", type_="check")
    for column in (
        "runtime_config",
        "runtime_kind",
        "last_event_seq",
        "compiled_hash",
        "ir_schema_version",
        "ir_snapshot",
        "plan_schema_version",
        "plan_hash",
        "plan_snapshot",
    ):
        op.drop_column("strategy_instances", column)
    op.drop_constraint("ck_strategy_versions_kind", "strategy_versions", type_="check")
    for column in (
        "code_entrypoints",
        "preset_ref",
        "compiled_hash",
        "ir_schema_version",
        "ir",
        "plan_hash",
        "plan_schema_version",
        "plan",
        "kind",
    ):
        op.drop_column("strategy_versions", column)
