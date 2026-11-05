"""ORM 模型：14 张表（对齐技术设计文档第 8 章）+ web_users（P0 鉴权）。

约定：
- 所有金额/价格用 Numeric，禁止 float
- 事件表（trades/risk_events/audit_log）append-only，只插入不更新
- 时间列一律 timestamptz，默认 UTC
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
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
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base

# 通用精度
MONEY = Numeric(20, 8)  # 价格/金额
QTY = Numeric(20, 4)  # 手数（整数语义，Decimal 承载）
RATIO = Numeric(10, 6)  # 比例/回撤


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
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("symbol", "contract", name="uq_instruments_symbol_contract"),
        CheckConstraint("multiplier > 0", name="ck_instruments_multiplier"),
        CheckConstraint("tick_size > 0", name="ck_instruments_tick_size"),
        CheckConstraint("margin_rate > 0 AND margin_rate <= 1", name="ck_instruments_margin_rate"),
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
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    versions: Mapped[list[StrategyVersion]] = relationship(
        back_populates="strategy", cascade="all, delete-orphan", order_by="StrategyVersion.version"
    )


class StrategyVersion(Base):
    """不可变参数档位版本链（只增不改）。"""

    __tablename__ = "strategy_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    strategy_pk: Mapped[int] = mapped_column(
        ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    params: Mapped[dict] = mapped_column(JSONB, nullable=False)
    code: Mapped[str | None] = mapped_column(Text, nullable=True)
    code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    params_schema: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    changelog: Mapped[str | None] = mapped_column(Text, nullable=True)
    backtest_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    strategy: Mapped[Strategy] = relationship(back_populates="versions")

    __table_args__ = (
        UniqueConstraint("strategy_pk", "version", name="uq_strategy_versions_strategy_version"),
        CheckConstraint("version >= 1", name="ck_strategy_versions_version"),
    )


class StrategyInstance(Base):
    """运行实例 = 策略版本 + 运行模式 + 资金切片。"""

    __tablename__ = "strategy_instances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("web_users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    strategy_pk: Mapped[int] = mapped_column(
        ForeignKey("strategies.id", ondelete="CASCADE"), nullable=False
    )
    strategy_version_pk: Mapped[int | None] = mapped_column(
        ForeignKey("strategy_versions.id", ondelete="CASCADE"), nullable=True
    )
    param_version: Mapped[int] = mapped_column(Integer, nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="SHADOW")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="STOPPED")
    subscriptions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    state: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    capital_slice: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    slice_peak: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    daily_pnl: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    last_bar_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint("capital_slice > 0", name="ck_strategy_instances_slice"),
        CheckConstraint("slice_peak >= capital_slice", name="ck_strategy_instances_peak"),
    )


class StrategyLog(Base):
    """策略运行日志（用户 on_bar/on_start 的日志、恢复事件）。"""

    __tablename__ = "strategy_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="INFO")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (Index("ix_strategy_logs_instance_ts", "instance_id", "ts"),)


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
    # CTP 报单定位三件套（Wave 1-A M3）：OrderRef 是会话内递增数字，
    # 与本地 order_id 完全无关；旧会话订单撤单也依赖这里保存的 FrontID/SessionID。
    order_ref: Mapped[str | None] = mapped_column(String(16), nullable=True)
    front_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 保护单参数（Wave 1）：提交订单时落库，网关重启/断线补拉后仍能
    # 恢复 _protective 内存映射并在成交时重建 OCO（P0-2）。
    # 全部可空：旧订单/外部终端订单没有这些参数。
    stop_loss_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    take_profit_price: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    trailing_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    trail_distance: Mapped[Decimal | None] = mapped_column(MONEY, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_orders_quantity"),
        CheckConstraint("filled_quantity >= 0 AND filled_quantity <= quantity", name="ck_orders_filled"),
        Index("ix_orders_instance_status", "instance_id", "status"),
    )


class Trade(Base):
    """成交回报（append-only，来自柜台，不可篡改）。

    trade_id 是柜台成交唯一号（CTP TradeID），用于幂等落库：
    重启补拉/重复对账/网络重发不得重复插入（Wave 1-A M16）。
    trade_date 原样保存 CTP TradeDate（YYYYMMDD），与 TradeTime 组合
    构造成交时间，避免跨零点时用“收到当天”补日期。
    唯一约束为 (account_id, trade_id)：CTP TradeID 只在账户会话内唯一，
    多账号可能出现相同 TradeID。另以部分唯一索引 ``uq_trades_legacy_trade_id``
    保证 ``account_id IS NULL`` 的历史/兼容行仍按 trade_id 去重（普通唯一键
    对 NULL 不生效）。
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
        # P1-1：account_id 为空的历史/兼容成交，仍要按 trade_id 幂等。
        # 普通多列唯一键对 NULL 不生效（NULL != NULL），必须用部分唯一索引。
        Index(
            "uq_trades_legacy_trade_id",
            "trade_id",
            unique=True,
            postgresql_where=text("trade_id IS NOT NULL AND account_id IS NULL"),
        ),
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
    severity: Mapped[str] = mapped_column(String(8), nullable=False)  # P0/P1/P2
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
    )


class Settlement(Base):
    """期货公司结算单导入与对账结果。

    自动快照 source 为 ``ctp:<account_id>``；手工导入可为空 account_id
    （历史/来源无法归属时显式保留 NULL，不参与按账号查询）。
    """

    __tablename__ = "settlements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int | None] = mapped_column(
        ForeignKey("trade_accounts.id", ondelete="SET NULL"), nullable=True, index=True
    )
    date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)  # simnow / broker / ...
    diff_summary: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    __table_args__ = (
        UniqueConstraint("account_id", "date", "source", name="uq_settlements_account_date_source"),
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
    run_pk: Mapped[int] = mapped_column(
        ForeignKey("backtest_runs.id", ondelete="CASCADE"), nullable=False
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    contract: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    offset: Mapped[str] = mapped_column(String(16), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    price: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    commission: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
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
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("web_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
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
    triggered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    executed_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_protective_orders_quantity"),
        CheckConstraint("trigger_price > 0", name="ck_protective_orders_trigger_price"),
        Index("ix_protective_orders_owner_status", "owner_id", "status"),
        Index("ix_protective_orders_account_status", "account_id", "status"),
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


__all__ = [
    "Instrument",
    "Strategy",
    "StrategyVersion",
    "StrategyInstance",
    "StrategyLog",
    "Signal",
    "Order",
    "Trade",
    "Position",
    "RiskEvent",
    "DailyPnl",
    "Settlement",
    "BacktestRun",
    "BacktestTrade",
    "AuditLog",
    "TradeAccount",
    "WebUser",
    "UserQuota",
    "ProtectiveOrder",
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
    user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    encrypted_password: Mapped[str] = mapped_column(Text, nullable=False)
    app_id: Mapped[str] = mapped_column(String(32), nullable=False, default="simnow_client_test")
    encrypted_auth_code: Mapped[str] = mapped_column(Text, nullable=False, default="")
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
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class UserQuota(Base):
    """用户资源配额（M4-F-1；管理员可调整，未建行时使用默认值）。"""

    __tablename__ = "user_quotas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("web_users.id", ondelete="CASCADE"), nullable=False, unique=True
    )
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
