"""ORM 模型（对齐技术设计文档第 8 章）+ web_users（P0 鉴权）。

约定：
- 所有金额/价格用 Numeric，禁止 float
- 事件表（trades/risk_events/audit_log）append-only，只插入不更新
- 时间列一律 timestamptz，默认 UTC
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
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from . import contract_master_models as _contract_master_models
from . import trade_guard_models as _trade_guard_models
from . import universe_models as _universe_models
from .base import Base

# 通用精度
MONEY = Numeric(20, 8)  # 价格/金额
QTY = Numeric(20, 4)  # 手数（整数语义，Decimal 承载）
RATIO = Numeric(10, 6)  # 比例/回撤
GAP = Numeric(12, 8)  # 跳空阈值（ATR 倍数/百分比）


def _sql_in(values: tuple[str, ...]) -> str:
    """构造 CheckConstraint 的 IN 列表（仅用于模块内常量枚举）。"""
    return ", ".join(f"'{value}'" for value in values)


def utc_now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- 品种
class Instrument(Base):
    """合约注册表（对应 domain Instrument 聚合根）。"""

    __tablename__ = "instruments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    multiplier: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    tick_size: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    margin_rate: Mapped[Decimal] = mapped_column(RATIO, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")
    sessions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    # F-82 A1-6b / D-82-12：品种级跳空阈值（{"atr_mult": 1.0, "pct": 0.005}）。
    # 为空表示未配置，PENDING 执行时回退策略参数/全局默认（设计 §1A.7）。
    gap_limits: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("symbol", "contract", name="uq_instruments_symbol_contract"),
        CheckConstraint("multiplier > 0", name="ck_instruments_multiplier"),
        CheckConstraint("tick_size > 0", name="ck_instruments_tick_size"),
        CheckConstraint("margin_rate > 0 AND margin_rate <= 1", name="ck_instruments_margin_rate"),
    )


# ---------------------------------------------------------------- 交易成本
class InstrumentCostProfile(Base):
    """品种成本配置版本（设计 §8）。

    一个 ``(symbol, effective_from)`` 唯一；按交易日取 ``effective_from <= as_of``
    的最新版本，新增费率只插新版本、不覆盖旧行。迁移已 seed 常用品种的
    品种级 ``EXCHANGE_DEFAULT`` 基准（合约例外只写 note）；未 seed 品种首次
    使用时仍 fail-closed，不得用旧 10 元 / 1 tick / 运行时近似值冒充。

    ``close_today_*`` / ``close_yesterday_*`` / ``margin_broker_rate`` /
    ``margin_holiday_rate`` / ``broker_rate`` 为空表示未配置；domain 转换时
    平今/平昨缺桶即 fail-closed（不规范化为 0）。
    """

    __tablename__ = "instrument_cost_profiles"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    commission_mode: Mapped[str] = mapped_column(String(24), nullable=False, default="PER_LOT")
    open_per_lot: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0")
    open_rate: Mapped[Decimal] = mapped_column(RATIO, nullable=False, server_default="0")
    close_per_lot: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0")
    close_rate: Mapped[Decimal] = mapped_column(RATIO, nullable=False, server_default="0")
    close_today_per_lot: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    close_today_rate: Mapped[Decimal | None] = mapped_column(RATIO, nullable=True)
    close_yesterday_per_lot: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    close_yesterday_rate: Mapped[Decimal | None] = mapped_column(RATIO, nullable=True)
    broker_per_lot_fee: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0.01")
    broker_rate: Mapped[Decimal | None] = mapped_column(RATIO, nullable=True)
    min_commission_per_order: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0")
    margin_exchange_rate: Mapped[Decimal] = mapped_column(RATIO, nullable=False)
    margin_broker_rate: Mapped[Decimal | None] = mapped_column(RATIO, nullable=True)
    margin_holiday_rate: Mapped[Decimal | None] = mapped_column(RATIO, nullable=True)
    margin_holiday_multiplier: Mapped[Decimal] = mapped_column(RATIO, nullable=False, server_default="1")
    slippage_mode: Mapped[str] = mapped_column(String(8), nullable=False, default="NONE")
    slippage_value: Mapped[Decimal] = mapped_column(MONEY, nullable=False, server_default="0")
    source: Mapped[str] = mapped_column(
        String(24), nullable=False, default="EXCHANGE_DEFAULT", server_default="EXCHANGE_DEFAULT"
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("symbol", "effective_from", name="uq_instrument_cost_profiles_symbol_effective_from"),
        CheckConstraint(
            "commission_mode IN ('PER_LOT','BY_NOTIONAL','PER_LOT_PLUS_NOTIONAL')",
            name="commission_mode",
        ),
        CheckConstraint(
            "slippage_mode IN ('NONE','TICKS','BPS')",
            name="slippage_mode",
        ),
        CheckConstraint(
            "source IN ('EXCHANGE_DEFAULT','EXCHANGE_RULE','BROKER_SETTLEMENT','MANUAL')",
            name="source",
        ),
        CheckConstraint(
            "margin_exchange_rate > 0 AND margin_exchange_rate <= 1",
            name="margin_exchange_rate",
        ),
        CheckConstraint(
            "margin_broker_rate IS NULL OR "
            "(margin_broker_rate > 0 AND margin_broker_rate <= 1 "
            "AND margin_broker_rate >= margin_exchange_rate)",
            name="margin_broker_rate",
        ),
        CheckConstraint(
            "margin_holiday_rate IS NULL OR (margin_holiday_rate > 0 AND margin_holiday_rate <= 1)",
            name="margin_holiday_rate",
        ),
        CheckConstraint(
            "margin_holiday_multiplier > 0",
            name="margin_holiday_multiplier",
        ),
        CheckConstraint(
            "slippage_value >= 0 AND (slippage_mode <> 'NONE' OR slippage_value = 0)",
            name="slippage_value",
        ),
        CheckConstraint("broker_per_lot_fee >= 0", name="broker_per_lot_fee"),
        CheckConstraint(
            "open_per_lot >= 0 AND open_rate >= 0 AND close_per_lot >= 0 AND close_rate >= 0 "
            "AND (close_today_per_lot IS NULL OR close_today_per_lot >= 0) "
            "AND (close_today_rate IS NULL OR close_today_rate >= 0) "
            "AND (close_yesterday_per_lot IS NULL OR close_yesterday_per_lot >= 0) "
            "AND (close_yesterday_rate IS NULL OR close_yesterday_rate >= 0) "
            "AND (broker_rate IS NULL OR broker_rate >= 0) "
            "AND min_commission_per_order >= 0",
            name="rates_non_negative",
        ),
        Index(
            "ix_instrument_cost_profiles_symbol_effective_from",
            "symbol",
            text("effective_from DESC"),
        ),
    )


# ---------------------------------------------------------------- 策略
class Strategy(Base):
    """策略定义。"""

    __tablename__ = "strategies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("web_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    universe: Mapped[list] = mapped_column(JSONB, nullable=False)
    code: Mapped[str | None] = mapped_column(Text, nullable=True)
    params_schema: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # 默认版本指针（新建实例/回测默认值）；不改变运行中实例已绑版本。
    # 历史行由 migration 回填 MAX(version)，新建策略在 create_strategy 写首版。
    current_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    versions: Mapped[list[StrategyVersion]] = relationship(
        back_populates="strategy", cascade="all, delete-orphan", order_by="StrategyVersion.version"
    )


class StrategyVersion(Base):
    """不可变参数档位版本链（只增不改）。"""

    __tablename__ = "strategy_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_pk: Mapped[int] = mapped_column(ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    params: Mapped[dict] = mapped_column(JSONB, nullable=False)
    code: Mapped[str | None] = mapped_column(Text, nullable=True)
    code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    params_schema: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    changelog: Mapped[str | None] = mapped_column(Text, nullable=True)
    backtest_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # IR v1 版本类型与不可变快照。``kind`` 只由 migration/新创建入口写；
    # 历史版本统一回填 LEGACY（只读、不可启动/重跑）。
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="LEGACY")
    plan: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    plan_schema_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plan_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ir: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    ir_schema_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    compiled_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    preset_ref: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # CODE 入口映射（rule_id → 类名）持久化。不能按源码类声明顺序推断：
    # 详情/版本与新版复用均只读这一列，缺失即不可启动（fail-closed）。
    code_entrypoints: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    strategy: Mapped[Strategy] = relationship(back_populates="versions")

    __table_args__ = (
        UniqueConstraint("strategy_pk", "version", name="uq_strategy_versions_strategy_version"),
        CheckConstraint("version >= 1", name="ck_strategy_versions_version"),
        CheckConstraint("kind IN ('IR', 'CODE', 'LEGACY')", name="ck_strategy_versions_kind"),
    )


class StrategyInstance(Base):
    """运行实例 = 策略版本 + 启动绑定的交易账号 + 资金切片。

    ``account_id/execution_environment/bound_at`` 只在 ``start_instance`` 事务内
    写入（B-016 唯一绑定点）；停止后保留最后绑定供展示/审计，不参与运行期判定。
    ``mode`` 仅为 legacy 占位（新实例写 SIM），任何权限/执行判定都不得读取它。
    """

    __tablename__ = "strategy_instances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("web_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    strategy_pk: Mapped[int] = mapped_column(ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False)
    strategy_version_pk: Mapped[int | None] = mapped_column(
        ForeignKey("strategy_versions.id", ondelete="CASCADE"), nullable=True
    )
    param_version: Mapped[int] = mapped_column(Integer, nullable=False)
    # legacy：B-015 前的用户可选模式；B-016 起不参与任何判定，新实例固定写 SIM。
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="SIM")
    # B-016：启动时绑定的交易账号；删除账号时 SET NULL（实例保留历史，运行期兜底停止）。
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("trade_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # 启动时由绑定账号 effective_environment 推导的快照；仅展示/审计/巡检初筛。
    execution_environment: Mapped[str | None] = mapped_column(String(8), nullable=True)
    bound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="STOPPED")
    subscriptions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    state: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # R-10：启动时冻结的策略级保证金风控配置。
    # 历史实例为 NULL（不回填），读取方必须按“未冻结”处理而非“无上限”。
    risk_limits: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    capital_slice: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    slice_peak: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    daily_pnl: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    last_bar_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 实例创建时冻结的 PLAN/IR 快照与执行调度（运行时只读 runtime_config，
    # 不解析 PLAN）。LEGACY 实例 runtime_kind='LEGACY'、快照全 null。
    plan_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    plan_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    plan_schema_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ir_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    ir_schema_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    compiled_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_event_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    runtime_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    runtime_config: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint("capital_slice > 0", name="ck_strategy_instances_slice"),
        CheckConstraint("slice_peak >= capital_slice", name="ck_strategy_instances_peak"),
        CheckConstraint(
            "execution_environment IN ('SIM','LIVE')",
            name="ck_strategy_instances_exec_env",
        ),
        CheckConstraint(
            "runtime_kind IS NULL OR runtime_kind IN ('IR', 'CODE', 'LEGACY')",
            name="ck_strategy_instances_runtime_kind",
        ),
    )


class StrategyLog(Base):
    """策略运行日志（用户 on_bar/on_start 的日志、恢复事件）。

    ``instance_id`` 只是字符串列、无 FK；F-53 删除实例时由
    ``strategy_service.delete_instance`` 同事务显式清理，不能依赖 DB 级联。
    """

    __tablename__ = "strategy_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="INFO")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (Index("ix_strategy_logs_instance_ts", "instance_id", "ts"),)


# ------------------------------------------------ Strategy IR v1 运行态（建表；运行时写入）
class StrategySymbolState(Base):
    """IR/CODE 实例的 per-(symbol,rule) 状态（设计 §5.3 / INV-MIG-03）。

    唯一键 ``(instance_id, symbol, rule_id)``；``rule_id=''`` 仅历史行使用。
    规则之间的 state 不得互相读取（INV-RT-07）；单品种异常只写该行。
    """

    __tablename__ = "strategy_symbol_states"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    rule_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    machine_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    phase: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    state: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    last_bars: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    cooldown: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    data_gap: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error_state: Mapped[str] = mapped_column(String(16), nullable=False, default="NORMAL")
    last_event_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        UniqueConstraint("instance_id", "symbol", "rule_id", name="uq_strategy_symbol_states_instance_symbol_rule"),
        CheckConstraint(
            "error_state IN ('NORMAL', 'DATA_GAP', 'ERROR', 'PAUSED')",
            name="ck_strategy_symbol_states_error_state",
        ),
        Index("ix_strategy_symbol_states_instance_gap", "instance_id", "data_gap"),
        Index("ix_strategy_symbol_states_instance_updated", "instance_id", "updated_at"),
    )


class StrategyPositionOwnership(Base):
    """持仓归属（设计 §5.4 / INV-OWN-01～08）。

    活动唯一索引 ``(COALESCE(account_id,-1), symbol) WHERE released_at IS NULL``：
    PostgreSQL 普通唯一键不约束 NULL，必须部分唯一 + COALESCE（项目既有教训）。
    ``account_id`` 是快照，故意不加 FK：账号删除后归属历史仍需可追溯。

    ``reserved_qty``（C5 P0）：发单前的原子占位量。占位行
    ``remaining_qty=0``（对柜台尚不可见）、``reserved_qty=数量``，靠活动唯一
    索引让同账号/品种的第二个实例在发单前被阻断；成交后由投影清 0 并写
    实际持仓，拒单/取消后释放。占位行不得进入重启恢复的活动 ownership。
    """

    __tablename__ = "strategy_position_ownership"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    rule_id: Mapped[str] = mapped_column(String(64), nullable=False)
    opened_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    remaining_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    reserved_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    # 换月（INV-ROLL-10/11）：移仓期间标记计划；平旧成交只累加
    # ``closed_for_roll_qty``、不递减 ``remaining_qty``，避免既有 FLAT 释放逻辑误判。
    rolling_plan_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    closed_for_roll_qty: Mapped[Decimal] = mapped_column(
        QTY, nullable=False, default=Decimal("0"), server_default=text("0")
    )
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    release_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint("opened_qty > 0", name="ck_strategy_ownership_opened_qty"),
        CheckConstraint(
            "remaining_qty >= 0 AND remaining_qty <= opened_qty",
            name="ck_strategy_ownership_remaining_qty",
        ),
        CheckConstraint(
            "reserved_qty >= 0 AND reserved_qty <= opened_qty",
            name="ck_strategy_ownership_reserved_qty",
        ),
        CheckConstraint(
            "closed_for_roll_qty >= 0 AND closed_for_roll_qty <= opened_qty",
            name="ck_strategy_ownership_closed_for_roll_qty",
        ),
        CheckConstraint("direction IN ('LONG', 'SHORT')", name="ck_strategy_ownership_direction"),
        Index(
            "uq_strategy_ownership_active",
            text("COALESCE(account_id, -1)"),
            "symbol",
            unique=True,
            postgresql_where=text("released_at IS NULL"),
        ),
        Index("ix_strategy_ownership_instance_symbol", "instance_id", "symbol"),
    )


class StrategyStateEvent(Base):
    """IR/CODE 实例结构化状态事件（append-only，设计 §8.1/§8.3）。

    ``seq`` 按实例单调递增、跨重启不重置；唯一键保证重试写同 seq 幂等。
    ``BAR_EVALUATED`` 默认不落库（写放大），由运行时按开关决定。
    """

    __tablename__ = "strategy_state_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    severity: Mapped[str] = mapped_column(String(8), nullable=False, default="INFO")
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    bar_close_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    symbol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rule_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    timeframe: Mapped[str | None] = mapped_column(String(8), nullable=True)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("instance_id", "seq", name="uq_strategy_state_events_instance_seq"),
        CheckConstraint(
            "severity IN ('INFO', 'WARNING', 'ERROR', 'CRITICAL')",
            name="ck_strategy_state_events_severity",
        ),
        CheckConstraint("schema_version >= 1", name="ck_strategy_state_events_schema_version"),
        Index("ix_strategy_state_events_instance_ts", "instance_id", "ts"),
        Index("ix_strategy_state_events_instance_symbol_ts", "instance_id", "symbol", "ts"),
        Index("ix_strategy_state_events_instance_rule_ts", "instance_id", "rule_id", "ts"),
        Index("ix_strategy_state_events_instance_type_ts", "instance_id", "event_type", "ts"),
    )


class StrategyOrderIntent(Base):
    """OrderIntent 唯一活动表（设计 §6 / INV-MIG-04）。

    - ``intent_key`` 幂等：同一信号重复创建返回既有记录，不重复下单；
    - 活动唯一索引 ``(instance_id, symbol, action, COALESCE(account_id,-1))
      WHERE status IN ('PENDING','EXECUTING','UNKNOWN')``；
    - **没有 TTL 列**：``execution_open_ts`` 就是 PENDING 的硬截止（下一根执行
      bar 开盘），v1 不产生 EXPIRED；旧 ``strategy_pending_signals`` 在
      migration 中已归档重命名，不存在双写。
    """

    __tablename__ = "strategy_order_intents"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    intent_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    intent_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rule_id: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(8), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_lots: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # B-02 P2：resting LIMIT 生命周期字段；旧行/普通 next_open 为 NEXT_OPEN + NULL。
    # PENDING=等待首根执行 bar 提交；EXECUTING=已挂/部分成交；终态沿用 intent 状态；
    # TTL 到期/主动撤单/换月撤单由 CANCELLED + cancel_reason 区分。
    order_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="NEXT_OPEN", server_default="NEXT_OPEN")
    limit_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    ttl_bars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ttl_remaining: Mapped[int | None] = mapped_column(Integer, nullable=True)
    client_order_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # CODE ``ctx.open`` 的绝对止损/止盈价随 intent 落库，供报单与
    # 保护单链路重放/审计；IR 的相对 stop/take 不写在这里。
    stop_loss_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    take_profit_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # CTP-C：产生该 intent 的 bar 来源（LIVE=ctp/tq_fallback；SIM=tq）。
    # 可空仅用于 migration 前历史行/回测；LIVE 活动 OPEN 由运行期保证有值。
    bar_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    signal_bar_close_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    signal_bar_close: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    signal_timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    execution_timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    execution_open_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    cancel_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    order_ids: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint("action IN ('OPEN', 'CLOSE', 'CANCEL')", name="ck_strategy_intents_action"),
        CheckConstraint("direction IN ('LONG', 'SHORT')", name="ck_strategy_intents_direction"),
        CheckConstraint("quantity_mode IN ('RISK', 'FIXED', 'ALL')", name="ck_strategy_intents_quantity_mode"),
        CheckConstraint(
            "status IN ('PENDING', 'EXECUTING', 'EXECUTED', 'CANCELLED', 'REJECTED', 'SUPERSEDED', 'UNKNOWN')",
            name="ck_strategy_intents_status",
        ),
        CheckConstraint("requested_lots IS NULL OR requested_lots > 0", name="ck_strategy_intents_requested_lots"),
        CheckConstraint(
            "bar_source IS NULL OR bar_source IN ('ctp', 'tq', 'tq_fallback')",
            name="ck_strategy_intents_bar_source",
        ),
        CheckConstraint("order_kind IN ('NEXT_OPEN', 'RESTING_LIMIT')", name="ck_strategy_intents_order_kind"),
        CheckConstraint("limit_price IS NULL OR limit_price > 0", name="ck_strategy_intents_limit_price"),
        CheckConstraint(
            "((ttl_bars IS NULL OR ttl_bars > 0) AND (ttl_remaining IS NULL OR ttl_remaining >= 0))",
            name="ck_strategy_intents_ttl_bounds",
        ),
        CheckConstraint(
            "order_kind = 'NEXT_OPEN' OR ("
            "action = 'OPEN' AND limit_price IS NOT NULL AND limit_price > 0 "
            "AND ttl_bars IS NOT NULL AND ttl_bars > 0 "
            "AND ttl_remaining IS NOT NULL AND ttl_remaining >= 0 "
            "AND client_order_id IS NOT NULL)",
            name="ck_strategy_intents_resting_fields",
        ),
        Index(
            "uq_strategy_intent_active",
            "instance_id",
            "symbol",
            "action",
            text("COALESCE(account_id, -1)"),
            unique=True,
            postgresql_where=text("status IN ('PENDING', 'EXECUTING', 'UNKNOWN')"),
        ),
        Index("ix_strategy_intents_instance_status", "instance_id", "status"),
        Index(
            "uq_strategy_intents_client_order_id",
            "instance_id",
            "client_order_id",
            unique=True,
            postgresql_where=text("client_order_id IS NOT NULL"),
        ),
        Index(
            "ix_strategy_intents_pending_open_ts",
            "execution_open_ts",
            postgresql_where=text("status = 'PENDING'"),
        ),
    )


# ---------------------------------------------------------------- 信号与订单
class Signal(Base):
    """信号记录（含被拒绝的，风控有效性的证据）。"""

    __tablename__ = "signals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    signal_id: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    strength: Mapped[Decimal] = mapped_column(RATIO, nullable=False, default=Decimal("1"))
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    rejected_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (Index("ix_signals_instance_ts", "instance_id", "ts"),)


class Order(Base):
    """订单全生命周期（对应 domain Order 聚合根）。"""

    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("trade_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    signal_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    offset: Mapped[str] = mapped_column(String(16), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    price_type: Mapped[str] = mapped_column(String(8), nullable=False)
    limit_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    filled_quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    avg_fill_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # CTP 报单定位三件套：OrderRef 是会话内递增数字，
    # 与本地 order_id 完全无关；旧会话订单撤单也依赖这里保存的 FrontID/SessionID。
    order_ref: Mapped[str | None] = mapped_column(String(16), nullable=True)
    front_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 保护单参数：提交订单时落库，网关重启/断线补拉后仍能
    # 恢复 _protective 内存映射并在成交时重建 OCO（P0）。
    # 全部可空：旧订单/外部终端订单没有这些参数。
    stop_loss_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    take_profit_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    trailing_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    trail_distance: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    # 柜台报单时间/交易日（P2）：原样保存 CTP InsertTime / TradingDay 字符串，
    # 不做日期拼接或时区转换（InsertTime 只是 HH:MM:SS，没有日期；7x24 的
    # TradingDay 还可能是虚拟交易日）。本地 created_at 仍是接收/建单时间。
    # 旧行/外部订单可能为空，API 必须接受 NULL。
    broker_insert_time: Mapped[str | None] = mapped_column(String(64), nullable=True)
    broker_trading_day: Mapped[str | None] = mapped_column(String(8), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_orders_quantity"),
        CheckConstraint("filled_quantity >= 0 AND filled_quantity <= quantity", name="ck_orders_filled"),
        Index("ix_orders_instance_status", "instance_id", "status"),
    )


class OrderAmendIntent(Base):
    """改单单飞租约：同一订单同一时刻只允许一个 amend。

    互斥必须由数据库保证（api_dashboard 可能多 worker/多进程），进程内锁无效：

    - 部分唯一索引 ``uq_order_amend_intents_active`` 只约束 ``status='ACTIVE'``
      的行 → 并发 INSERT 只有一个能成功，冲突方返回 409 ``ORDER_AMEND_IN_PROGRESS``；
    - 行保留终态（REPLACED / CANCEL_NOT_CONFIRMED / TERMINAL / FAILED）
      便于追溯，不影响后续抢占；
    - ``expires_at`` 是进程崩溃的兜底：下一次抢占先用条件 UPDATE 把过期
      ACTIVE 行置 EXPIRED，再 INSERT，最长阻塞一个租约周期。
    """

    __tablename__ = "order_amend_intents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("trade_accounts.id", ondelete="SET NULL"), nullable=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    new_signal_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        # 普通唯一键无法只约束 ACTIVE 行，必须部分唯一索引（同 trades P1）。
        Index(
            "uq_order_amend_intents_active",
            "order_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
        Index("ix_order_amend_intents_order_created", "order_id", "created_at"),
    )


class Trade(Base):
    """成交回报（append-only，来自柜台，不可篡改）。

    trade_id 是柜台成交唯一号（CTP TradeID），用于幂等落库：
    重启补拉/重复对账/网络重发不得重复插入。
    trade_date 原样保存 CTP TradeDate（YYYYMMDD），与 TradeTime 组合
    构造成交时间，避免跨零点时用“收到当天”补日期。
    唯一约束为 (account_id, trade_id)：CTP TradeID 只在账户会话内唯一，
    多账号可能出现相同 TradeID。成交落库契约要求账号归属非空；不再保留按
    ``trade_id`` 去重的 NULL 账号历史索引。
    """

    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_pk: Mapped[int] = mapped_column(ForeignKey("orders.id"), nullable=False)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("trade_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    price: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    commission: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    trade_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    trade_date: Mapped[str | None] = mapped_column(String(8), nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_trades_quantity"),
        UniqueConstraint("account_id", "trade_id", name="uq_trades_account_trade_id"),
    )


class Position(Base):
    """持仓快照（按实例 × 合约；由 trades 推导，可重建）。"""

    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    avg_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (UniqueConstraint("instance_id", "contract", name="uq_positions_instance_contract"),)


# ---------------------------------------------------------------- 风控与记账
class RiskEvent(Base):
    """风控触发与熔断记录（append-only）。"""

    __tablename__ = "risk_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(8), nullable=False)  # RiskSeverity
    instance_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class DailyPnl(Base):
    """实例 × 账号 × 日期 盈亏流水。

    多账号下同一实例切换账号时不得把 A/B 的盈亏混算；account_id 为空的
    历史行是迁移时无法从订单唯一推断归属的旧数据（显式保留，不参与
    按账号查询）。
    """

    __tablename__ = "daily_pnl"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("trade_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    realized: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    unrealized: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    equity: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("account_id", "instance_id", "date", name="uq_daily_pnl_account_instance_date"),
        # PostgreSQL 普通唯一键不约束 NULL——历史 account_id IS NULL
        # 的行需部分唯一索引，防止并发重复写入同一 instance/date。
        Index(
            "uq_daily_pnl_instance_date_null_account",
            "instance_id",
            "date",
            unique=True,
            postgresql_where=text("account_id IS NULL"),
        ),
    )


class Settlement(Base):
    """期货公司结算单导入与对账结果。

    自动快照 source 为 ``ctp:<account_id>``；手工导入可为空 account_id
    （历史/来源无法归属时显式保留 NULL，不参与按账号查询）。

    ``settlement_positions`` 是结算单原始持仓留档（contract/direction/
    quantity/avg_price），用于以后重算。历史行 NULL 表示 ``source_missing``
    （当时未留存明细，禁止回填伪造）；新导入即使无持仓也写 ``[]``。
    """

    __tablename__ = "settlements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("trade_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)  # simnow / broker / ...
    diff_summary: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # NULL = source_missing（旧行无原始持仓）；新导入写 [] 或明细列表。
    settlement_positions: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB, nullable=True)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("account_id", "date", "source", name="uq_settlements_account_date_source"),
        # 同上，NULL account_id 的历史结算行需部分唯一索引兜底。
        Index(
            "uq_settlements_date_source_null_account",
            "date",
            "source",
            unique=True,
            postgresql_where=text("account_id IS NULL"),
        ),
    )


class SettlementDocument(Base):
    """结算单原文与结构化板块（与 settlements 一对一）。

    ``raw_text`` 只允许 DB/后端访问，不进任何 API 响应（``_row_to_dict`` 的
    泛序列化也不会触及本表）。旧结算行没有 document 行，由详情接口推导
    ``legacy_missing``，不迁移回填、不伪造原文。

    ``sections`` 固定 schema（``sections_version=1``）：funds/cash_flows/
    trades/closes/positions/position_summary/delivery；三态见
    ``application/settlement/sections.py``。``parse_status`` 检查
    parsed/partial/raw_missing/snapshot_only。
    """

    __tablename__ = "settlement_documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    settlement_id: Mapped[int] = mapped_column(ForeignKey("settlements.id", ondelete="CASCADE"), nullable=False)
    raw_format: Mapped[str | None] = mapped_column(String(16), nullable=True)  # ctp_text | csv
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    raw_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sections: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    sections_version: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default=text("1"))
    parse_status: Mapped[str] = mapped_column(String(16), nullable=False)
    parse_warnings: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    parsed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        UniqueConstraint("settlement_id", name="uq_settlement_documents_settlement_id"),
        # Base 命名约定 ``ck_%(table_name)s_%(constraint_name)s`` 生成
        # ``ck_settlement_documents_status``，与迁移显式名一致。
        CheckConstraint(
            "parse_status IN ('parsed','partial','raw_missing','snapshot_only')",
            name="status",
        ),
        Index(
            "ix_settlement_documents_sha",
            "raw_sha256",
            postgresql_where=text("raw_sha256 IS NOT NULL"),
        ),
    )


# 结算单自动拉取作业状态（设计 §5）。终态只允许
# SUCCESS/EMPTY/EXHAUSTED/CANCELLED；可重试失败回 PENDING（不设 FAILED 行状态）。
SETTLEMENT_FETCH_STATUSES = (
    "PENDING",
    "CLAIMED",
    "SUCCESS",
    "EMPTY",
    "EXHAUSTED",
    "CANCELLED",
)
# 入队来源：schedule=定时/窗口、restart=启动补拉、login=登录补拉、manual=预留。
SETTLEMENT_FETCH_TRIGGERS = ("schedule", "restart", "login", "manual")


class SettlementFetchJob(Base):
    """柜台正式结算单拉取作业（DB 租约队列）。

    边界（docs/agents/settlement-fetch-design.md §5）：只存调度元数据，
    **不得**含原文、客户号、密码/AuthCode；原文只落
    ``settlement_documents.raw_text``。唯一键 ``(account_id, trading_day,
    source)`` 即幂等键；``PENDING/CLAIMED`` 由 fetcher 的
    ``FOR UPDATE SKIP LOCKED`` + lease 推进，终态不被租约/重试覆盖。

    ``window_deadline`` 在入队时按账号 ``ctp_session_profile`` 固定为精确
    窗口截止（STANDARD 主窗 23:00 / 次日补拉 09:20；DAY_ONLY 次日 09:30；
    SIMNOW_7X24 不建 job），不随后续触发延长；过窗由窗口关闭扫描收敛为
    ``EMPTY`` 或 ``EXHAUSTED``。

    ``ctp_session_profile`` 是入队时的窗口归属快照：账号 profile 从
    STANDARD 切到 DAY_ONLY（或反向）后，再次入队若发现 profile 不同，会按
    新 profile 重写 ``next_attempt_at``/``window_deadline``，避免旧 PENDING
    作业的窗口与实际服务时间不符而变成死 job。
    """

    __tablename__ = "settlement_fetch_jobs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # 账号删除即级联删除作业：结算单不再有归属账号，绝不写 account_id=NULL 新行。
    account_id: Mapped[int] = mapped_column(ForeignKey("trade_accounts.id", ondelete="CASCADE"), nullable=False)
    # 归属交易日（CST 自然日）；与结算单内日期/柜台 TradingDay 做等值校验。
    trading_day: Mapped[date] = mapped_column(Date, nullable=False)
    # 入队时的账号 CTP 服务窗口 profile（STANDARD / SIMNOW_7X24 / DAY_ONLY）。
    # 用于识别 window_deadline 所属 profile；profile 切换后入队会重写窗口。
    ctp_session_profile: Mapped[str] = mapped_column(
        String(16), nullable=False, default="STANDARD", server_default="STANDARD"
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="ctp", server_default="ctp")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING", server_default="PENDING")
    # 登录补拉=10，定时/启动=0；越小越先 claim（ORDER BY priority DESC）。
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=6, server_default=text("6"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=text("now()")
    )
    window_deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    trigger: Mapped[str] = mapped_column(
        "trigger",
        String(16),
        nullable=False,
        default="schedule",
        server_default="schedule",
    )
    # 有限枚举（见 application/settlement/fetch.py::ERROR_*）；终态必须非空。
    last_error_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 截断到 256 字；不含原文/凭证（INV-S3-01）。
    last_error_msg: Mapped[str | None] = mapped_column(String(256), nullable=True)
    settlement_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    raw_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    raw_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=text("now()"),
    )

    __table_args__ = (
        UniqueConstraint(
            "account_id",
            "trading_day",
            "source",
            name="uq_settlement_fetch_jobs",
        ),
        CheckConstraint(f"status IN ({_sql_in(SETTLEMENT_FETCH_STATUSES)})", name="status"),
        CheckConstraint(f"trigger IN ({_sql_in(SETTLEMENT_FETCH_TRIGGERS)})", name="trigger"),
        # 登录补拉 priority=10 优先；窗口内按入队错峰的 next_attempt_at 依次 claim。
        Index(
            "ix_settlement_fetch_jobs_due",
            "status",
            text("priority DESC"),
            "next_attempt_at",
        ),
    )


# ---------------------------------------------------------------- 回测
class BacktestRun(Base):
    """回测任务（参数快照引用，保证可复现）。"""

    __tablename__ = "backtest_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("web_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    strategy_id: Mapped[str] = mapped_column(String(64), nullable=False)
    param_version: Mapped[int] = mapped_column(Integer, nullable=False)
    universe: Mapped[list] = mapped_column(JSONB, nullable=False)
    interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    start_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    request: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    report: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    trades: Mapped[list[BacktestTrade]] = relationship(back_populates="run", cascade="all, delete-orphan")


class BacktestTrade(Base):
    """回测成交明细。"""

    __tablename__ = "backtest_trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_pk: Mapped[int] = mapped_column(ForeignKey("backtest_runs.id", ondelete="CASCADE"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    offset: Mapped[str] = mapped_column(String(16), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    price: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    commission: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    # 逐笔成本披露（旧任务/测试夹具为 NULL，不填 0 冒充）。
    slippage_cost: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    fee_detail: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    pnl: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    run: Mapped[BacktestRun] = relationship(back_populates="trades")

    __table_args__ = (Index("ix_backtest_trades_run_ts", "run_pk", "ts"),)


# ---------------------------------------------------------------- 保护单（止损/止盈）
class ProtectiveOrder(Base):
    """平台级保护单（M4-G 止损/止盈；止损与止盈共用状态机）。

    保护单只减仓，不直接开仓；移动止损由 trade_gateway 更新 trail_reference/
    trigger_price，并在触发后通过对应账号的 ExecutionService 平仓。
    """

    __tablename__ = "protective_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    protective_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("web_users.id", ondelete="CASCADE"), nullable=False, index=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("trade_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    instance_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    position_direction: Mapped[str] = mapped_column(String(8), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    trigger_price: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    trigger_when: Mapped[str] = mapped_column(String(4), nullable=False)  # LTE/GTE
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    trailing_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="NONE")
    trail_distance: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    trail_reference: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    oco_group: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ARMED", index=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")
    # 换月迁移（INV-ROLL-8）：新单回指计划与被替换的旧单；旧单保留历史行。
    roll_plan_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    roll_source_protective_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # CTP-D（设计 §8.3）：触发成功时记录所用行情来源与触发报价时间；
    # 仅触发成功写，未触发/历史行保持 NULL。tq_fallback 只允许 reduce-only。
    trigger_quote_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    trigger_quote_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 真实 orders.order_id（首个成交/已提交订单）；多轮/分批订单按
    # signal_id=protective-{protective_id} 查询。历史行可能存过 signal 值。
    executed_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_protective_orders_quantity"),
        CheckConstraint("trigger_price > 0", name="ck_protective_orders_trigger_price"),
        CheckConstraint(
            "trigger_quote_source IS NULL OR trigger_quote_source IN ('ctp', 'tq_fallback')",
            name="ck_protective_orders_trigger_quote_source",
        ),
        Index("ix_protective_orders_owner_status", "owner_id", "status"),
        Index("ix_protective_orders_account_status", "account_id", "status"),
    )


# ---------------------------------------------------------------- 换月计划
# 只落领域契约与持久化；检测/执行/API 在其它模块实现。
# 状态集合必须与设计 §6.2 一致；终态 = COMPLETED / MANUAL_REQUIRED / CANCELLED。
ROLL_PLAN_STATUSES = (
    "DETECTED",
    "PRECHECK_BLOCKED",
    "PRECHECK_OK",
    "WAITING_EXEC_BAR",
    "PROTECTIVE_SUSPENDING",
    "CLOSE_SUBMITTED",
    "CLOSE_PARTIAL",
    "CLOSE_FILLED",
    "OPEN_SUBMITTED",
    "OPEN_PARTIAL",
    "OPEN_FILLED",
    "PROTECTIVE_REBUILDING",
    "PROTECTIVE_REBUILT",
    "COMPLETED",
    "MANUAL_REQUIRED",
    "CANCELLED",
)
ROLL_PLAN_TERMINAL_STATUSES = ("COMPLETED", "MANUAL_REQUIRED", "CANCELLED")
ROLL_LEG_STATUSES = (
    "PENDING",
    "SUBMITTED",
    "PARTIAL",
    "FILLED",
    "REJECTED",
    "CANCELLED",
    "FAILED",
)
ROLL_LEG_GROUPS = ("STRATEGY", "MANUAL")
ROLL_LEG_TYPES = (
    "CLOSE_OLD",
    "OPEN_NEW",
    "PROTECTIVE_CANCEL",
    "PROTECTIVE_REBUILD",
)


class RollPlan(Base):
    """换月计划（设计 §6.1）：一次"该账号该品种旧合约→新合约"的持久化计划。

    不变量：
    - 部分唯一索引 ``(account_id, symbol, old_contract, new_contract)`` 只覆盖
      非终态；重复检测/重复请求必须复用同一计划（INV-ROLL-2）；
    - ``close_filled <= planned_qty``、``open_filled + reduced_qty <= planned_qty``
      （数量勾稽，INV-ROLL-4）；
    - 账号/用户删除走级联（与 protective_orders 一致）；审计仍保留在 audit_log。
    """

    __tablename__ = "roll_plans"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    plan_id: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("web_users.id", ondelete="CASCADE"), nullable=False, index=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("trade_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    old_contract: Mapped[str] = mapped_column(String(32), nullable=False)
    new_contract: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    trigger_source: Mapped[str] = mapped_column(String(24), nullable=False)
    abnormal_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="DETECTED", index=True)
    ownership_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    planned_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    strategy_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    manual_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    external_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    cost_unknown_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    reduced_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    close_filled: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    open_filled: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    cost_basis_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    cost_basis_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    event_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 16:30 判定时目标执行 bar 可能尚未可知，允许为空；执行器补齐。
    target_exec_bar_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint(f"status IN ({_sql_in(ROLL_PLAN_STATUSES)})", name="status"),
        CheckConstraint(
            "trigger_source IN ('validated_event', 'live_preopen', 'manual', 'backtest')",
            name="trigger_source",
        ),
        CheckConstraint(
            "ownership_kind IN ('STRATEGY', 'MANUAL', 'MIXED')",
            name="ownership_kind",
        ),
        CheckConstraint("direction IN ('LONG', 'SHORT')", name="direction"),
        CheckConstraint(
            "planned_qty >= 0 AND strategy_qty >= 0 AND manual_qty >= 0 "
            "AND external_qty >= 0 AND cost_unknown_qty >= 0 AND reduced_qty >= 0",
            name="quantities",
        ),
        CheckConstraint("external_qty <= manual_qty", name="external_le_manual"),
        CheckConstraint(
            "close_filled >= 0 AND close_filled <= planned_qty",
            name="close_filled",
        ),
        CheckConstraint(
            "open_filled >= 0 AND open_filled + reduced_qty <= planned_qty",
            name="open_filled",
        ),
        CheckConstraint("attempts >= 0", name="attempts"),
        Index(
            "uq_roll_plans_active",
            "account_id",
            "symbol",
            "old_contract",
            "new_contract",
            unique=True,
            postgresql_where=text("status NOT IN ('COMPLETED', 'MANUAL_REQUIRED', 'CANCELLED')"),
        ),
        Index(
            "ix_roll_plans_owner_status_detected",
            "owner_id",
            "status",
            text("detected_at DESC"),
        ),
    )


class RollLeg(Base):
    """换月腿（设计 §6.1）：平旧/开新/撤旧保护/重建保护的计划与成交累计。

    ``unique(plan_id, leg_group, leg_type, contract, seq)``：OCO 多保护单靠
    ``seq`` 区分；``filled_qty <= quantity`` 由 DB 与应用双重保证。
    """

    __tablename__ = "roll_legs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("roll_plans.id", ondelete="CASCADE"), nullable=False, index=True)
    leg_group: Mapped[str] = mapped_column(String(16), nullable=False)
    leg_type: Mapped[str] = mapped_column(String(24), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    filled_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    cost_basis_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    cost_basis_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    protective_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        UniqueConstraint("plan_id", "leg_group", "leg_type", "contract", "seq", name="uq_roll_legs_identity"),
        CheckConstraint(f"leg_group IN ({_sql_in(ROLL_LEG_GROUPS)})", name="leg_group"),
        CheckConstraint(f"leg_type IN ({_sql_in(ROLL_LEG_TYPES)})", name="leg_type"),
        CheckConstraint(f"status IN ({_sql_in(ROLL_LEG_STATUSES)})", name="leg_status"),
        CheckConstraint("direction IN ('LONG', 'SHORT')", name="leg_direction"),
        CheckConstraint("quantity > 0", name="leg_quantity"),
        CheckConstraint("filled_qty >= 0 AND filled_qty <= quantity", name="leg_filled"),
        CheckConstraint("seq >= 0", name="leg_seq"),
        CheckConstraint("attempts >= 0", name="leg_attempts"),
    )


# ---------------------------------------------------------------- 人工平仓任务（F-10）
# 只落契约与持久化；执行器（claim/attempt/成交汇总）在执行器模块实现。
# 状态集合必须与设计 §3 一致：任务/leg/attempt 三层状态机，任务唯一索引只覆盖
# 活跃态，终态行保留以便审计与结果查询。
MANUAL_CLOSE_TASK_STATUSES = (
    "PENDING",
    "RUNNING",
    "RETRY_WAIT",
    "MANUAL_REQUIRED",
    "COMPLETED",
    "CANCELLED",
)
MANUAL_CLOSE_ACTIVE_TASK_STATUSES = ("PENDING", "RUNNING", "RETRY_WAIT")
MANUAL_CLOSE_LEG_STATUSES = (
    "PLANNED",
    "READY",
    "SUBMITTING",
    "ACTIVE",
    "PARTIAL",
    "FILLED",
    "RETRY_WAIT",
    "MANUAL_REQUIRED",
    "CANCELLED",
)
MANUAL_CLOSE_ATTEMPT_STATUSES = (
    "PUBLISHING",
    "SUBMITTED",
    "FILLED",
    "PARTIAL",
    "REJECTED",
    "UNKNOWN",
)
MANUAL_CLOSE_PLAN_STATES = ("UNPLANNED", "PLANNED")

# 任务数量列（设计 §12.1 指定 numeric(18,4)；与订单 QTY 的 20,4 不同，
# 避免改变既有订单表精度语义）。
MC_QTY = Numeric(18, 4)


class ManualCloseTask(Base):
    """人工平仓异步任务（F-10）：一次用户平仓请求 = 一个可恢复任务。

    不变量：
    - 同一 ``account_id + contract + position_direction`` 最多一个活跃任务
      （部分唯一索引，只覆盖 PENDING/RUNNING/RETRY_WAIT）；
    - ``client_request_id`` 全局唯一，双击/网络重试返回同一 task；
    - ``total_planned <= requested_quantity``、``total_filled <= total_planned``；
    - ``deadline_at`` 从创建起算（含 WAIT 时间），到点由执行器转人工。
    """

    __tablename__ = "manual_close_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    client_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("trade_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # 创建时快照：账号可能被删除/转移，任务归属仍按创建者隔离查询。
    owner_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    close_direction: Mapped[str] = mapped_column(String(8), nullable=False)
    position_direction: Mapped[str] = mapped_column(String(8), nullable=False)
    # 用户原始 offset：UNPLANNED 任务首次实时查询后必须按显式桶
    # 规划，不能靠 legs/audit 反推。旧行默认 CLOSE。
    requested_offset: Mapped[str] = mapped_column(String(16), nullable=False, default="CLOSE", server_default="CLOSE")
    requested_quantity: Mapped[Decimal] = mapped_column(MC_QTY, nullable=False)
    price_type: Mapped[str] = mapped_column(String(8), nullable=False)
    limit_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    plan_state: Mapped[str] = mapped_column(String(16), nullable=False, default="UNPLANNED")
    total_planned: Mapped[Decimal] = mapped_column(MC_QTY, nullable=False, default=Decimal("0"))
    total_filled: Mapped[Decimal] = mapped_column(MC_QTY, nullable=False, default=Decimal("0"))
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    retryable_failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    wait_round_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result_remaining: Mapped[Decimal | None] = mapped_column(MC_QTY, nullable=True)
    result_remaining_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    broker_snapshot_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("requested_quantity > 0", name="requested"),
        CheckConstraint(
            "total_planned >= 0 AND total_planned <= requested_quantity",
            name="planned",
        ),
        CheckConstraint(
            "total_filled >= 0 AND total_filled <= total_planned",
            name="filled",
        ),
        # INV-F10-04：活跃任务唯一。account_id 为 NULL 的历史任务不参与互斥
        # （PostgreSQL NULL 不冲突），创建流程已拒绝无账号任务。
        Index(
            "uq_manual_close_tasks_active",
            "account_id",
            "contract",
            "position_direction",
            unique=True,
            postgresql_where=text("status IN ('PENDING','RUNNING','RETRY_WAIT')"),
        ),
        Index("ix_manual_close_tasks_status_next_retry", "status", "next_retry_at"),
        Index("ix_manual_close_tasks_account_created", "account_id", "created_at"),
    )


class ManualCloseLeg(Base):
    """任务拆单腿（F-10）：SHFE 先昨后今，非 SHFE 单 CLOSE 腿。

    legs 一旦有 attempt 禁止重写计划；只能减少/转移（执行器负责）。
    ``last_signal_id`` 由执行器在首次提交时写入，格式 ``f10-{task[:8]}-L{leg_no}``。
    """

    __tablename__ = "manual_close_legs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("manual_close_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    leg_no: Mapped[int] = mapped_column(Integer, nullable=False)
    offset: Mapped[str] = mapped_column(String(16), nullable=False)
    planned_quantity: Mapped[Decimal] = mapped_column(MC_QTY, nullable=False)
    filled_quantity: Mapped[Decimal] = mapped_column(MC_QTY, nullable=False, default=Decimal("0"))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="PLANNED")
    current_attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_signal_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        UniqueConstraint("task_id", "leg_no", name="uq_manual_close_legs_task_leg"),
        CheckConstraint("planned_quantity > 0", name="planned"),
        CheckConstraint(
            "filled_quantity >= 0 AND filled_quantity <= planned_quantity",
            name="filled",
        ),
    )


class ManualCloseAttempt(Base):
    """任务报单尝试（F-10 协调/审计表，不是成交账本）。

    完整追价轮次仍从 ``orders`` 按 ``signal_id`` 查询；本表只记录每次任务级
    attempt 的主订单与幂等键。``idempotency_key`` 唯一是出口幂等的第三道闸
    （直接执行前必须显式 claim）。
    """

    __tablename__ = "manual_close_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("manual_close_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    leg_id: Mapped[int] = mapped_column(
        ForeignKey("manual_close_legs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    signal_id: Mapped[str] = mapped_column(String(32), nullable=False)
    round_id: Mapped[str] = mapped_column(String(16), nullable=False)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PUBLISHING")
    requested_quantity: Mapped[Decimal] = mapped_column(MC_QTY, nullable=False)
    filled_quantity: Mapped[Decimal] = mapped_column(MC_QTY, nullable=False, default=Decimal("0"))
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("leg_id", "attempt_no", name="uq_manual_close_attempts_leg_attempt"),
        # INV-F10-05：同一 leg 最多一个未决 attempt。PUBLISHING=已写记录未提交；
        # SUBMITTED=已交柜台未终态；UNKNOWN=结果未知。PARTIAL 是已解析的部分
        # 成交态，不参与互斥（否则无法为剩余量创建下一 attempt）。
        Index(
            "uq_manual_close_attempts_leg_unresolved",
            "leg_id",
            unique=True,
            postgresql_where=text("status IN ('PUBLISHING','SUBMITTED','UNKNOWN')"),
        ),
        CheckConstraint("attempt_no > 0", name="attempt_no"),
        CheckConstraint("requested_quantity > 0", name="requested"),
        CheckConstraint(
            "filled_quantity >= 0 AND filled_quantity <= requested_quantity",
            name="filled",
        ),
    )


# ---------------------------------------------------------------- 审计
class AuditLog(Base):
    """参数切换、风控修改、手工干预（append-only）。"""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


# ---------------------------------------------------------------- 交易指令投递（DB Outbox）
ORDER_OUTBOX_STATUSES = (
    "PENDING",
    "CLAIMED",
    "PUBLISHED",
    "ACKED",
    "REJECTED",
    "EXPIRED",
    "CANCELLED",
    "DEAD",
)
ORDER_OUTBOX_SOURCES = ("MANUAL", "STRATEGY", "ROLL", "MANUAL_CLOSE")
# outbox 承载的指令种类（ORDER=下单，CANCEL=撤单）。
ORDER_OUTBOX_COMMAND_TYPES = ("ORDER", "CANCEL")


class OrderOutbox(Base):
    """交易指令 DB outbox：业务事务内的投递信封。

    不变量（docs/agents/order-outbox-design.md §4/§5）：
    - ``outbox_id`` / ``idempotency_key`` 全局唯一；``order_id`` 与订单占位公式
      ``f"{instance_id}-{idempotency_key}"`` 一致；
    - 非终态行永不删除，只有终态且 ``terminal_at`` 超过保留期才可清理；
    - 状态迁移只允许 §5.1 定义写者，服务层条件 UPDATE 必须带当前状态/lease；
    - 不设到 ``orders`` 的 FK：outbox 先于订单占位行存在。

    扩展：``command_type`` 区分下单/撤单。CANCEL 行以
    ``target_order_id`` 的在途部分唯一索引作为幂等边界；``idempotency_key``
    是撤单指令键（不写 ``orders``），业务列（contract/direction/offset/
    quantity）从目标订单复制，满足既有 NOT NULL 约束。
    """

    __tablename__ = "order_outbox"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    outbox_id: Mapped[str] = mapped_column(String(36), nullable=False)
    # ORDER（默认，历史行沿用）/ CANCEL；CHECK 保证 CANCEL 必有 target。
    command_type: Mapped[str] = mapped_column(String(16), nullable=False, default="ORDER", server_default="ORDER")
    target_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 预留：客户端请求幂等键（此处只建列/唯一索引，不暴露 API 字段）。
    client_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    leg_no: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    leg_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default=text("1"))
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    # producer 必须写非空；账号删除后 SET NULL，行保留为 DEAD/人工处理。
    account_id: Mapped[int | None] = mapped_column(ForeignKey("trade_accounts.id", ondelete="SET NULL"), nullable=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    signal_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    offset: Mapped[str] = mapped_column(String(16), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload_version: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default=text("1"))
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING", server_default="PENDING")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=text("now()")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_ack_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    terminal_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
        server_default=text("now()"),
    )

    __table_args__ = (
        UniqueConstraint("outbox_id", name="uq_order_outbox_id"),
        UniqueConstraint("idempotency_key", name="uq_order_outbox_idem"),
        CheckConstraint(f"status IN ({_sql_in(ORDER_OUTBOX_STATUSES)})", name="status"),
        CheckConstraint(f"source IN ({_sql_in(ORDER_OUTBOX_SOURCES)})", name="source"),
        CheckConstraint(
            f"command_type IN ({_sql_in(ORDER_OUTBOX_COMMAND_TYPES)})",
            name="command_type",
        ),
        # CANCEL 行必须指向目标订单；ORDER 行不得带 target（防语义混用）。
        CheckConstraint(
            "(command_type = 'ORDER' AND target_order_id IS NULL) OR "
            "(command_type = 'CANCEL' AND target_order_id IS NOT NULL)",
            name="cancel_target",
        ),
        CheckConstraint("quantity > 0", name="qty"),
        CheckConstraint("attempt_count >= 0", name="attempt"),
        CheckConstraint(
            "leg_no >= 0 AND leg_count >= 1 AND leg_no < leg_count",
            name="leg",
        ),
        CheckConstraint("account_id IS NULL OR account_id > 0", name="account"),
        Index(
            "ix_order_outbox_dispatch",
            "status",
            "next_attempt_at",
            postgresql_where=text("status IN ('PENDING','PUBLISHED','CLAIMED')"),
        ),
        Index(
            "ix_order_outbox_ack_wait",
            "last_published_at",
            postgresql_where=text("status = 'PUBLISHED'"),
        ),
        Index("ix_order_outbox_account_status", "account_id", "status", "created_at"),
        Index(
            "ix_order_outbox_batch",
            "batch_id",
            "leg_no",
            postgresql_where=text("batch_id IS NOT NULL"),
        ),
        Index("ix_order_outbox_source_status", "source", "status", "created_at"),
        Index(
            "ix_order_outbox_expires",
            "expires_at",
            postgresql_where=text("status IN ('PENDING','PUBLISHED','CLAIMED')"),
        ),
        # 同一订单最多一个在途撤单指令（并发重复撤单返回既有行）。
        Index(
            "uq_order_outbox_cancel_active",
            "target_order_id",
            unique=True,
            postgresql_where=text("command_type = 'CANCEL' AND status IN ('PENDING','CLAIMED','PUBLISHED')"),
        ),
        Index(
            "ix_order_outbox_target_order",
            "target_order_id",
            "created_at",
            postgresql_where=text("target_order_id IS NOT NULL"),
        ),
        # 预留：非空 client_request_id 全局唯一（此处只建列/索引）。
        Index(
            "uq_order_outbox_client_request",
            "client_request_id",
            unique=True,
            postgresql_where=text("client_request_id IS NOT NULL"),
        ),
    )


__all__ = [
    "Instrument",
    "InstrumentCostProfile",
    "Strategy",
    "StrategyVersion",
    "StrategyInstance",
    "StrategyLog",
    "Signal",
    "Order",
    "OrderAmendIntent",
    "Trade",
    "Position",
    "RiskEvent",
    "DailyPnl",
    "Settlement",
    "SettlementDocument",
    "SettlementFetchJob",
    "BacktestRun",
    "BacktestTrade",
    "AuditLog",
    "OrderOutbox",
    "TradeAccount",
    "WebUser",
    "UserQuota",
    "ProtectiveOrder",
    "RollPlan",
    "RollLeg",
    "ManualCloseTask",
    "ManualCloseLeg",
    "ManualCloseAttempt",
]


# ---------------------------------------------------------------- 交易账号（M3-e）
class TradeAccount(Base):
    """CTP/SimNow 交易账号（凭证加密存储，Fernet——见 common/crypto）。

    多账号 + 单激活：trade_gateway/strategy_core 用激活账号连接；
    手动与自动下单共用（单一交易出口，M3-e2）。
    """

    __tablename__ = "trade_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("web_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    broker_id: Mapped[str] = mapped_column(String(16), nullable=False, default="9999")
    # B-014：显式账号环境（LIVE/SIM/UNKNOWN）。默认 UNKNOWN → 出口按 LIVE
    # fail-closed；只有用户显式选择 SIM 才放行无 live_enabled 的手动单。
    environment: Mapped[str] = mapped_column(String(8), nullable=False, default="UNKNOWN", server_default="UNKNOWN")
    # 账号级 CTP 服务窗口 profile（STANDARD / SIMNOW_7X24 / DAY_ONLY）。
    # 由 md_gateway 与 trade_gateway 共用（窗口外不建连/不重连）；不参与交易
    # 环境/权限判定；默认 STANDARD。
    ctp_session_profile: Mapped[str] = mapped_column(
        String(16), nullable=False, default="STANDARD", server_default="STANDARD"
    )
    user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    encrypted_password: Mapped[str] = mapped_column(Text, nullable=False)
    app_id: Mapped[str] = mapped_column(String(32), nullable=False, default="simnow_client_test")
    encrypted_auth_code: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 账号级认证开关：true（默认，SimNow 等）时 AppID/AuthCode 必填；
    # false（NSight 等不看穿式认证柜台）时允许为空。开关只决定录入校验，
    # 连接仍走 ReqAuthenticate 并发送实际值（空值即空串），不按 BrokerID 猜测。
    auth_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    md_front: Mapped[str] = mapped_column(String(128), nullable=False)
    trade_front: Mapped[str] = mapped_column(String(128), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)  # 连接测试结果
    last_test_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_test_msg: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("broker_id", "user_id", "trade_front", name="uq_trade_accounts_broker_user_front"),
        CheckConstraint(
            "environment IN ('LIVE','SIM','UNKNOWN')",
            name="ck_trade_accounts_environment",
        ),
        CheckConstraint(
            "ctp_session_profile IN ('STANDARD','SIMNOW_7X24','DAY_ONLY')",
            name="ck_trade_accounts_ctp_session_profile",
        ),
        Index("ix_trade_accounts_active", "is_active"),
    )


# ---------------------------------------------------------------- Web 工作台用户（P0 鉴权）
class WebUser(Base):
    """Web 工作台登录用户（P0 鉴权；单管理员自托管，预留 role 字段）。

    密码只存 pbkdf2 哈希（common/security）——与 trade_accounts（CTP 柜台
    凭证，Fernet 可逆加密）是两套体系：柜台密码要能解密回连，登录密码必须
    不可逆。
    """

    __tablename__ = "web_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="admin")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    live_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # R-22：默认策略副本 seed 审计标记（只增不改；删除副本不清空）。
    default_strategy_seeded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class UserQuota(Base):
    """用户资源配额（M4-F-1；管理员可调整，未建行时使用默认值）。"""

    __tablename__ = "user_quotas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("web_users.id", ondelete="CASCADE"), nullable=False, unique=True)
    max_strategies: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    max_versions_per_strategy: Mapped[int] = mapped_column(Integer, nullable=False, default=50)
    max_instances: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    max_live_instances: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    max_daily_backtests: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    max_symbols_per_instance: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )


# ---------------------------------------------------------------- 用户偏好（指标参数等，per-user 服务端持久化）
class UserPreference(Base):
    """用户偏好（当前：指标参数；后续可扩展主题/默认周期等）。

    per-user 服务端持久化——换设备/浏览器也能同步（localStorage 只在本机）。
    JSON 存 preferences，键值对（如 indicator_params）。
    """

    __tablename__ = "user_preferences"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("web_users.id", ondelete="CASCADE"), nullable=False)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (UniqueConstraint("user_id", "key", name="uq_user_preferences_user_key"),)


# Rolling Universe ORM 模型拆到独立模块控制 models.py 行数；此处 re-export。
UniverseSnapshot = _universe_models.UniverseSnapshot
UniverseSnapshotItem = _universe_models.UniverseSnapshotItem
StrategyInstanceUniverse = _universe_models.StrategyInstanceUniverse
StrategyInstanceUniverseApplication = _universe_models.StrategyInstanceUniverseApplication
StrategyInstanceUniverseRelease = _universe_models.StrategyInstanceUniverseRelease

# Trade Guard ORM 模型拆到独立模块控制 models.py 行数；此处 re-export。
AccountTradeGuard = _trade_guard_models.AccountTradeGuard
TradeControl = _trade_guard_models.TradeControl
TradeOrderAttempt = _trade_guard_models.TradeOrderAttempt
TradeGuardEventAck = _trade_guard_models.TradeGuardEventAck
ContractMaster = _contract_master_models.ContractMaster
