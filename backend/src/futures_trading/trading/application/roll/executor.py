"""实盘换月执行器（Wave RC-G2）：驱动 ``roll_plans`` 状态机并落地成交。

边界（设计 §6.2/§7/§8/§9/§10/§11）：
- 只消费 RC-G1 已落库的计划/腿，不生成新计划；所有订单经注入的 ``submit``
  （trade_gateway 的 ``_AccountRouter.execute``）走既有唯一交易出口。
- 执行时点：``WAITING_EXEC_BAR`` 等到事件后第一个可交易执行 bar 的 ``open``，
  **不在 16:30 收盘后立即下单**；错过目标 bar 只顺延，不补历史 bar。
- 顺序硬约束：撤旧保护 → 平旧全部成交 → 开新 → 价差重建保护 → ownership 迁移。
  旧腿未全成前绝不发开新单（INV-ROLL-3）。
- 失败复用普通开/平仓风险处理：有限重试（``max_attempts``），超限转
  ``MANUAL_REQUIRED`` 并恢复旧保护单；不无限市价追单。
- 幂等/重启：腿/订单/审计/风险事件均可重复执行；订单 ``signal_id`` 由
  ``plan_id`` 派生且 ≤32 字符；重启后先按腿已挂订单收敛成交，不重复下单。
- 账号隔离：计划/腿/订单/审计/风险事件全部带 ``account_id``。
- 本批不接成本模型：不伪造手续费/``roll_cost``（RC-D 负责）。

所有写库操作都重新打开事务，避免在下单等待期间长时间占用 DB 连接。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select, update

from futures_trading.common.instrument import Exchange
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.risk_severity import RiskSeverity

from ....common.beijing_time import now_cst, to_cst
from ....common.instrument_registry import get_instrument
from ....common.market_data_dto import Tick
from ....common.order_dto import OrderCommand
from ....common.trading_calendar import TradingCalendarError, is_trading_day
from ....common.types import ZERO, Price, Quantity
from ...domain.roll_policy import (
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_LEG_TYPE_CLOSE_OLD,
    ROLL_LEG_TYPE_OPEN_NEW,
    ROLL_LEG_TYPE_PROTECTIVE_CANCEL,
    ROLL_LEG_TYPE_PROTECTIVE_REBUILD,
    ROLL_STATUS_MANUAL_REQUIRED,
    ROLL_STATUS_WAITING_EXEC_BAR,
    migrate_trigger_price,
)
from ...infrastructure.ctp.ctp_session_profile import (
    ctp_session_profile_or_default,
    trade_connection_allowed,
)
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import (
    Order,
    ProtectiveOrder,
    RollLeg,
    RollPlan,
    StrategyPositionOwnership,
    TradeAccount,
)
from ...infrastructure.trading_sessions import is_tradable, static_sessions
from ..execution import (
    SNAPSHOT_OK,
    BrokerPositionSnapshot,
    ExecutionResult,
    read_broker_positions,
)
from ..risk_protection import (
    cancel_for_roll,
    create_roll_protectives,
    list_roll_protectives,
    restore_for_roll,
)
from .events import _audit_once, _risk_once

logger = logging.getLogger(__name__)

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


def _next_exec_bar(
    symbol: str, now: datetime, *, include_current: bool = False
) -> datetime:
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
    from ....common.trading_calendar import next_trading_day  # noqa: PLC0415 - 避免顶层循环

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


def order_signal_id(
    plan_id: str, leg: RollLeg, offset: Offset | None = None
) -> str:
    """订单 ``signal_id``：由 plan/腿/offset 派生且 ≤32 字符（INV-ROLL-12）。

    必须包含 leg_type 与 offset：同组 close/open（或平今/平昨）共用 seq 时
    不能撞幂等键。
    """
    group = "s" if leg.leg_group == ROLL_LEG_GROUP_STRATEGY else "m"
    type_code = _LEG_TYPE_CODE.get(leg.leg_type, "x")
    offset_code = _OFFSET_CODE.get(offset, "") if offset is not None else ""
    base = f"{plan_id}:{group}{leg.seq}{type_code}{offset_code}"
    return base[:32]


class RollExecutor:
    """单进程（trade_gateway）内的换月执行器；无状态，可重复 run_once。"""

    def __init__(self, deps: RollExecutionDeps) -> None:
        self.deps = deps
        self._defer_log_at: dict[tuple[str, str], datetime] = {}
        # 单轮内记录开新腿的成交均价（重启后从 trades 聚合同口径）。
        # 开新腿累计成交量/成交额（跨多次 execute 调用，均价必须全轮加权）。
        self._fill_qty: dict[int, Decimal] = {}
        self._fill_notional: dict[int, Decimal] = {}
        self._instance_ids: dict[str, str | None] = {}
        # 每条腿关联的所有轮次订单状态（同一 signal 前缀、不同 round_id）。
        self._leg_order_status: dict[int, list[str]] = {}

    # ------------------------------------------------------------ 入口

    async def run_once(self) -> RollExecutionReport:
        report = RollExecutionReport()
        for plan_id in await _active_plan_ids():
            try:
                await self._advance(plan_id, report)
            except Exception as exc:  # noqa: BLE001 - 单计划异常不拖垮其它计划/进程
                logger.exception("换月计划 %s 推进异常: %s", plan_id, exc)
                report.failed.append((plan_id, str(exc)))
                try:
                    await self._defer(plan_id, f"EXCEPTION:{type(exc).__name__}")
                except Exception:  # noqa: BLE001 - 记录失败不得反向中断整轮
                    logger.exception("换月计划 %s 延后记录失败", plan_id)
        return report

    async def _advance(self, plan_id: str, report: RollExecutionReport) -> None:
        for _ in range(8):
            plan, legs = await _load_plan(plan_id)
            if plan is None or plan.status in TERMINAL_STATUSES:
                return
            if await self._reconcile_legs(plan, legs):
                return
            status = plan.status
            if status in ("DETECTED", "PRECHECK_OK"):
                await self._set_status(plan, ROLL_STATUS_WAITING_EXEC_BAR)
                continue
            handler: Callable[[Any, list[RollLeg]], Awaitable[bool]]
            if status == ROLL_STATUS_WAITING_EXEC_BAR:
                handler = self._handle_waiting
            elif status in ("PROTECTIVE_SUSPENDING",):
                handler = self._handle_protective
            elif status in ("CLOSE_SUBMITTED", "CLOSE_PARTIAL"):
                handler = self._handle_close
            elif status in ("CLOSE_FILLED", "OPEN_SUBMITTED", "OPEN_PARTIAL"):
                handler = self._handle_open
            elif status in ("OPEN_FILLED", "PROTECTIVE_REBUILDING"):
                handler = self._handle_rebuild
            elif status == "PROTECTIVE_REBUILT":
                handler = self._handle_finish
            else:
                logger.warning("换月计划 %s 处于未知状态 %s，跳过", plan_id, status)
                return
            progressed = await handler(plan, legs)
            final, _ = await _load_plan(plan_id)
            if final is not None and final.status == "COMPLETED":
                if plan_id not in report.completed:
                    report.completed.append(plan_id)
            elif (
                final is not None
                and final.status == ROLL_STATUS_MANUAL_REQUIRED
                and plan_id not in report.manual
            ):
                report.manual.append(plan_id)
            if not progressed:
                return
            report.advanced.append(plan_id)

    # ------------------------------------------------------------ 状态 1：等执行 bar

    async def _handle_waiting(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        account = await self._account_state(plan)
        if account is None:
            await self._defer(plan.plan_id, "ACCOUNT_NOT_CONNECTED")
            return False
        if not account.active and not account.retained:
            await self._mark_cancelled(plan, actor="system", reason="ACCOUNT_DISABLED")
            return True
        if account.retained:
            # INV-ROLL-6：retained 不自动移仓，只告警；计划保持等待（人工取消/恢复）。
            await self._defer(
                plan.plan_id,
                "RETAINED_ACCOUNT",
                risk=(RISK_RETAINED, RiskSeverity.HIGH),
            )
            return False

        now = self.deps.now()
        target = plan.target_exec_bar_ts
        if target is None:
            try:
                target = _next_exec_bar(plan.symbol, now, include_current=True)
            except TradingCalendarError as exc:
                await self._defer(plan.plan_id, f"CALENDAR_UNAVAILABLE:{exc}")
                return False
            await self._update_plan(plan.plan_id, target_exec_bar_ts=target)
            await self._audit(
                plan,
                AUDIT_DEFERRED,
                "target_exec_bar",
                target_exec_bar_ts=target.isoformat(),
                dedup="target",
            )
            return False
        if _naive_local(now) < _naive_local(target):
            return False

        in_window = self._in_window(plan.symbol, account.profile, now)
        if not in_window:
            # 已错过目标 bar：顺延到下一可交易时段，不补历史 bar（INV-ROLL-22）。
            try:
                nxt = _next_exec_bar(plan.symbol, now)
            except TradingCalendarError as exc:
                await self._defer(plan.plan_id, f"CALENDAR_UNAVAILABLE:{exc}")
                return False
            if _naive_local(nxt) <= _naive_local(target):
                # 仍在目标 bar 窗口内但当前不满足精确 session（如午休），等下一轮。
                await self._defer(plan.plan_id, "OUTSIDE_EXEC_WINDOW")
                return False
            await self._update_plan(
                plan.plan_id, target_exec_bar_ts=nxt, last_error=REASON_EXEC_BAR_MISSED
            )
            await self._risk(
                plan,
                RISK_EXEC_BAR_MISSED,
                RiskSeverity.HIGH,
                f"missed:{target.isoformat()}",
                previous_target=target.isoformat(),
                next_target=nxt.isoformat(),
            )
            await self._audit(
                plan,
                AUDIT_DEFERRED,
                "exec_bar_missed",
                previous_target=target.isoformat(),
                next_target=nxt.isoformat(),
                dedup=f"missed:{target.isoformat()}",
            )
            return False

        if not account.resync_complete:
            await self._defer(plan.plan_id, "RESYNC_INCOMPLETE")
            return False
        if self.deps.tick_provider(plan.old_contract, plan.account_id) is None:
            await self._defer(
                plan.plan_id,
                "QUOTE_UNAVAILABLE",
                risk=(RISK_QUOTE_UNAVAILABLE, RiskSeverity.HIGH),
            )
            return False

        snapshot = await self._snapshot(plan)
        if snapshot is None or snapshot.state != SNAPSHOT_OK:
            state = "missing" if snapshot is None else snapshot.state
            await self._defer(plan.plan_id, f"SNAPSHOT_{state}")
            return False

        remaining = _remaining_close_qty(legs)
        held = _snapshot_direction_qty(
            snapshot, plan.old_contract, Direction(str(plan.direction))
        )
        if held < remaining:
            # 柜台持仓少于计划：归属/数据不一致，不猜测（设计 §5/§11）。
            await self._mark_manual(
                plan,
                "OLD_POSITION_INSUFFICIENT",
                risk_rule=RISK_OWNERSHIP_CONFLICT,
                severity=RiskSeverity.HIGH,
            )
            return True

        if Decimal(plan.strategy_qty) > ZERO:
            ownership = await self._rolling_ownership(plan)
            if ownership is None:
                await self._mark_manual(
                    plan,
                    "OWNERSHIP_MISSING",
                    risk_rule=RISK_OWNERSHIP_CONFLICT,
                    severity=RiskSeverity.HIGH,
                )
                return True

        await self._begin_execution(plan)
        return True

    async def _begin_execution(self, plan: RollPlan) -> None:
        now = self.deps.now()
        async with database.session() as session:
            await session.execute(
                update(RollPlan)
                .where(RollPlan.plan_id == plan.plan_id)
                .values(
                    status="PROTECTIVE_SUSPENDING",
                    started_at=now,
                    attempts=0,
                    target_exec_bar_ts=plan.target_exec_bar_ts,
                )
            )
            if Decimal(plan.strategy_qty) > ZERO:
                ownership = (
                    await session.execute(
                        select(StrategyPositionOwnership).where(
                            StrategyPositionOwnership.account_id == plan.account_id,
                            StrategyPositionOwnership.symbol == plan.symbol,
                            StrategyPositionOwnership.released_at.is_(None),
                        )
                    )
                ).scalar_one_or_none()
                if ownership is not None:
                    ownership.rolling_plan_id = plan.plan_id
                    ownership.closed_for_roll_qty = ZERO
            await _audit_once(
                session,
                action=AUDIT_PROTECTIVE_MIGRATED,
                dedup_key=f"roll:{plan.plan_id}:begin_execution",
                detail={
                    "account_id": plan.account_id,
                    "plan_id": plan.plan_id,
                    "to_status": "PROTECTIVE_SUSPENDING",
                    "rolling": True,
                },
            )

    # ------------------------------------------------------------ 状态 2：撤旧保护

    async def _handle_protective(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        cancel_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_PROTECTIVE_CANCEL]
        if not cancel_legs:
            await self._set_status(plan, "CLOSE_SUBMITTED")
            return True
        rows = await self._protective_rows(
            [str(leg.protective_id) for leg in cancel_legs if leg.protective_id]
        )
        for leg in cancel_legs:
            if leg.status in ("CANCELLED", "FILLED"):
                continue
            row = rows.get(str(leg.protective_id)) if leg.protective_id else None
            if row is None:
                await self._finish_leg(leg, status="CANCELLED", error="PROTECTIVE_NOT_FOUND")
                continue
            if row.status in ("TRIGGERED", "EXECUTING"):
                # 保护单正在平仓：本轮不移仓，等终态后重新评估（设计 §8）。
                await self._defer(
                    plan.plan_id,
                    f"PROTECTIVE_{row.status}",
                    detail={"protective_id": row.protective_id},
                )
                return False
            if row.status == "ARMED":
                try:
                    await cancel_for_roll(
                        row.protective_id,
                        plan_id=plan.plan_id,
                        reason=REASON_PROTECTIVE_MIGRATED,
                    )
                except Exception as exc:  # noqa: BLE001 - 撤单失败必须延后/转人工
                    attempts = int(leg.attempts) + 1
                    await self._update_leg(leg.id, attempts=attempts, error=str(exc))
                    if attempts >= self.deps.max_attempts:
                        await self._mark_manual(
                            plan,
                            f"PROTECTIVE_CANCEL_FAILED:{exc}",
                            risk_rule=RISK_MANUAL_REQUIRED,
                            severity=RiskSeverity.HIGH,
                        )
                        return True
                    await self._defer(plan.plan_id, "PROTECTIVE_CANCEL_FAILED")
                    return False
            await self._finish_leg(
                leg, status="CANCELLED", error=REASON_PROTECTIVE_MIGRATED
            )
        await self._set_status(plan, "CLOSE_SUBMITTED")
        await self._audit(
            plan,
            AUDIT_PROTECTIVE_MIGRATED,
            "protective_cancelled",
            protective_ids=[leg.protective_id for leg in cancel_legs],
            to_status="CLOSE_SUBMITTED",
            dedup="protective_cancelled",
        )
        return True

    # ------------------------------------------------------------ 状态 3/4：平旧

    async def _handle_close(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        close_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD]
        if close_legs and all(
            Decimal(leg.filled_qty) >= Decimal(leg.quantity) for leg in close_legs
        ):
            if plan.status != "CLOSE_FILLED":
                await self._set_status(plan, "CLOSE_FILLED")
                await self._audit(
                    plan,
                    AUDIT_CLOSE_FILLED,
                    "close_filled",
                    close_filled=str(plan.close_filled),
                    dedup="close_filled",
                )
            return True

        snapshot = await self._snapshot(plan)
        if snapshot is None or snapshot.state != SNAPSHOT_OK:
            state = "missing" if snapshot is None else snapshot.state
            await self._defer(plan.plan_id, f"SNAPSHOT_{state}")
            return False

        slices = _close_slices(
            plan,
            close_legs,
            snapshot,
            shfe_like=_symbol_is_shfe_like(plan.symbol),
        )
        if slices is None:
            await self._mark_manual(
                plan,
                "CLOSE_BUCKET_INSUFFICIENT",
                risk_rule=RISK_OWNERSHIP_CONFLICT,
                severity=RiskSeverity.HIGH,
            )
            return True

        strategy_instance = await self._strategy_instance(plan)
        if Decimal(plan.strategy_qty) > ZERO and strategy_instance is None:
            await self._mark_manual(
                plan,
                "OWNERSHIP_MISSING",
                risk_rule=RISK_OWNERSHIP_CONFLICT,
                severity=RiskSeverity.HIGH,
            )
            return True

        for leg, offset, quantity in slices:
            if quantity <= ZERO:
                continue
            if self._leg_order_active(leg):
                await self._defer(plan.plan_id, "ORDER_IN_FLIGHT")
                return False
            command = self._order_command(
                plan,
                leg,
                instance_id=(
                    strategy_instance or "manual"
                    if leg.leg_group == ROLL_LEG_GROUP_STRATEGY
                    else "manual"
                ),
                direction=_close_direction(plan),
                offset=offset,
                quantity=Quantity(quantity),
            )
            result, error, retryable = await self._submit(command, plan, leg)
            if error is not None:
                await self._remember_leg_order(leg, command, error)
                if retryable:
                    await self._defer(plan.plan_id, error)
                    return False
                outcome = await self._failed_attempt(plan, leg, error, kind="close")
                if outcome == "manual":
                    await self._restore_old_protectives(plan, legs)
                    return True
                return False
            assert result is not None
            await self._audit(
                plan,
                AUDIT_CLOSE_SUBMITTED,
                "close_submitted",
                remaining_qty=str(_remaining_close_qty(legs)),
                dedup="close_submitted",
            )
            filled = Decimal(result.filled)
            total = Decimal(leg.filled_qty) + filled
            if total > Decimal(leg.quantity):
                await self._overfill(plan, leg, total)
                return True
            await self._update_leg(
                leg.id,
                filled_qty=total,
                order_id=_order_id_of(command),
                status="FILLED" if total >= Decimal(leg.quantity) else "SUBMITTED",
                error=None,
            )
            leg.filled_qty = total
            if filled <= ZERO:
                outcome = await self._failed_attempt(plan, leg, "NO_FILL", kind="close")
                if outcome == "manual":
                    await self._restore_old_protectives(plan, legs)
                    return True
                return False

        await self._sync_plan_filled(plan)
        remaining = _remaining_close_qty(legs)
        if remaining <= ZERO:
            await self._set_status(plan, "CLOSE_FILLED")
            await self._audit(
                plan,
                AUDIT_CLOSE_FILLED,
                "close_filled",
                close_filled=str(plan.close_filled),
                dedup="close_filled",
            )
            return True
        if Decimal(plan.close_filled) > ZERO:
            await self._set_status(plan, "CLOSE_PARTIAL")
        await self._defer(plan.plan_id, "CLOSE_PARTIAL")
        return False

    # ------------------------------------------------------------ 状态 5/6：开新

    async def _handle_open(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        await self._sync_plan_filled(plan)
        open_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW]
        if not open_legs:
            await self._set_status(plan, "OPEN_FILLED")
            await self._set_status(plan, "PROTECTIVE_REBUILDING")
            return True
        if all(
            Decimal(leg.filled_qty) >= Decimal(leg.quantity)
            or leg.status in ("PARTIAL", "CANCELLED")
            for leg in open_legs
        ):
            if plan.status != "OPEN_FILLED":
                await self._set_status(plan, "OPEN_FILLED")
                await self._audit(
                    plan,
                    AUDIT_OPEN_FILLED,
                    "open_filled",
                    open_filled=str(plan.open_filled),
                    reduced_qty=str(plan.reduced_qty),
                    dedup="open_filled",
                )
                await self._set_status(plan, "PROTECTIVE_REBUILDING")
            return True

        account = await self._account_state(plan)
        if account is None:
            await self._defer(plan.plan_id, "ACCOUNT_NOT_CONNECTED")
            return False
        if not account.reconciled:
            # 开新属非减仓动作：对账未通过一律延后，不绕过 Router 门控。
            await self._defer(plan.plan_id, "RECONCILE_PENDING")
            return False
        if self.deps.tick_provider(plan.new_contract, plan.account_id) is None:
            await self._defer(
                plan.plan_id,
                "QUOTE_UNAVAILABLE",
                risk=(RISK_QUOTE_UNAVAILABLE, RiskSeverity.HIGH),
            )
            return False

        strategy_instance = await self._strategy_instance(plan)
        if Decimal(plan.strategy_qty) > ZERO and strategy_instance is None:
            await self._mark_manual(
                plan,
                "OWNERSHIP_MISSING",
                risk_rule=RISK_OWNERSHIP_CONFLICT,
                severity=RiskSeverity.HIGH,
            )
            return True

        for leg in open_legs:
            if leg.status in ("PARTIAL", "CANCELLED", "FAILED"):
                continue
            remaining = Decimal(leg.quantity) - Decimal(leg.filled_qty)
            if remaining <= ZERO:
                continue
            if self._leg_order_active(leg):
                await self._defer(plan.plan_id, "ORDER_IN_FLIGHT")
                return False
            command = self._order_command(
                plan,
                leg,
                instance_id=(
                    strategy_instance or "manual"
                    if leg.leg_group == ROLL_LEG_GROUP_STRATEGY
                    else "manual"
                ),
                direction=Direction(str(plan.direction)),
                offset=Offset.OPEN,
                quantity=Quantity(remaining),
            )
            result, error, retryable = await self._submit(command, plan, leg)
            if error is not None:
                await self._remember_leg_order(leg, command, error)
                if retryable:
                    await self._defer(plan.plan_id, error)
                    return False
                outcome = await self._failed_attempt(plan, leg, error, kind="open")
                # 有成交的部分腿：不再补开，继续保护重建并最终转人工（§9）。
                if outcome == "partial":
                    break
                return outcome == "manual"
            assert result is not None
            await self._audit(
                plan,
                AUDIT_OPEN_SUBMITTED,
                "open_submitted",
                planned_open_qty=str(
                    sum((Decimal(leg.quantity) for leg in open_legs), ZERO)
                ),
                reduced_qty=str(plan.reduced_qty),
                dedup="open_submitted",
            )
            filled = Decimal(result.filled)
            total = Decimal(leg.filled_qty) + filled
            allowed = Decimal(leg.quantity)
            if total > allowed:
                await self._overfill(plan, leg, total)
                return True
            if result.avg_price is not None and filled > ZERO:
                leg_id = int(leg.id)
                self._fill_qty[leg_id] = self._fill_qty.get(leg_id, ZERO) + filled
                self._fill_notional[leg_id] = self._fill_notional.get(
                    leg_id, ZERO
                ) + filled * Decimal(result.avg_price)
            await self._update_leg(
                leg.id,
                filled_qty=total,
                order_id=_order_id_of(command),
                status="FILLED" if total >= allowed else "SUBMITTED",
                error=None,
            )
            leg.filled_qty = total
            if filled <= ZERO:
                outcome = await self._failed_attempt(plan, leg, "NO_FILL", kind="open")
                if outcome == "partial":
                    break
                return outcome == "manual"

        await self._sync_plan_filled(plan)
        remaining = sum(
            (
                Decimal(leg.quantity) - Decimal(leg.filled_qty)
                for leg in open_legs
                if leg.status not in ("PARTIAL", "CANCELLED", "FAILED")
            ),
            ZERO,
        )
        if remaining <= ZERO:
            await self._set_status(plan, "OPEN_FILLED")
            await self._audit(
                plan,
                AUDIT_OPEN_FILLED,
                "open_filled",
                open_filled=str(plan.open_filled),
                reduced_qty=str(plan.reduced_qty),
                dedup="open_filled",
            )
            await self._set_status(plan, "PROTECTIVE_REBUILDING")
            return True
        if Decimal(plan.open_filled) > ZERO:
            await self._set_status(plan, "OPEN_PARTIAL")
        return False

    # ------------------------------------------------------------ 状态 7：保护单重建

    async def _handle_rebuild(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        accounts_ok = await self._account_state(plan)
        if accounts_ok is None:
            await self._defer(plan.plan_id, "ACCOUNT_NOT_CONNECTED")
            return False
        rebuild_legs = [
            leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_PROTECTIVE_REBUILD
        ]
        if not rebuild_legs:
            await self._set_status(plan, "PROTECTIVE_REBUILT")
            return True

        open_filled = _group_filled(legs, ROLL_LEG_TYPE_OPEN_NEW)
        old_rows = await self._protective_rows(
            [str(leg.protective_id) for leg in rebuild_legs if leg.protective_id]
        )
        specs: list[dict[str, Any]] = []
        failures: list[str] = []
        oco_map: dict[str, str] = {}
        for leg in rebuild_legs:
            old = old_rows.get(str(leg.protective_id)) if leg.protective_id else None
            if old is None:
                failures.append(f"{leg.protective_id}:MISSING")
                continue
            group_filled = open_filled.get(leg.leg_group, ZERO)
            quantity = min(Decimal(leg.quantity), group_filled)
            if quantity <= ZERO:
                # 该组实际未开新仓：旧单随旧仓撤销，不重建。
                await self._finish_leg(leg, status="CANCELLED", error="NO_OPEN_FILL")
                continue
            avg = await self._group_fill_avg(plan, legs, leg.leg_group)
            if avg is None:
                failures.append(f"{leg.protective_id}:COST_UNKNOWN")
                continue
            # P0：校验器必须用 plan 的账号/新合约读报价；无报价是"延后"，
            # 不能当成价格非法（否则含保护单的换月必然裸仓转人工）。
            probe = self.deps.price_validator
            if probe is not None:
                available = probe(
                    int(plan.account_id), plan.symbol, plan.new_contract, avg
                )
                if available is None:
                    await self._defer(
                        plan.plan_id,
                        "PROTECTIVE_QUOTE_UNAVAILABLE",
                        risk=(RISK_QUOTE_UNAVAILABLE, RiskSeverity.HIGH),
                    )
                    return False
            cost_basis = (
                Decimal(leg.cost_basis_price)
                if leg.cost_basis_price is not None
                else None
            )
            if cost_basis is None:
                failures.append(f"{leg.protective_id}:COST_UNKNOWN")
                continue
            migrated = migrate_trigger_price(
                old_trigger_price=Decimal(old.trigger_price),
                old_cost_basis_price=cost_basis,
                new_fill_avg=avg,
                kind=str(old.kind),
                position_direction=Direction(str(old.position_direction)),
                tick_size=_tick_size(plan.symbol),
                price_validator=self._price_validator(plan),
            )
            if migrated.price is None or migrated.reason is not None:
                failures.append(
                    f"{leg.protective_id}:{migrated.reason or 'PRICE_INVALID'}"
                )
                continue
            specs.append(
                {
                    "protective_id": leg.protective_id,
                    "leg_id": int(leg.id),
                    "owner_id": int(old.owner_id),
                    "account_id": int(old.account_id),
                    "instance_id": old.instance_id,
                    "contract": plan.new_contract,
                    "symbol": plan.symbol,
                    "position_direction": str(old.position_direction),
                    "kind": str(old.kind),
                    "trigger_price": Decimal(migrated.price),
                    "trigger_when": str(old.trigger_when),
                    "quantity": quantity,
                    "oco_group": (
                        oco_map.setdefault(
                            str(old.oco_group),
                            f"{plan.plan_id}-{len(oco_map)}",
                        )
                        if old.oco_group
                        else None
                    ),
                }
            )

        if failures:
            # 任一条不合法：整组不提交，恢复旧单并转人工（OCO 整组同成同败）。
            for protective_id in {
                str(leg.protective_id) for leg in rebuild_legs if leg.protective_id
            }:
                await restore_for_roll(protective_id, plan_id=plan.plan_id)
            await self._mark_manual(
                plan,
                "PROTECTIVE_REBUILD_FAILED:" + ";".join(failures),
                risk_rule=RISK_PROTECTIVE_REBUILD_FAILED,
                severity=RiskSeverity.CRITICAL,
                keep_rolling=True,
            )
            return True

        # 幂等：若本轮已创建过计划保护单（重启/重入），视为已重建。
        existing = await list_roll_protectives(plan.plan_id)
        if existing:
            by_source = {
                str(row.roll_source_protective_id): row for row in existing
            }
            for item in specs:
                row = by_source.get(str(item["protective_id"]))
                if row is not None:
                    await self._finish_leg_by_id(
                        int(item["leg_id"]),
                        status="FILLED",
                        protective_id=row.protective_id,
                    )
            await self._set_status(plan, "PROTECTIVE_REBUILT")
            return True

        created = await create_roll_protectives(
            plan_id=plan.plan_id, items=specs, actor="roll"
        )
        for item, row in zip(specs, created, strict=True):
            await self._finish_leg_by_id(
                int(item["leg_id"]), status="FILLED", protective_id=row.protective_id
            )
        await self._set_status(plan, "PROTECTIVE_REBUILT")
        await self._audit(
            plan,
            AUDIT_PROTECTIVE_REBUILT,
            "protective_rebuilt",
            new_contract=plan.new_contract,
            protective_ids=[row.protective_id for row in created],
            dedup="protective_rebuilt",
        )
        return True

    # ------------------------------------------------------------ 状态 8/9：ownership + 完成

    async def _handle_finish(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        await self._sync_plan_filled(plan)
        close_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD]
        open_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW]
        if not close_legs:
            # 零腿计划（预检阻断转人工）不得被当成"平旧/开新已完成"：
            # 否则 retry 会把它误标 COMPLETED(0/0)，且旧仓仍在。转人工兜底。
            await self._mark_manual(
                plan,
                "NO_EXECUTABLE_LEGS",
                risk_rule=RISK_PARTIAL_STUCK,
                severity=RiskSeverity.HIGH,
            )
            return True
        close_done = all(
            Decimal(leg.filled_qty) >= Decimal(leg.quantity)
            for leg in close_legs
        )
        open_filled = sum(
            (Decimal(leg.filled_qty) for leg in open_legs),
            ZERO,
        )
        open_planned = sum(
            (Decimal(leg.quantity) for leg in open_legs),
            ZERO,
        )

        await self._migrate_ownership(plan, legs)

        if not close_done or open_filled < open_planned:
            reason = "OPEN_PARTIAL" if close_done else "CLOSE_PARTIAL"
            await self._mark_manual(
                plan,
                reason,
                risk_rule=RISK_PARTIAL_STUCK,
                severity=RiskSeverity.HIGH,
            )
            return True

        now = self.deps.now()
        await self._update_plan(
            plan.plan_id,
            status="COMPLETED",
            finished_at=now,
            last_error=None,
        )
        await self._audit(
            plan,
            AUDIT_COMPLETED,
            "completed",
            close_filled=str(plan.close_filled),
            open_filled=str(plan.open_filled),
            reduced_qty=str(plan.reduced_qty),
            dedup="completed",
        )
        return False

    async def _migrate_ownership(self, plan: RollPlan, legs: list[RollLeg]) -> None:
        if Decimal(plan.strategy_qty) <= ZERO:
            return  # 手工/系统外仓不创建 ownership（INV-ROLL-5）
        strategy_open = sum(
            (
                Decimal(leg.filled_qty)
                for leg in legs
                if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW
                and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
            ),
            ZERO,
        )
        # INV-ROLL-5：ownership 只按 STRATEGY 腿组计量，手工/外部组不得写入。
        strategy_close = sum(
            (
                Decimal(leg.filled_qty)
                for leg in legs
                if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD
                and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
            ),
            ZERO,
        )
        strategy_qty = Decimal(plan.strategy_qty)
        now = self.deps.now()
        async with database.session() as session:
            row = (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await _risk_once(
                    session,
                    rule=RISK_OWNERSHIP_CONFLICT,
                    severity=RiskSeverity.HIGH,
                    dedup_key=f"roll:{plan.plan_id}:ownership_missing",
                    detail={
                        "account_id": plan.account_id,
                        "plan_id": plan.plan_id,
                        "reason": "OWNERSHIP_MISSING",
                    },
                )
                return
            if strategy_open > ZERO:
                row.contract = plan.new_contract
                row.remaining_qty = strategy_open
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None
            elif strategy_qty > ZERO and strategy_close >= strategy_qty:
                row.released_at = now
                row.release_reason = "ROLL_FLAT"
                row.rolling_plan_id = None
                row.closed_for_roll_qty = ZERO
            else:
                row.remaining_qty = max(strategy_qty - strategy_close, ZERO)
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None
            await _audit_once(
                session,
                action=AUDIT_OWNERSHIP_MIGRATED,
                dedup_key=f"roll:{plan.plan_id}:ownership_migrated",
                detail={
                    "account_id": plan.account_id,
                    "plan_id": plan.plan_id,
                    "contract": plan.new_contract,
                    "strategy_open": str(strategy_open),
                    "strategy_close": str(strategy_close),
                },
            )

    # ------------------------------------------------------------ 失败/人工/取消

    async def _failed_attempt(
        self, plan: RollPlan, leg: RollLeg, error: str, *, kind: str
    ) -> str:
        """失败/零成交计数；返回 ``retry`` / ``partial`` / ``manual``。

        - ``retry``：未达上限，等下一轮（30s）复用同一计划重试；
        - ``partial``：开新已有成交但未达上限，不再补开，继续保护重建并最终转人工；
        - ``manual``：达到上限或无法继续，转 ``MANUAL_REQUIRED``。
        """
        attempts = int(leg.attempts) + 1
        await self._update_leg(leg.id, attempts=attempts, error=error)
        await self._sync_plan_filled(plan)
        plan.attempts = max(int(plan.attempts), attempts)
        await self._update_plan(
            plan.plan_id, attempts=int(plan.attempts), last_error=error
        )
        if attempts < self.deps.max_attempts:
            await self._defer(plan.plan_id, f"RETRY:{error}")
            return "retry"
        if kind == "open" and Decimal(leg.filled_qty) > ZERO:
            # §9：旧腿已全平、新腿部分成交 → 迁移已成交部分并转人工，不再补开。
            await self._update_leg(
                leg.id, status="PARTIAL", error=REASON_PARTIAL_STUCK
            )
            leg.status = "PARTIAL"
            await self._risk(
                plan, RISK_PARTIAL_STUCK, RiskSeverity.HIGH, f"OPEN_PARTIAL:{error}"
            )
            return "partial"
        await self._mark_manual(
            plan,
            f"RETRY_EXHAUSTED:{error}",
            risk_rule=RISK_PARTIAL_STUCK,
            severity=RiskSeverity.HIGH,
        )
        return "manual"

    async def _restore_old_protectives(
        self, plan: RollPlan, legs: Sequence[RollLeg]
    ) -> None:
        """平旧未清时的兜底：按剩余量恢复旧保护单（设计 §11）。"""
        remaining = _remaining_close_qty(legs)
        if remaining <= ZERO:
            return
        for leg in legs:
            if leg.leg_type != ROLL_LEG_TYPE_PROTECTIVE_CANCEL or not leg.protective_id:
                continue
            try:
                await restore_for_roll(
                    str(leg.protective_id),
                    plan_id=plan.plan_id,
                    max_quantity=remaining,
                )
            except Exception as exc:  # noqa: BLE001 - 恢复失败写入 P1，不吞掉
                logger.warning(
                    "换月恢复旧保护单失败 plan=%s protective=%s: %s",
                    plan.plan_id,
                    leg.protective_id,
                    exc,
                )
                await self._risk(
                    plan,
                    RISK_PROTECTIVE_REBUILD_FAILED,
                    RiskSeverity.CRITICAL,
                    f"RESTORE_FAILED:{leg.protective_id}",
                )

    async def _overfill(self, plan: RollPlan, leg: RollLeg, total: Decimal) -> None:
        await self._update_leg(
            leg.id, filled_qty=leg.quantity, status="FILLED", error="ROLL_OVERFILL"
        )
        await self._mark_manual(
            plan,
            f"OVERFILL:{plan.plan_id}:{leg.id}:{total}>{leg.quantity}",
            risk_rule=RISK_OVERFILL,
            severity=RiskSeverity.CRITICAL,
        )

    async def _mark_manual(
        self,
        plan: RollPlan,
        reason: str,
        *,
        risk_rule: str = RISK_MANUAL_REQUIRED,
        severity: RiskSeverity = RiskSeverity.HIGH,
        keep_rolling: bool = False,
    ) -> None:
        # 保护重建失败时旧仓已平、新仓裸奔，必须保持实例 ROLLING，
        # 直到重建成功或人工确认；其余失败按 §9 恢复 ownership。
        if not keep_rolling:
            await self._restore_ownership(plan)
        await self._update_plan(
            plan.plan_id,
            status=ROLL_STATUS_MANUAL_REQUIRED,
            finished_at=self.deps.now(),
            last_error=reason[:2000],
        )
        await self._audit(
            plan,
            AUDIT_MANUAL_REQUIRED,
            reason,
            dedup=f"manual:{reason}",
        )
        await self._risk(
            plan,
            risk_rule,
            severity,
            reason,
        )
        if risk_rule != RISK_MANUAL_REQUIRED:
            await self._risk_if_absent(plan, reason)

    async def _risk_if_absent(self, plan: RollPlan, reason: str) -> None:
        await self._risk(plan, RISK_MANUAL_REQUIRED, RiskSeverity.HIGH, reason)

    async def _restore_ownership(self, plan: RollPlan) -> None:
        """按 §9 失败口径恢复 ownership（不篡改已发生成交）。"""
        if Decimal(plan.strategy_qty) <= ZERO:
            return
        async with database.session() as session:
            row = (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return
            legs = await _load_legs(plan.plan_id)
            strategy_open = sum(
                (
                    Decimal(leg.filled_qty)
                    for leg in legs
                    if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW
                    and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
                ),
                ZERO,
            )
            strategy_close = sum(
                (
                    Decimal(leg.filled_qty)
                    for leg in legs
                    if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD
                    and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
                ),
                ZERO,
            )
            strategy_qty = Decimal(plan.strategy_qty)
            if strategy_open > ZERO:
                row.contract = plan.new_contract
                row.remaining_qty = strategy_open
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None
            elif strategy_qty > ZERO and strategy_close >= strategy_qty:
                row.released_at = self.deps.now()
                row.release_reason = "ROLL_FLAT"
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None
            else:
                row.remaining_qty = max(strategy_qty - strategy_close, ZERO)
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None

    async def _mark_cancelled(
        self, plan: RollPlan, *, actor: str, reason: str
    ) -> None:
        if Decimal(plan.close_filled) > ZERO:
            # 已发生成交的计划不允许取消（INV-ROLL-17）。
            await self._mark_manual(
                plan, f"CANCEL_REJECTED:{reason}", risk_rule=RISK_MANUAL_REQUIRED
            )
            return
        await self._restore_ownership(plan)
        await self._update_plan(
            plan.plan_id,
            status="CANCELLED",
            finished_at=self.deps.now(),
            last_error=reason,
        )
        await self._audit(
            plan, AUDIT_CANCELLED, reason, dedup="cancelled", actor=actor
        )

    # ------------------------------------------------------------ 提交/记账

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
        return OrderCommand(
            instance_id=instance_id,
            contract=leg.contract,
            symbol=plan.symbol,
            direction=direction,
            offset=offset,
            quantity=quantity,
            price_type=PriceType.MARKET,
            signal_id=order_signal_id(plan.plan_id, leg, offset),
            account_id=int(plan.account_id),
            # 外层重试必须换 round_id，否则幂等键与上一轮相同会被出口丢弃。
            round_id=f"rollr{int(plan.attempts) + 1}",
        )

    async def _submit(
        self, command: OrderCommand, plan: RollPlan, leg: RollLeg
    ) -> tuple[ExecutionResult | None, str | None, bool]:
        """提交并返回 ``(result, error, retryable)``。

        提交异常时先按幂等键/订单投影确认是否已落单：已落单/在途一律不换
        key 重下（P0-2）；未落单才按失败计数重试。
        """
        try:
            result = await self.deps.submit(command)
        except RollOrderBlocked as exc:
            logger.warning(
                "换月订单被门控拦截 plan=%s leg=%s reason=%s retryable=%s",
                plan.plan_id,
                leg.id,
                exc.reason,
                exc.retryable,
            )
            return None, f"BLOCKED:{exc.reason}", exc.retryable
        except Exception as exc:  # noqa: BLE001 - 必须确认是否已落单后再决定重试
            logger.warning(
                "换月订单提交失败 plan=%s leg=%s: %s", plan.plan_id, leg.id, exc
            )
            existing = await _find_order_by_command(command)
            if existing is not None:
                status = str(existing.status)
                if status not in ORDER_TERMINAL_STATUSES:
                    return None, "ORDER_IN_FLIGHT", True
                if Decimal(existing.filled_quantity) <= ZERO:
                    # 占位行已 REJECTED/CANCELLED 且 0 成交：明确计一次失败，
                    # 下一轮 attempts+1 → 新 round_id，不会被幂等占位永久卡死。
                    return None, "TERMINAL_ZERO_FILL", False
                return _result_from_order(existing), None, False
            return None, f"SUBMIT_ERROR:{type(exc).__name__}", False
        if result.rejected and Decimal(result.filled) <= ZERO:
            return None, "REJECTED", False
        return result, None, False

    async def _remember_leg_order(
        self, leg: RollLeg, command: OrderCommand, error: str
    ) -> None:
        """记录本次订单号，确保下一轮按订单投影判断在途/已成交而不重下。"""
        order_id = _order_id_of(command)
        if leg.order_id == order_id:
            return
        await self._update_leg(leg.id, order_id=order_id, status="SUBMITTED", error=error)
        leg.order_id = order_id
        leg.status = "SUBMITTED"

    async def _sync_plan_filled(self, plan: RollPlan) -> None:
        legs = await _load_legs(plan.plan_id)
        close_filled = sum(
            (Decimal(leg.filled_qty) for leg in legs if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD),
            ZERO,
        )
        open_filled = sum(
            (Decimal(leg.filled_qty) for leg in legs if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW),
            ZERO,
        )
        await self._update_plan(
            plan.plan_id, close_filled=close_filled, open_filled=open_filled
        )
        plan.close_filled = close_filled
        plan.open_filled = open_filled
        # INV-ROLL-11：平旧成交只累加 closed_for_roll_qty，不递减 remaining。
        strategy_close = sum(
            (
                Decimal(leg.filled_qty)
                for leg in legs
                if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD
                and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
            ),
            ZERO,
        )
        if Decimal(plan.strategy_qty) > ZERO and strategy_close > ZERO:
            async with database.session() as session:
                await session.execute(
                    update(StrategyPositionOwnership)
                    .where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                        StrategyPositionOwnership.rolling_plan_id == plan.plan_id,
                    )
                    .values(closed_for_roll_qty=strategy_close)
                )

    async def _group_fill_avg(
        self, plan: RollPlan, legs: Sequence[RollLeg], leg_group: str
    ) -> Decimal | None:
        """该归属组开新腿的实际成交均价（价差迁移基准）。

        均价必须按**所有轮次**成交加权：先看本轮内存累计成交额（跨多次
        ``execute`` 调用），重启后按该腿 signal 前缀聚合订单成交；都无法
        覆盖累计成交量时返回 None（转人工，不伪造）。
        """
        total = ZERO
        notional = ZERO
        for leg in legs:
            if leg.leg_type != ROLL_LEG_TYPE_OPEN_NEW or leg.leg_group != leg_group:
                continue
            filled = Decimal(leg.filled_qty)
            if filled <= ZERO:
                continue
            avg = await self._leg_weighted_avg(plan, leg)
            if avg is None:
                return None
            total += filled
            notional += filled * avg
        if total <= ZERO:
            return None
        return notional / total

    async def _leg_weighted_avg(
        self, plan: RollPlan, leg: RollLeg
    ) -> Decimal | None:
        """单腿全轮加权均价：内存累计成交额优先，其次订单投影聚合。"""
        filled = Decimal(leg.filled_qty)
        if filled <= ZERO:
            return None
        leg_id = int(leg.id)
        mem_qty = self._fill_qty.get(leg_id, ZERO)
        if mem_qty >= filled and mem_qty > ZERO:
            return self._fill_notional[leg_id] / mem_qty
        orders = await _load_orders_by_signal(
            int(plan.account_id), [order_signal_id(plan.plan_id, leg)]
        )
        priced = [order for order in orders if order.avg_fill_price is not None]
        db_qty = sum((Decimal(order.filled_quantity) for order in priced), ZERO)
        if db_qty >= filled and db_qty > ZERO:
            notional = sum(
                (
                    Decimal(order.filled_quantity)
                    * (
                        Decimal(order.avg_fill_price)
                        if order.avg_fill_price is not None
                        else ZERO
                    )
                    for order in priced
                ),
                ZERO,
            )
            return notional / db_qty
        return None

    def _price_validator(
        self, plan: RollPlan
    ) -> Callable[[Decimal], bool] | None:
        """交易所价格范围校验器（可选注入；缺省只做 tick/相对均价校验）。"""
        validator = self.deps.price_validator
        if validator is None:
            return None

        def _check(price: Decimal) -> bool:
            result = validator(
                int(plan.account_id), plan.symbol, plan.new_contract, price
            )
            # None 已由 rebuild 前的可用性探针拦截；这里出现只说明报价在迁移
            # 期间消失：按不合法处理（恢复旧单转人工），不静默放行。
            return result is True

        return _check

    async def _strategy_instance(self, plan: RollPlan) -> str | None:
        """策略组订单的 ``instance_id``（来自活动 ownership；不新造实例）。"""
        if plan.plan_id in self._instance_ids:
            return self._instance_ids[plan.plan_id]
        async with database.session() as session:
            row = (
                await session.execute(
                    select(StrategyPositionOwnership)
                    .where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                    .order_by(
                        (StrategyPositionOwnership.rolling_plan_id == plan.plan_id).desc()
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
        instance = str(row.instance_id) if row is not None else None
        self._instance_ids[plan.plan_id] = instance
        return instance

    # ------------------------------------------------------------ DB/事件辅助

    async def _reconcile_legs(
        self, plan: RollPlan, legs: list[RollLeg]
    ) -> bool:
        """重启/重入恢复：按已挂订单的累计成交量追平腿进度（只增不减）。

        订单仍在途时保留腿订单号，handler 提交前会等它收敛，避免重复下单；
        已对账完成仍长时间无终态 → 不猜测，转 ``MANUAL_REQUIRED``。
        返回 True 表示本轮已转人工。
        """
        prefixes = {
            int(leg.id): order_signal_id(plan.plan_id, leg)
            for leg in legs
            if leg.leg_type in (ROLL_LEG_TYPE_CLOSE_OLD, ROLL_LEG_TYPE_OPEN_NEW)
        }
        if not prefixes:
            return False
        rows = await _load_orders_by_signal(
            int(plan.account_id), sorted(set(prefixes.values()))
        )
        by_prefix: dict[str, list[Order]] = {prefix: [] for prefix in prefixes.values()}
        for row in rows:
            signal = str(row.signal_id or "")
            for prefix in by_prefix:
                if signal.startswith(prefix):
                    by_prefix[prefix].append(row)
                    break
        now = self.deps.now()
        account = self.deps.accounts.get(int(plan.account_id))
        can_judge_stuck = account is not None and account.resync_complete
        for leg in legs:
            leg_prefix = prefixes.get(int(leg.id))
            if leg_prefix is None:
                continue
            orders = by_prefix.get(leg_prefix, [])
            if not orders:
                continue
            self._leg_order_status[int(leg.id)] = [
                str(order.status) for order in orders
            ]
            # 多轮追单（不同 round_id）共享 signal 前缀：累计全部轮次成交，
            # 避免只读首轮 order_id 导致后轮成交漏记、剩余高估超量。
            filled = sum(
                (Decimal(order.filled_quantity) for order in orders), ZERO
            )
            if filled > Decimal(leg.quantity):
                await self._overfill(plan, leg, filled)
                return True
            if filled > Decimal(leg.filled_qty):
                status = (
                    "FILLED" if filled >= Decimal(leg.quantity) else "SUBMITTED"
                )
                await self._update_leg(leg.id, filled_qty=filled, status=status)
                leg.filled_qty = filled
                leg.status = status
            if can_judge_stuck:
                active = [
                    order
                    for order in orders
                    if str(order.status) not in ORDER_TERMINAL_STATUSES
                ]
                for order in active:
                    if (
                        order.updated_at is not None
                        and (now - _as_local(order.updated_at)).total_seconds()
                        > self.deps.order_stuck_seconds
                    ):
                        await self._mark_manual(
                            plan,
                            f"ORDER_STUCK:{order.order_id}",
                            risk_rule=RISK_PARTIAL_STUCK,
                            severity=RiskSeverity.HIGH,
                        )
                        return True
        return False

    def _leg_order_active(self, leg: RollLeg) -> bool:
        statuses = self._leg_order_status.get(int(leg.id), [])
        return any(status not in ORDER_TERMINAL_STATUSES for status in statuses)

    async def _account_state(self, plan: RollPlan) -> RollAccountState | None:
        state = self.deps.accounts.get(int(plan.account_id))
        if state is not None:
            return state
        return await _fallback_account_state(int(plan.account_id))

    async def _snapshot(self, plan: RollPlan) -> BrokerPositionSnapshot | None:
        try:
            return await self.deps.broker_snapshot(int(plan.account_id))
        except Exception as exc:  # noqa: BLE001 - 快照读取失败必须延后
            logger.warning("换月读取柜台持仓失败 account=%s: %s", plan.account_id, exc)
            return None

    async def _rolling_ownership(
        self, plan: RollPlan
    ) -> StrategyPositionOwnership | None:
        async with database.session() as session:
            return (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                )
            ).scalar_one_or_none()

    async def _protective_rows(
        self, protective_ids: Sequence[str]
    ) -> dict[str, ProtectiveOrder]:
        if not protective_ids:
            return {}
        async with database.session() as session:
            rows = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.protective_id.in_(list(protective_ids))
                    )
                )
            ).scalars()
            return {str(row.protective_id): row for row in rows}

    async def _update_plan(self, plan_id: str, **fields: Any) -> None:
        async with database.session() as session:
            await session.execute(
                update(RollPlan).where(RollPlan.plan_id == plan_id).values(**fields)
            )

    async def _update_leg(self, leg_id: int, **fields: Any) -> None:
        async with database.session() as session:
            await session.execute(
                update(RollLeg).where(RollLeg.id == leg_id).values(**fields)
            )

    async def _finish_leg(self, leg: RollLeg, *, status: str, error: str | None = None) -> None:
        await self._update_leg(leg.id, status=status, error=error)
        leg.status = status

    async def _finish_leg_by_id(
        self, leg_id: int, *, status: str, protective_id: str | None = None
    ) -> None:
        fields: dict[str, Any] = {"status": status}
        if protective_id is not None:
            fields["protective_id"] = protective_id
        await self._update_leg(leg_id, **fields)

    async def _set_status(self, plan: RollPlan, status: str) -> None:
        if plan.status == status:
            return
        await self._update_plan(plan.plan_id, status=status)
        plan.status = status

    async def _defer(
        self,
        plan_id: str,
        reason: str,
        *,
        risk: tuple[str, RiskSeverity] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        now = self.deps.now()
        key = (plan_id, reason)
        last = self._defer_log_at.get(key)
        self._defer_log_at[key] = now
        if last is not None and (now - last).total_seconds() < 60 and risk is None:
            return
        plan, _legs = await _load_plan(plan_id)
        if plan is None:
            return
        await self._update_plan(plan_id, last_error=reason)
        await self._audit(
            plan,
            AUDIT_DEFERRED,
            reason,
            dedup=f"defer:{reason}",
            **(detail or {}),
        )
        if risk is not None:
            rule, severity = risk
            window = int(now.timestamp() // DEFER_RISK_WINDOW_SECONDS)
            await self._risk(plan, rule, severity, f"{reason}:{window}", **(detail or {}))

    async def _audit(
        self,
        plan: RollPlan,
        action: str,
        reason: str,
        *,
        dedup: str,
        **extra: Any,
    ) -> None:
        detail: dict[str, Any] = {
            "account_id": plan.account_id,
            "plan_id": plan.plan_id,
            "symbol": plan.symbol,
            "old_contract": plan.old_contract,
            "new_contract": plan.new_contract,
            "reason": reason,
            **extra,
        }
        async with database.session() as session:
            await _audit_once(
                session,
                action=action,
                dedup_key=f"roll:{plan.plan_id}:{action}:{dedup}",
                detail=detail,
            )

    async def _risk(
        self,
        plan: RollPlan,
        rule: str,
        severity: RiskSeverity,
        reason: str,
        **extra: Any,
    ) -> None:
        window = int(self.deps.now().timestamp() // DEFER_RISK_WINDOW_SECONDS)
        detail: dict[str, Any] = {
            "account_id": plan.account_id,
            "plan_id": plan.plan_id,
            "symbol": plan.symbol,
            "old_contract": plan.old_contract,
            "new_contract": plan.new_contract,
            "reason": reason,
            **{key: value for key, value in extra.items() if key != "extra_rule"},
        }
        async with database.session() as session:
            await _risk_once(
                session,
                rule=rule,
                severity=severity,
                dedup_key=f"roll:{plan.plan_id}:{rule}:{reason[:80]}:{window}",
                detail=detail,
            )

    def _in_window(self, symbol: str, profile: str, now: datetime) -> bool:
        if self.deps.in_window is not None:
            return self.deps.in_window(symbol, profile, now)
        return _default_in_window(symbol, profile, now)


# ---------------------------------------------------------------- 模块级辅助


async def _active_plan_ids() -> list[str]:
    async with database.session() as session:
        rows = (
            await session.execute(
                select(RollPlan.plan_id)
                .where(RollPlan.status.not_in(TERMINAL_STATUSES))
                .order_by(RollPlan.id)
            )
        ).scalars()
        return [str(row) for row in rows]


async def _load_plan(plan_id: str) -> tuple[RollPlan | None, list[RollLeg]]:
    async with database.session() as session:
        plan = (
            await session.execute(select(RollPlan).where(RollPlan.plan_id == plan_id))
        ).scalar_one_or_none()
        legs = list(
            (
                await session.execute(
                    select(RollLeg)
                    .where(RollLeg.plan_id == int(plan.id))
                    .order_by(RollLeg.leg_group.desc(), RollLeg.seq)
                )
            ).scalars()
        ) if plan is not None else []
        return plan, legs


async def _load_legs(plan_id: str) -> list[RollLeg]:
    _, legs = await _load_plan(plan_id)
    return legs


async def _find_order_by_command(command: OrderCommand) -> Order | None:
    """按幂等键派生 order_id 查订单投影（submit 异常后防重复下单）。"""
    async with database.session() as session:
        return (
            await session.execute(
                select(Order).where(Order.order_id == _order_id_of(command))
            )
        ).scalar_one_or_none()


def _result_from_order(order: Order) -> ExecutionResult:
    requested = Decimal(order.quantity)
    filled = Decimal(order.filled_quantity)
    remaining = max(requested - filled, ZERO)
    return ExecutionResult(
        requested=Quantity(requested),
        filled=Quantity(filled),
        remaining=Quantity(remaining),
        attempts=1,
        avg_price=(
            Price(Decimal(order.avg_fill_price))
            if order.avg_fill_price is not None
            else None
        ),
        completed=str(order.status) == "FILLED",
        rejected=str(order.status) == "REJECTED",
    )


async def _load_orders_by_signal(
    account_id: int, prefixes: Sequence[str]
) -> list[Order]:
    """按 signal 前缀聚合同一腿的所有追单轮次（round_id 不同、signal 相同）。"""
    if not prefixes:
        return []
    async with database.session() as session:
        rows = (
            await session.execute(
                select(Order).where(
                    Order.account_id == account_id,
                    or_(*[Order.signal_id.like(f"{prefix}%") for prefix in prefixes]),
                )
            )
        ).scalars()
        return list(rows)


async def _fallback_account_state(account_id: int) -> RollAccountState | None:
    """sessions 缺失时的最小账号视图：DB 查 profile；active 保守按 False。

    trade_gateway 正常路径总会注入完整 state；此兜底只用于测试/极端装配，
    且 ``active=False`` 会让计划保持等待，不会越权下单。
    """
    async with database.session() as session:
        row = (
            await session.execute(
                select(TradeAccount).where(TradeAccount.id == account_id)
            )
        ).scalar_one_or_none()
    if row is None:
        return None
    return RollAccountState(
        account_id=account_id,
        active=False,
        retained=bool(row.is_active),
        reconciled=False,
        resync_complete=False,
        profile=str(row.ctp_session_profile or "STANDARD"),
    )


def _order_id_of(command: OrderCommand) -> str:
    return f"{command.instance_id}-{command.idempotency_key}"


def _remaining_close_qty(legs: Sequence[RollLeg]) -> Decimal:
    return sum(
        (
            max(Decimal(leg.quantity) - Decimal(leg.filled_qty), ZERO)
            for leg in legs
            if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD
        ),
        ZERO,
    )


def _snapshot_direction_qty(
    snapshot: BrokerPositionSnapshot, contract: str, direction: Direction
) -> Decimal:
    return sum(
        (
            Decimal(position.quantity)
            for position in snapshot.positions
            if position.contract == contract and position.direction == direction.value
        ),
        ZERO,
    )


def _close_direction(plan: RollPlan) -> Direction:
    return Direction.SHORT if Direction(str(plan.direction)) is Direction.LONG else Direction.LONG


def _group_filled(legs: Sequence[RollLeg], leg_type: str) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for leg in legs:
        if leg.leg_type != leg_type:
            continue
        out[leg.leg_group] = out.get(leg.leg_group, ZERO) + Decimal(leg.filled_qty)
    return out


def _close_slices(
    plan: RollPlan,
    legs: Sequence[RollLeg],
    snapshot: BrokerPositionSnapshot,
    *,
    shfe_like: bool,
) -> list[tuple[RollLeg, Offset, Decimal]] | None:
    """按当前柜台今昨仓为重/未成交部分分配 offset（先平今）。

    ``roll_legs`` 不存 offset（RC-F1 表结构），执行时按柜台最新今昨桶重建：
    部分成交/夜盘今昨翻转后仍落在真实可平桶上。桶不足返回 None → 转人工，
    绝不对某桶超量平仓。
    """
    ordered = sorted(
        legs,
        key=lambda leg: (0 if leg.leg_group == ROLL_LEG_GROUP_STRATEGY else 1, int(leg.seq)),
    )
    side = [
        position
        for position in snapshot.positions
        if position.contract == plan.old_contract
        and position.direction == str(plan.direction)
    ]
    today = sum((Decimal(position.today_quantity) for position in side), ZERO)
    yesterday = sum((Decimal(position.yesterday_quantity) for position in side), ZERO)
    available = today + yesterday
    out: list[tuple[RollLeg, Offset, Decimal]] = []
    for leg in ordered:
        remaining = Decimal(leg.quantity) - Decimal(leg.filled_qty)
        if remaining <= ZERO:
            continue
        if not shfe_like:
            out.append((leg, Offset.CLOSE, remaining))
            continue
        if remaining > available:
            # 柜台今昨仓不足以覆盖剩余平旧量：数据不一致，转人工（不超量）。
            return None
        available -= remaining
        take_today = min(remaining, today)
        if take_today > ZERO:
            out.append((leg, Offset.CLOSE_TODAY, take_today))
            today -= take_today
        take_yesterday = remaining - take_today
        if take_yesterday > ZERO:
            out.append((leg, Offset.CLOSE_YESTERDAY, take_yesterday))
            yesterday -= take_yesterday
    return out


async def run_once(deps: RollExecutionDeps) -> RollExecutionReport:
    """便捷入口：trade_gateway 每轮调用。"""
    return await RollExecutor(deps).run_once()


# ---------------------------------------------------------------- 人工入口（service 层）


async def _require_plan(plan_id: str) -> tuple[RollPlan, list[RollLeg]]:
    plan, legs = await _load_plan(plan_id)
    if plan is None:
        raise KeyError(f"换月计划 {plan_id} 不存在")
    return plan, legs


# 人工重试允许的状态（设计 §11 ``MANUAL_REQUIRED``/``RETRY_WAIT``）。
# 当前 roll_plans 状态机/DB CHECK 未落 ``RETRY_WAIT``，仅作为状态机扩展预留。
RETRYABLE_RETRY_STATUSES = (ROLL_STATUS_MANUAL_REQUIRED, "RETRY_WAIT")

# 人工取消只允许尚未触碰平旧/保护单的状态（设计 §11「仅未提交平旧」）。
# ``PROTECTIVE_SUSPENDING`` 起旧保护单可能已撤销，取消会裸仓，必须拒绝。
CANCELLABLE_STATUSES = ("DETECTED", "PRECHECK_OK", ROLL_STATUS_WAITING_EXEC_BAR)


async def retry_plan(plan_id: str, *, actor: str, reason: str) -> dict[str, Any]:
    """人工重试：仅 ``MANUAL_REQUIRED``/``RETRY_WAIT``；按已成交腿回到最早未完成阶段。

    零腿计划（预检阻断转人工）没有可执行动作，重试会空转并误判完成：
    必须显式拒绝（409），由人工取消或线下处理。
    """
    plan, legs = await _require_plan(plan_id)
    if plan.status not in RETRYABLE_RETRY_STATUSES:
        raise ValueError(f"计划状态 {plan.status} 不允许重试")
    close_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD]
    if not close_legs:
        raise ValueError("计划无可执行平旧腿，不能重试（零腿计划请人工取消）")
    open_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW]
    close_done = all(
        Decimal(leg.filled_qty) >= Decimal(leg.quantity) for leg in close_legs
    ) if close_legs else True
    open_done = all(
        Decimal(leg.filled_qty) >= Decimal(leg.quantity) for leg in open_legs
    ) if open_legs else True
    if not close_done:
        status = "CLOSE_SUBMITTED"
    elif not open_done:
        status = "OPEN_SUBMITTED"
    else:
        status = "PROTECTIVE_REBUILDING"
    async with database.session() as session:
        await session.execute(
            update(RollPlan)
            .where(RollPlan.plan_id == plan_id)
            .values(status=status, finished_at=None, attempts=0, last_error=None)
        )
        await session.execute(
            update(RollLeg)
            .where(RollLeg.plan_id == int(plan.id), RollLeg.status == "PARTIAL")
            .values(status="SUBMITTED", attempts=0, error=None)
        )
        await _audit_once(
            session,
            action=AUDIT_RETRY,
            dedup_key=f"roll:{plan_id}:retry:{actor}:{reason[:40]}:{status}",
            detail={
                "account_id": plan.account_id,
                "plan_id": plan_id,
                "actor": actor,
                "reason": reason,
                "to_status": status,
            },
        )
    return {"plan_id": plan_id, "status": status}


async def manual_resolve_plan(
    plan_id: str, *, actor: str, reason: str
) -> dict[str, Any]:
    """人工确认已线下处理：保持终态 ``MANUAL_REQUIRED``，写原因与审计。

    同时解除换月门控（``rolling_plan_id``），并按 STRATEGY 腿组实际成交收敛
    ownership；手工/外部组不影响 ownership（INV-ROLL-5）。
    """
    plan, legs = await _require_plan(plan_id)
    if plan.status != ROLL_STATUS_MANUAL_REQUIRED:
        raise ValueError(f"计划状态 {plan.status} 不允许人工解决")
    strategy_open = sum(
        (
            Decimal(leg.filled_qty)
            for leg in legs
            if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW
            and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
        ),
        ZERO,
    )
    strategy_close = sum(
        (
            Decimal(leg.filled_qty)
            for leg in legs
            if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD
            and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
        ),
        ZERO,
    )
    strategy_qty = Decimal(plan.strategy_qty)
    now = now_cst()
    async with database.session() as session:
        await session.execute(
            update(RollPlan)
            .where(RollPlan.plan_id == plan_id)
            .values(finished_at=plan.finished_at or now)
        )
        if strategy_qty > ZERO:
            row = (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is not None:
                if strategy_open > ZERO:
                    row.contract = plan.new_contract
                    row.remaining_qty = strategy_open
                elif strategy_close >= strategy_qty:
                    row.released_at = now
                    row.release_reason = "ROLL_FLAT"
                else:
                    row.remaining_qty = max(strategy_qty - strategy_close, ZERO)
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None
        await _audit_once(
            session,
            action=AUDIT_MANUAL_RESOLVE,
            dedup_key=(
                f"roll:{plan_id}:manual_resolve:{actor}:{reason[:40]}:"
                f"{ROLL_STATUS_MANUAL_REQUIRED}"
            ),
            detail={
                "account_id": plan.account_id,
                "plan_id": plan_id,
                "actor": actor,
                "reason": reason,
            },
        )
    return {"plan_id": plan_id, "status": ROLL_STATUS_MANUAL_REQUIRED}


async def cancel_plan(plan_id: str, *, actor: str, reason: str) -> dict[str, Any]:
    """取消未提交平旧的计划（INV-ROLL-17：不得修改已发生成交）。

    状态必须仍在 ``CANCELLABLE_STATUSES``：``PROTECTIVE_SUSPENDING`` 起旧保护单
    可能已撤销，取消会让旧仓裸仓，必须转人工而不是直接取消。
    """
    plan, legs = await _require_plan(plan_id)
    if plan.status not in CANCELLABLE_STATUSES:
        raise ValueError(
            f"计划状态 {plan.status} 不允许取消（仅未提交平旧可取消）"
        )
    if Decimal(plan.close_filled) > ZERO or any(leg.order_id for leg in legs):
        raise ValueError("计划已提交平旧/已有成交，不能取消")
    async with database.session() as session:
        await session.execute(
            update(RollPlan)
            .where(RollPlan.plan_id == plan_id)
            .values(
                status="CANCELLED",
                finished_at=now_cst(),
                last_error=reason,
            )
        )
        if Decimal(plan.strategy_qty) > ZERO:
            await session.execute(
                update(StrategyPositionOwnership)
                .where(
                    StrategyPositionOwnership.account_id == plan.account_id,
                    StrategyPositionOwnership.symbol == plan.symbol,
                    StrategyPositionOwnership.released_at.is_(None),
                )
                .values(rolling_plan_id=None, closed_for_roll_qty=ZERO)
            )
        await _audit_once(
            session,
            action=AUDIT_CANCELLED,
            dedup_key=f"roll:{plan_id}:cancel:{actor}:{reason[:40]}",
            detail={
                "account_id": plan.account_id,
                "plan_id": plan_id,
                "actor": actor,
                "reason": reason,
            },
        )
    return {"plan_id": plan_id, "status": "CANCELLED"}


__all__ = [
    "AUDIT_CANCELLED",
    "AUDIT_COMPLETED",
    "AUDIT_MANUAL_REQUIRED",
    "AUDIT_OWNERSHIP_MIGRATED",
    "AUDIT_PROTECTIVE_MIGRATED",
    "AUDIT_PROTECTIVE_REBUILT",
    "RISK_EXEC_BAR_MISSED",
    "RISK_MANUAL_REQUIRED",
    "RISK_OVERFILL",
    "RISK_PARTIAL_STUCK",
    "RISK_PROTECTIVE_REBUILD_FAILED",
    "RISK_QUOTE_UNAVAILABLE",
    "RISK_REDUCED",
    "RollAccountState",
    "RollExecutionDeps",
    "RollExecutionReport",
    "RollExecutor",
    "cancel_plan",
    "manual_resolve_plan",
    "order_signal_id",
    "retry_plan",
    "run_once",
]
