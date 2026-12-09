"""回测换月共享执行机制（批次 3 A1）。

边界（设计页 §D0 / INV-B3-17）：
- 只抽**执行机制**：执行计划、订单构造与 CLOSE→OPEN 排序、``force_fill``、
  成交回填、报告行字段、事件状态、换月成本。
- **不抽决策**：经典 ``RollPolicy``（分腿/仓位上限/cost basis）与 CODE
  逐仓全平/全开仍由各自调用方生成 legs；本模块不判断该不该换月。
- **不统一价格锚/调度时点**：经典注入 ``BarRollPriceAnchor``（执行根前一根
  close / 执行根 open）与 ``TradingDayFirstBarScheduler``（事件所属交易日首根
  bar）；CODE 注入 ``EventRollPriceAnchor``（事件旧/新价）与
  ``EventClockScheduler``（事件 ts <= 当前合并时间戳）。IR 不接入本模块。
- 不复制 ``BacktestBroker`` / ``SignalPipeline`` / ``RiskEngine`` 的撮合与成本；
  本模块只调用调用方传入的 broker 的既有 ``force_fill``。

与实盘 ``application/roll/executor.py`` 区分：后者是 trade_gateway 内的
``roll_plans`` 异步状态机（DB/订单/保护单/ownership），这两套执行链互不复用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from futures_trading.common.order_contract import Direction, Offset, PriceType

from ....common.market_data_dto import Bar
from ....common.types import ZERO, Price, Quantity
from ...domain.model.order import Order
from ...domain.model.position import Position
from .book import RollEvent

# 与经典 engine 原常量同值：事件价（09:00）与执行价（当日首根 bar）天然相差
# 约 12 小时，仅超过 5% 才视为合约/交易日错配的 suspicious 信号。
SUSPICIOUS_PRICE_DIFF_PCT = 0.05

# 换月事件状态（经典/CODE 报告行共用口径；取值必须与既有报告完全一致）。
ROLL_STATUS_EXECUTED = "EXECUTED"
ROLL_STATUS_CLOSE_ONLY = "CLOSE_ONLY"
ROLL_STATUS_PARTIAL = "PARTIAL"
ROLL_STATUS_SKIPPED_NO_POSITION = "SKIPPED_NO_POSITION"
ROLL_STATUS_SKIPPED_NO_BAR = "SKIPPED_NO_BAR"
ROLL_STATUS_REJECTED = "REJECTED"


class RollScheduleDecision(StrEnum):
    """经典交易日调度判定：跳过本事件 / 等下一根 bar / 本根执行。"""

    SKIP = "SKIP"
    WAIT = "WAIT"
    EXECUTE = "EXECUTE"


class RollBroker(Protocol):
    """执行机制所需的最小 broker 面：只调用既有 ``force_fill``。"""

    def force_fill(
        self, order: Order, quantity: Quantity, price: Price, ts: datetime
    ) -> Order:
        ...


class RollPriceAnchor(Protocol):
    """换月两腿价格锚（机制接口，由调用方注入语义）。"""

    @property
    def old_price(self) -> Decimal:
        """平旧价。"""
        ...

    @property
    def new_price(self) -> Decimal:
        """开新价。"""
        ...


@dataclass(frozen=True)
class BarRollPriceAnchor:
    """经典/内置锚：平旧=执行序列前一根 close（无前根退化本根 open），开新=执行根 open。"""

    prev_close: Decimal | None
    bar_open: Decimal

    @property
    def old_price(self) -> Decimal:
        return self.prev_close if self.prev_close is not None else self.bar_open

    @property
    def new_price(self) -> Decimal:
        return self.bar_open


@dataclass(frozen=True)
class EventRollPriceAnchor:
    """CODE 锚：直接使用换月事件里的 old_price/new_price（保持现有语义）。"""

    event_old_price: Decimal
    event_new_price: Decimal

    @property
    def old_price(self) -> Decimal:
        return self.event_old_price

    @property
    def new_price(self) -> Decimal:
        return self.event_new_price


class RollScheduler(Protocol):
    """换月执行时点接口；只描述“何时执行”，不决定“是否换月”。"""

    def decide(self, event_ts: datetime, bar_ts: datetime) -> RollScheduleDecision:
        ...


@dataclass(frozen=True)
class TradingDayFirstBarScheduler:
    """经典调度：事件所属交易日首根 bar 执行（与 ``trading_day_of`` 同源）。

    判定与 ``BacktestEngine._rollover`` 原 if/elif 完全等价：
    - 事件交易日 < 当前 bar 交易日：该交易日无 bar，跳过事件；
    - 事件交易日 > 当前 bar 交易日：等待未来交易日；
    - 同日但不是该品种当日首根：等待（引擎可能从盘中起跑）。
    """

    event_trading_day: date
    bar_trading_day: date
    bar_is_day_first: bool

    def decide(self, event_ts: datetime, bar_ts: datetime) -> RollScheduleDecision:
        # event_ts/bar_ts 由调用方已换算好交易日；保留参数以符合统一接口。
        del event_ts, bar_ts
        if self.event_trading_day < self.bar_trading_day:
            return RollScheduleDecision.SKIP
        if self.event_trading_day > self.bar_trading_day:
            return RollScheduleDecision.WAIT
        if not self.bar_is_day_first:
            return RollScheduleDecision.WAIT
        return RollScheduleDecision.EXECUTE


@dataclass(frozen=True)
class EventClockScheduler:
    """CODE 调度：事件 ts <= 当前合并时间戳即到期（保持现有事件时钟）。"""

    def decide(self, event_ts: datetime, bar_ts: datetime) -> RollScheduleDecision:
        return (
            RollScheduleDecision.EXECUTE
            if event_ts <= bar_ts
            else RollScheduleDecision.WAIT
        )

    def is_due(self, event_ts: datetime, current_ts: datetime) -> bool:
        return self.decide(event_ts, current_ts) is RollScheduleDecision.EXECUTE


@dataclass(frozen=True)
class RollLeg:
    """执行计划中的一条腿；order_id/idempotency_key 由调用方注入以保留既有报告/成交身份。

    经典：``ROLL-C-{stamp}-{i}`` / ``ROLL-O-{stamp}-{i}`` 且幂等键=order_id；
    CODE：``ROLL-CLOSE-{stamp}`` / ``ROLL-OPEN-{stamp}`` 且幂等键
    ``roll-close:{stamp}`` / ``roll-open:{stamp}``。
    """

    contract: str
    direction: Direction
    offset: Offset
    quantity: Quantity
    price: Decimal
    order_id: str
    idempotency_key: str


@dataclass(frozen=True)
class RollExecutionPlan:
    """一次换月的执行计划（决策结果之后、下单之前）。

    只承载机制字段；``close_only``/``reason`` 由调用方按各自裁决语义填写，
    执行器不重算裁决。
    """

    symbol: str
    exec_ts: datetime
    close_legs: tuple[RollLeg, ...] = ()
    open_legs: tuple[RollLeg, ...] = ()
    close_only: bool = False
    reason: str | None = None

    def ordered_legs(self) -> tuple[RollLeg, ...]:
        """同一事件必须先平旧后开新；同类腿保持调用方构造顺序。"""
        return (*self.close_legs, *self.open_legs)


def build_roll_orders(plan: RollExecutionPlan, instance_id: str) -> list[Order]:
    """按 CLOSE→OPEN 稳定顺序构造限价单；不改变调用方给定的 id/幂等键。"""
    orders: list[Order] = []
    for leg in plan.ordered_legs():
        orders.append(
            Order(
                order_id=leg.order_id,
                idempotency_key=leg.idempotency_key,
                instance_id=instance_id,
                contract=leg.contract,
                symbol=plan.symbol,
                direction=leg.direction,
                offset=leg.offset,
                quantity=leg.quantity,
                price_type=PriceType.LIMIT,
                limit_price=Price(leg.price),
            )
        )
    return orders


def force_fill_orders(orders: list[Order], broker: RollBroker, ts: datetime) -> None:
    """按给定顺序调用 broker 既有 ``force_fill``（不重写撮合/成本）。"""
    for order in orders:
        if order.limit_price is None:
            raise ValueError(f"换月限价单缺少 limit_price: {order.order_id}")
        broker.force_fill(
            order,
            order.quantity,
            Price(order.limit_price),
            ts,
        )


class RollExecutor:
    """回测换月执行器：只做订单构造/排序与 ``force_fill``，不做决策/锚/调度。"""

    @staticmethod
    def build_orders(plan: RollExecutionPlan, instance_id: str) -> list[Order]:
        return build_roll_orders(plan, instance_id)

    @staticmethod
    def force_fill(
        orders: list[Order], broker: RollBroker, ts: datetime
    ) -> None:
        force_fill_orders(orders, broker, ts)

    @classmethod
    def execute(
        cls,
        plan: RollExecutionPlan,
        instance_id: str,
        broker: RollBroker,
        ts: datetime,
    ) -> list[Order]:
        """构造并立即成交，返回已成交订单（调用方继续走既有 ``_apply_fills``）。"""
        orders = cls.build_orders(plan, instance_id)
        cls.force_fill(orders, broker, ts)
        return orders


def roll_cost(trade_log: list[dict[str, object]], order_ids: tuple[str, ...]) -> Decimal:
    """换月事件手续费合计（平旧 + 开新两腿，来自 broker 成交流水）。"""
    wanted = set(order_ids)
    return sum(
        (
            Decimal(str(trade.get("commission", 0)))
            for trade in trade_log
            if str(trade.get("order_id", "")) in wanted
        ),
        ZERO,
    )


def roll_status_from_handled(handled: int, close_only: bool) -> str:
    """CODE 报告行状态：未处理持仓=空仓跳过；只平旧=CLOSE_ONLY；否则 EXECUTED。"""
    if not handled:
        return ROLL_STATUS_SKIPPED_NO_POSITION
    return ROLL_STATUS_CLOSE_ONLY if close_only else ROLL_STATUS_EXECUTED


@dataclass
class RollFillLedger:
    """一次换月事件的成交回填账本（经典 engine 复用；CODE 报告不走此账本）。

    ``*_seen`` 按订单记录已计入的累计成交量，``*_notional`` 记录成交额；
    SHFE 平今/平昨双桶必须累计并做成交额加权，不能互相覆盖。
    """

    event: dict[str, object]
    close_order_ids: tuple[str, ...] = ()
    open_order_ids: tuple[str, ...] = ()
    close_only: bool = False
    close_seen: dict[str, Decimal] = field(default_factory=dict)
    open_seen: dict[str, Decimal] = field(default_factory=dict)
    close_notional: Decimal = Decimal("0")
    open_notional: Decimal = Decimal("0")

    @property
    def order_ids(self) -> tuple[str, ...]:
        return (*self.close_order_ids, *self.open_order_ids)

    @property
    def close_qty(self) -> Decimal:
        return sum(self.close_seen.values(), ZERO)

    @property
    def open_qty(self) -> Decimal:
        return sum(self.open_seen.values(), ZERO)

    def apply(
        self,
        order: Order,
        *,
        bar: Bar | None,
        trade_log: list[dict[str, object]],
    ) -> bool | None:
        """累计一笔换月成交并回填事件行。

        返回 ``None``：该订单不属于本账本；``False``：已累计但未完成；
        ``True``：本事件已满足完成条件（调用方应移除账本）。
        """
        if order.order_id not in self.order_ids:
            return None
        if bar is not None:
            self.event["exec_ts"] = bar.ts.isoformat()
            self.event["exec_bar_ts"] = bar.ts.isoformat()
        is_close = order.order_id in self.close_order_ids
        seen = self.close_seen if is_close else self.open_seen
        previous = seen.get(order.order_id, ZERO)
        current = Decimal(order.filled_quantity)
        price = order.avg_fill_price
        if current > previous and price is not None:
            delta = current - previous
            seen[order.order_id] = current
            if is_close:
                self.close_notional += delta * Decimal(price)
            else:
                self.open_notional += delta * Decimal(price)
        close_qty = self.close_qty
        open_qty = self.open_qty
        if close_qty > ZERO or open_qty > ZERO:
            self.event["cost"] = str(roll_cost(trade_log, self.order_ids))
        if close_qty > ZERO:
            self.event["filled_close_qty"] = str(close_qty)
            self.event["close_price"] = str(self.close_notional / close_qty)
        if open_qty > ZERO:
            self.event["filled_open_qty"] = str(open_qty)
            self.event["open_price"] = str(self.open_notional / open_qty)
        planned_close = Decimal(str(self.event.get("close_qty") or "0"))
        planned_open = Decimal(str(self.event.get("open_qty") or "0"))
        if close_qty >= planned_close and (
            self.close_only
            or planned_open <= ZERO
            or open_qty >= planned_open
        ):
            # B-6：CLOSE_ONLY 行级状态——平旧腿是真实成交，不用
            # SKIPPED_*（误导对账），也不记 EXECUTED（未完成完整换月）。
            self.event["status"] = (
                ROLL_STATUS_CLOSE_ONLY if self.close_only else ROLL_STATUS_EXECUTED
            )
            return True
        if close_qty > ZERO or open_qty > ZERO:
            self.event["status"] = ROLL_STATUS_PARTIAL
        return False


def build_roll_event_row(
    *,
    symbol: str,
    event: RollEvent,
    exec_ts: datetime | None,
    old_price: Decimal,
    new_price: Decimal,
    position: Position | None,
) -> dict[str, object]:
    """事件行（字段与用户策略/实盘 roll_plans 同构，报告可逐条复核）。

    ``old_price/new_price`` 是**实际执行价**（来自调用方注入的锚）。事件价与
    执行价天然可能相差约 12 小时，因此偏差只记录（``event_price_diff`` /
    ``event_price_diff_pct``），不做阈值判定；仅当偏差超过 5%（合约或交易日
    错配的信号）才记 ``price_check="suspicious"``。
    """
    diff_old, diff_new, pct_old, pct_new = event_price_diff(
        event, old_price, new_price
    )
    basis = new_price - old_price
    row: dict[str, object] = {
        "symbol": symbol,
        "old_contract": event.old_contract,
        "new_contract": event.new_contract,
        "ts": event.ts.isoformat(),
        "event_ts": event.ts.isoformat(),
        "decision_ts": event.ts.isoformat(),
        "exec_ts": exec_ts.isoformat() if exec_ts is not None else "",
        "exec_bar_ts": exec_ts.isoformat() if exec_ts is not None else "",
        "qty": str(position.quantity) if position is not None else "0",
        "direction": str(position.direction) if position is not None else "",
        "close_qty": "0",
        "open_qty": "0",
        "close_price": None,
        "open_price": None,
        "reduced_qty": "0",
        "cost": "NOT_APPLICABLE",
        "cost_basis_source": None,
        "filled_close_qty": "0",
        "filled_open_qty": "0",
        "trigger_source": "backtest",
        "status": "PENDING",
        "blocked_reasons": [],
        # 平旧/开新价由注入的锚给出；basis 只记录，不进 roll_cost，
        # 也不单列进权益（已由真实平/开自然体现在 PnL 里）。
        "old_price": str(old_price),
        "new_price": str(new_price),
        "price_source": "bars",
        "basis": str(basis),
        "gap": str(basis),
        "event_old_price": str(event.old_price),
        "event_new_price": str(event.new_price),
        "event_price_diff": {"old": float(diff_old), "new": float(diff_new)},
        "event_price_diff_pct": {"old": pct_old, "new": pct_new},
        "verified": event.verified,
    }
    if (
        abs(pct_old) > SUSPICIOUS_PRICE_DIFF_PCT
        or abs(pct_new) > SUSPICIOUS_PRICE_DIFF_PCT
    ):
        row["price_check"] = "suspicious"
    return row


def event_price_diff(
    event: RollEvent,
    old_price: Decimal,
    new_price: Decimal,
) -> tuple[Decimal, Decimal, float, float]:
    """bar 执行价相对事件价的偏差（仅记录；不阻断、不判 mismatch）。"""
    event_old = Decimal(event.old_price)
    event_new = Decimal(event.new_price)
    diff_old = old_price - event_old
    diff_new = new_price - event_new

    def _pct(diff: Decimal, base: Decimal) -> float:
        if base == 0:
            return 0.0
        return round(float(diff / base), 4)

    return diff_old, diff_new, _pct(diff_old, event_old), _pct(diff_new, event_new)


__all__ = [
    "BarRollPriceAnchor",
    "EventClockScheduler",
    "EventRollPriceAnchor",
    "ROLL_STATUS_CLOSE_ONLY",
    "ROLL_STATUS_EXECUTED",
    "ROLL_STATUS_PARTIAL",
    "ROLL_STATUS_REJECTED",
    "ROLL_STATUS_SKIPPED_NO_BAR",
    "ROLL_STATUS_SKIPPED_NO_POSITION",
    "RollBroker",
    "RollExecutionPlan",
    "RollExecutor",
    "RollFillLedger",
    "RollLeg",
    "RollPriceAnchor",
    "RollScheduleDecision",
    "RollScheduler",
    "SUSPICIOUS_PRICE_DIFF_PCT",
    "TradingDayFirstBarScheduler",
    "build_roll_event_row",
    "build_roll_orders",
    "event_price_diff",
    "force_fill_orders",
    "roll_cost",
    "roll_status_from_handled",
]
