"""Rolling Universe ORM 模型（``models`` 模块底部 re-export/注册）。

独立成文件以控制 ``models.py`` 行数；表结构/约束与迁移
``f0a1b2c3d4e5_rolling_universe.py`` 对齐。仅 SQLAlchemy 映射，无业务规则。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


def _utc_now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- Rolling Universe（自动跟踪品种范围）
class UniverseSnapshot(Base):
    """不可变成员快照：同一 ``(policy_hash, as_of_trading_day)`` 至多一份。

    ``members`` 存完整成员摘要（含分数/分组/窗口，按分数降序）；明细观察在
    ``universe_snapshot_items``。快照只增不改；不随实例删除级联；application
    通过 ``snapshot_id``（RESTRICT）引用，被引用快照永久保留。
    """

    __tablename__ = "universe_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    policy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    as_of_trading_day: Mapped[date] = mapped_column(Date, nullable=False)
    effective_trading_day: Mapped[date] = mapped_column(Date, nullable=False)
    policy: Mapped[dict] = mapped_column(JSONB, nullable=False)
    members: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    member_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    candidate_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    catalog_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    input_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    evaluated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, server_default=text("now()")
    )

    __table_args__ = (
        UniqueConstraint("policy_hash", "as_of_trading_day", name="uq_universe_snapshots_policy_as_of"),
        UniqueConstraint("snapshot_hash", name="uq_universe_snapshots_snapshot_hash"),
        CheckConstraint("member_count >= 0", name="ck_universe_snapshots_member_count"),
        CheckConstraint("candidate_count >= 0", name="ck_universe_snapshots_candidate_count"),
        Index("ix_universe_snapshots_as_of", "as_of_trading_day"),
    )


class UniverseSnapshotItem(Base):
    """单品种评估明细：每品种都有 item 与原因（含 NOT_CANDIDATE 审计）。"""

    __tablename__ = "universe_snapshot_items"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    snapshot_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("universe_snapshots.id", ondelete="CASCADE"),
        nullable=False,
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    # 品种展示名快照（接口 exclusions/detail 用；目录后续更名不回写旧快照）。
    name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    eligibility_group: Mapped[str] = mapped_column(String(16), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False)
    reason_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    multiplier: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    observed_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    total_turnover_yuan: Mapped[str | None] = mapped_column(Text, nullable=True)
    avg_turnover_yuan: Mapped[str | None] = mapped_column(Text, nullable=True)
    threshold_yuan: Mapped[int] = mapped_column(BigInteger, nullable=False)
    window_start: Mapped[date] = mapped_column(Date, nullable=False)
    window_end: Mapped[date] = mapped_column(Date, nullable=False)
    window_bars: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    input_digest: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        UniqueConstraint("snapshot_id", "symbol", name="uq_universe_snapshot_items_snapshot_symbol"),
        CheckConstraint(
            "decision IN ('MEMBER', 'EXCLUDED', 'NOT_CANDIDATE')",
            name="ck_universe_snapshot_items_decision",
        ),
        CheckConstraint("observed_days >= 0", name="ck_universe_snapshot_items_observed_days"),
        CheckConstraint("threshold_yuan > 0", name="ck_universe_snapshot_items_threshold"),
    )


class StrategyInstanceUniverse(Base):
    """auto 实例当前/预置状态（CTP 之外的运行时权威；单调 revision）。

    A 批仅在创建 auto 实例时初始化空/blocked 状态；应用/释放/预置由 C 批写入。
    """

    __tablename__ = "strategy_instance_universes"

    instance_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("strategy_instances.instance_id", ondelete="CASCADE"),
        primary_key=True,
    )
    policy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    policy: Mapped[dict] = mapped_column(JSONB, nullable=False)
    current_application_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    staged_application_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    initialized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    initial_seed_allowed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    active_symbols: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    exit_only_symbols: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    staged_members: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    staged_removed: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    entry_blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    entry_blocked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    last_evaluated_for: Mapped[date | None] = mapped_column(Date, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        onupdate=_utc_now,
        server_default=text("now()"),
    )

    __table_args__ = (CheckConstraint("revision >= 0", name="ck_strategy_instance_universes_revision"),)


class StrategyInstanceUniverseApplication(Base):
    """每实例每日最多一条 application（CAS 状态机；A 批只建表/只读展示）。"""

    __tablename__ = "strategy_instance_universe_applications"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("strategy_instances.instance_id", ondelete="CASCADE"),
        nullable=False,
    )
    snapshot_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("universe_snapshots.id", ondelete="RESTRICT"),
        nullable=True,
    )
    policy_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    as_of_trading_day: Mapped[date] = mapped_column(Date, nullable=False)
    effective_trading_day: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    target_members: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    deferred_members: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    applied_active: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    applied_exit_only: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    staged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utc_now, server_default=text("now()")
    )

    __table_args__ = (
        UniqueConstraint("instance_id", "effective_trading_day", name="uq_strategy_instance_universe_apps_day"),
        CheckConstraint(
            "status IN ('PENDING', 'APPLIED', 'BLOCKED_GLOBAL', 'MISSED', 'CANCELLED', 'SUPERSEDED')",
            name="ck_strategy_instance_universe_apps_status",
        ),
        Index("ix_strategy_instance_universe_apps_instance_status", "instance_id", "status"),
    )


class StrategyInstanceUniverseRelease(Base):
    """已移出且订阅已释放的审计记录（幂等唯一键）。"""

    __tablename__ = "strategy_instance_universe_releases"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("strategy_instances.instance_id", ondelete="CASCADE"),
        nullable=False,
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    removed_effective_day: Mapped[date] = mapped_column(Date, nullable=False)
    released_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "instance_id", "symbol", "removed_effective_day", name="uq_strategy_instance_universe_releases_key"
        ),
        Index("ix_strategy_instance_universe_releases_instance", "instance_id"),
    )
