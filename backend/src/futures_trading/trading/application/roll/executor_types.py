"""实盘换月执行器的共享类型、模块级常量与纯函数 helper。

从 ``executor`` 原样搬出；主模块、mixin 与测试统一从这里导入，避免把类型与
时间/日历 helper 留在运行时 facade 模块。``RollOrderBlocked``/``RollAccountState``/
``RollExecutionDeps``/``RollExecutionReport`` 与全部 ``AUDIT_*``/``RISK_*`` 常量
的权威定义在此，``roll`` 包根继续对外导出同名符号。

``_ExecutorBase`` 是各 handler mixin 的类级依赖声明（仅签名，无实现）；mixin
不定义 ``__init__`` / ``super()``，依赖属性与跨 mixin 方法统一在此声明。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument import Exchange
from futures_trading.common.order_contract import Direction, Offset
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.risk_severity import RiskSeverity

from ....common.beijing_time import now_cst, to_cst
from ....common.instrument_registry import get_instrument
from ....common.market_data_dto import Tick
from ....common.trading_calendar import TradingCalendarError, is_trading_day
from ....common.types import Quantity
from ...domain.roll_policy import (
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_LEG_TYPE_CLOSE_OLD,
    ROLL_LEG_TYPE_OPEN_NEW,
    ROLL_LEG_TYPE_PROTECTIVE_CANCEL,
    ROLL_LEG_TYPE_PROTECTIVE_REBUILD,
)
from ...infrastructure.ctp.ctp_session_profile import (
    ctp_session_profile_or_default,
    trade_connection_allowed,
)
from ...infrastructure.persistence.database import Database
from ...infrastructure.persistence.models import (
    ProtectiveOrder,
    RollLeg,
    RollPlan,
    StrategyPositionOwnership,
)
from ...infrastructure.trading_sessions import is_tradable, static_sessions
from ..execution import (
    BrokerPositionSnapshot,
    ExecutionResult,
    read_broker_positions,
)

TERMINAL_STATUSES = ("COMPLETED", "MANUAL_REQUIRED", "CANCELLED")
# 订单终态（与 trade_gateway.FINISHED_ORDER_STATUSES 同口径）。
ORDER_TERMINAL_STATUSES = frozenset({"FILLED", "CANCELLED", "REJECTED"})
# 集合竞价归入 session 起点（08:55/20:55/09:25），真正可下单要等 5 分钟后的
# 连续竞价开盘（09:00/21:00/09:30）；设计 §4.3 明确集合竞价不下单。
EXEC_WINDOW_OPEN_OFFSET = timedelta(minutes=5)
# 行情/快照不可用风险事件限频窗口（设计 §11：超 300s 写 P1）。
DEFER_RISK_WINDOW_SECONDS = 300

AUDIT_CLOSE_SUBMITTED = "roll.close_submitted"
AUDIT_CLOSE_FILLED = "roll.close_filled"
AUDIT_OPEN_SUBMITTED = "roll.open_submitted"
AUDIT_OPEN_FILLED = "roll.open_filled"
AUDIT_PROTECTIVE_MIGRATED = "roll.protective_migrated"
AUDIT_PROTECTIVE_REBUILT = "roll.protective_rebuilt"
AUDIT_OWNERSHIP_MIGRATED = "roll.ownership_migrated"
AUDIT_COMPLETED = "roll.completed"
AUDIT_MANUAL_REQUIRED = "roll.manual_required"
AUDIT_CANCELLED = "roll.cancelled"
AUDIT_DEFERRED = "roll.deferred"
AUDIT_RETRY = "roll.retry"
AUDIT_MANUAL_RESOLVE = "roll.manual_resolve"

RISK_MANUAL_REQUIRED = "ROLL_MANUAL_REQUIRED"
RISK_PARTIAL_STUCK = "ROLL_PARTIAL_STUCK"
RISK_PROTECTIVE_REBUILD_FAILED = "ROLL_PROTECTIVE_REBUILD_FAILED"
RISK_OWNERSHIP_CONFLICT = "ROLL_OWNERSHIP_CONFLICT"
RISK_QUOTE_UNAVAILABLE = "ROLL_QUOTE_UNAVAILABLE"
RISK_OVERFILL = "ROLL_OVERFILL"
RISK_COST_UNKNOWN = "ROLL_COST_UNKNOWN"
RISK_REDUCED = "ROLL_REDUCED_BY_POSITION_LIMIT"
RISK_EXEC_BAR_MISSED = "ROLL_EXEC_BAR_MISSED"
RISK_RETAINED = "ROLL_RETAINED_SKIPPED"

REASON_PROTECTIVE_MIGRATED = "ROLL_PROTECTIVE_MIGRATED"
REASON_PARTIAL_STUCK = "ROLL_PARTIAL_STUCK"
REASON_EXEC_BAR_MISSED = "ROLL_EXEC_BAR_MISSED"

SubmitFn = Callable[[OrderCommand], Awaitable[ExecutionResult]]
TickProvider = Callable[[str, int | None], Tick | None]
SnapshotReader = Callable[[int], Awaitable[BrokerPositionSnapshot]]
WindowCheck = Callable[[str, str, datetime], bool]


class RollOrderBlocked(Exception):
    """换月订单被 trade_gateway 的风控/行情/幂等门拦截。

    ``retryable``：True 表示延后重试（行情/对账/R-10 等），False 表示
    需要人工处置（权限撤销等）。
    """

    def __init__(self, reason: str, retryable: bool = True) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


@dataclass(frozen=True)
class RollAccountState:
    """执行期账号门控视图（来自 trade_gateway 的 GatewaySession）。"""

    account_id: int
    active: bool
    retained: bool
    reconciled: bool
    resync_complete: bool
    profile: str = "STANDARD"


@dataclass
class RollExecutionDeps:
    """执行依赖注入；生产由 trade_gateway 装配，测试用 fake。"""

    accounts: Mapping[int, RollAccountState]
    submit: SubmitFn
    tick_provider: TickProvider
    now: Callable[[], datetime] = now_cst
    broker_snapshot: SnapshotReader = read_broker_positions
    in_window: WindowCheck | None = None
    # 交易所价格范围校验：``(account_id, symbol, contract, price) -> bool|None``；
    # None 表示"报价不可用"（延后重试），False 才是价格不合法。
    price_validator: Callable[[int, str, str, Decimal], bool | None] | None = None
    max_attempts: int = 3
    # 订单长时间非终态（已对账完成）→ 转人工；默认 15 分钟。
    order_stuck_seconds: float = 900.0


@dataclass
class RollExecutionReport:
    """单轮执行摘要（供进程日志/测试断言）。"""

    advanced: list[str] = field(default_factory=list)
    deferred: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)


def _naive_local(moment: datetime) -> datetime:
    """统一成 naive 北京本地时间（``is_tradable`` 要求 naive）。"""
    if moment.tzinfo is None:
        return moment
    return to_cst(moment).replace(tzinfo=None)


def _as_local(moment: datetime) -> datetime:
    """统一成带 Asia/Shanghai 的 aware 时间（落库/比较口径）。"""
    return to_cst(moment)


def _symbol_of(contract: str) -> str:
    return "".join(ch for ch in contract if not ch.isdigit())


def _symbol_is_shfe_like(symbol: str) -> bool:
    """SHFE/INE 需拆平今/平昨；元数据缺失 fail-closed 视为 True。"""
    try:
        instrument = get_instrument(symbol)
    except KeyError:
        return True
    return instrument.exchange in (Exchange.SHFE, Exchange.INE)


def _tick_size(symbol: str) -> Decimal:
    try:
        instrument = get_instrument(symbol)
    except KeyError:
        return Decimal("1")
    return Decimal(str(instrument.tick_size))


def _next_exec_bar(symbol: str, now: datetime, *, include_current: bool = False) -> datetime:
    """事件后第一个可交易时段的执行 bar（session 起点 + 5 分钟）。

    只用交易日历 + 品种静态 session，不读 DB/网络行情；日历不可用时抛
    ``TradingCalendarError``，调用方必须 fail-closed 延后（不猜测）。
    ``include_current=True`` 用于计划首次确定目标 bar（当前处于交易时段则
    立即）；顺延/错过时用 False，严格返回下一个时段起点，避免空转。
    """
    moment = _naive_local(now).replace(second=0, microsecond=0)
    if include_current and is_tradable(symbol, moment) and _trading_day_ok(moment):
        return _as_local(moment)
    sessions = static_sessions(symbol)
    if not sessions:
        raise TradingCalendarError(f"品种 {symbol} 缺少交易时段定义")
    for day_offset in range(0, 8):
        day = (moment + timedelta(days=day_offset)).date()
        for session in sorted(sessions, key=lambda item: item.start):
            candidate = datetime.combine(day, session.start) + EXEC_WINDOW_OPEN_OFFSET
            if candidate <= moment:
                continue
            if session.start >= dtime(20, 0):
                # 夜盘属于下一交易日；用下一交易日判定节假日，避免节前夜盘误判。
                trade_day = _next_trading_day_safe(day)
                if not _is_trading_day_safe(trade_day):
                    continue
            elif not _is_trading_day_safe(day):
                continue
            return _as_local(candidate)
    raise TradingCalendarError(f"未来 8 天没有 {symbol} 的可交易时段")


def _is_trading_day_safe(day: Any) -> bool:
    try:
        return is_trading_day(day)
    except TradingCalendarError:
        return False


def _trading_day_ok(moment: datetime) -> bool:
    """当前时刻是否落在交易日（夜盘按自然日；凌晨夜盘自然日仍是交易日）。"""
    return _is_trading_day_safe(moment.date())


def _next_trading_day_safe(day: Any) -> Any:
    from ....common.trading_calendar import next_trading_day  # noqa: PLC0415 - 延迟导入交易日历，避免模块级循环导入

    try:
        return next_trading_day(day)
    except TradingCalendarError:
        return day


def _default_in_window(symbol: str, profile: str, now: datetime) -> bool:
    """执行窗口：交易日 + 账号 CTP 交易窗口 + 精确 session（半开区间）。"""
    moment = _naive_local(now)
    if not _trading_day_ok(moment):
        return False
    parsed = ctp_session_profile_or_default(profile)
    if not trade_connection_allowed(parsed, moment):
        return False
    return is_tradable(symbol, moment)


_LEG_TYPE_CODE = {
    ROLL_LEG_TYPE_CLOSE_OLD: "c",
    ROLL_LEG_TYPE_OPEN_NEW: "o",
    ROLL_LEG_TYPE_PROTECTIVE_CANCEL: "pc",
    ROLL_LEG_TYPE_PROTECTIVE_REBUILD: "pr",
}
_OFFSET_CODE = {
    Offset.CLOSE_TODAY: "t",
    Offset.CLOSE_YESTERDAY: "y",
    Offset.CLOSE: "g",
    Offset.OPEN: "o",
}


def order_signal_id(plan_id: str, leg: RollLeg, offset: Offset | None = None) -> str:
    """订单 ``signal_id``：由 plan/腿/offset 派生且 ≤32 字符（INV-ROLL-12）。

    必须包含 leg_type 与 offset：同组 close/open（或平今/平昨）共用 seq 时
    不能撞幂等键。
    """
    group = "s" if leg.leg_group == ROLL_LEG_GROUP_STRATEGY else "m"
    type_code = _LEG_TYPE_CODE.get(leg.leg_type, "x")
    offset_code = _OFFSET_CODE.get(offset, "") if offset is not None else ""
    base = f"{plan_id}:{group}{leg.seq}{type_code}{offset_code}"
    return base[:32]


class _ExecutorBase:
    """``RollExecutor`` 各 mixin 的类级依赖声明（仅签名，无实现）。

    多继承下同名成员若一处用 ``Callable`` 属性、另一处用方法，mypy 会判基类
    定义不一致；因此跨 mixin 方法统一用与实现一致的 stub 方法声明，属性亦
    集中在此。mixin 不定义 ``__init__`` / ``super()``。
    """

    deps: RollExecutionDeps
    _defer_log_at: dict[tuple[str, str], datetime]
    _fill_qty: dict[int, Decimal]
    _fill_notional: dict[int, Decimal]
    _instance_ids: dict[str, str | None]
    _leg_order_status: dict[int, list[str]]

    def _db(self) -> Database:
        raise NotImplementedError

    def _in_window(self, symbol: str, profile: str, now: datetime) -> bool:
        raise NotImplementedError

    async def _account_state(self, plan: RollPlan) -> RollAccountState | None:
        raise NotImplementedError

    async def _snapshot(self, plan: RollPlan) -> BrokerPositionSnapshot | None:
        raise NotImplementedError

    async def _rolling_ownership(self, plan: RollPlan) -> StrategyPositionOwnership | None:
        raise NotImplementedError

    async def _protective_rows(self, protective_ids: Sequence[str]) -> dict[str, ProtectiveOrder]:
        raise NotImplementedError

    async def _begin_execution(self, plan: RollPlan) -> None:
        raise NotImplementedError

    async def _sync_plan_filled(self, plan: RollPlan) -> None:
        raise NotImplementedError

    async def _group_fill_avg(self, plan: RollPlan, legs: Sequence[RollLeg], leg_group: str) -> Decimal | None:
        raise NotImplementedError

    def _price_validator(self, plan: RollPlan) -> Callable[[Decimal], bool] | None:
        raise NotImplementedError

    async def _strategy_instance(self, plan: RollPlan) -> str | None:
        raise NotImplementedError

    async def _reconcile_legs(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        raise NotImplementedError

    def _leg_order_active(self, leg: RollLeg) -> bool:
        raise NotImplementedError

    def _order_command(
        self,
        plan: RollPlan,
        leg: RollLeg,
        *,
        instance_id: str,
        direction: Direction,
        offset: Offset,
        quantity: Quantity,
    ) -> OrderCommand:
        raise NotImplementedError

    async def _submit(
        self, command: OrderCommand, plan: RollPlan, leg: RollLeg
    ) -> tuple[ExecutionResult | None, str | None, bool]:
        raise NotImplementedError

    async def _remember_leg_order(self, leg: RollLeg, command: OrderCommand, error: str) -> None:
        raise NotImplementedError

    async def _migrate_ownership(self, plan: RollPlan, legs: list[RollLeg]) -> None:
        raise NotImplementedError

    async def _failed_attempt(self, plan: RollPlan, leg: RollLeg, error: str, *, kind: str) -> str:
        raise NotImplementedError

    async def _restore_old_protectives(self, plan: RollPlan, legs: Sequence[RollLeg]) -> None:
        raise NotImplementedError

    async def _overfill(self, plan: RollPlan, leg: RollLeg, total: Decimal) -> None:
        raise NotImplementedError

    async def _mark_manual(
        self,
        plan: RollPlan,
        reason: str,
        *,
        risk_rule: str = RISK_MANUAL_REQUIRED,
        severity: RiskSeverity = RiskSeverity.HIGH,
        keep_rolling: bool = False,
    ) -> None:
        raise NotImplementedError

    async def _risk_if_absent(self, plan: RollPlan, reason: str) -> None:
        raise NotImplementedError

    async def _restore_ownership(self, plan: RollPlan) -> None:
        raise NotImplementedError

    async def _mark_cancelled(self, plan: RollPlan, *, actor: str, reason: str) -> None:
        raise NotImplementedError

    async def _update_plan(self, plan_id: str, **fields: Any) -> None:
        raise NotImplementedError

    async def _update_leg(self, leg_id: int, **fields: Any) -> None:
        raise NotImplementedError

    async def _finish_leg(self, leg: RollLeg, *, status: str, error: str | None = None) -> None:
        raise NotImplementedError

    async def _finish_leg_by_id(self, leg_id: int, *, status: str, protective_id: str | None = None) -> None:
        raise NotImplementedError

    async def _set_status(self, plan: RollPlan, status: str) -> None:
        raise NotImplementedError

    async def _defer(
        self,
        plan_id: str,
        reason: str,
        *,
        risk: tuple[str, RiskSeverity] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        raise NotImplementedError

    async def _audit(self, plan: RollPlan, action: str, reason: str, *, dedup: str, **extra: Any) -> None:
        raise NotImplementedError

    async def _risk(self, plan: RollPlan, rule: str, severity: RiskSeverity, reason: str, **extra: Any) -> None:
        raise NotImplementedError
