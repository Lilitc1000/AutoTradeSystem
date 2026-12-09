"""内置回测语义共享机制（批次 3 A2b）。

本模块是经典 ``BacktestEngine`` 与 ``BuiltinSignalRuntime`` 的**唯一**内置
回测语义实现，按设计页 §D0b.1 下沉以下机制：

- 合约归属 / 换月 offset 映射（``belongs_to`` / ``ROLL_OFFSET_TO_ORDER``）；
- 复权增量序列 ``AdjustedBarSeries``（difference/ratio/none 与经典逐位一致）；
- sizing ATR ``atr_of``（吃 raw 历史，真实点数）；
- B-6 裁决缓存 ``VerdictTracker``；
- 风险事件 ``RiskEventLog``（含 broker 拒单转发）；
- 交易日切换 ``roll_positions_to_new_day`` 与日亏重置 ``DailyPnlTracker``；
- 成交入账 ``InstanceFillApplier`` / 换月回填 ``RollFillBook``；
- 换月编排 ``BuiltinRollCoordinator``（事件游标/调度/RollPolicy/B-6/腿/状态）。

边界（设计页 §D0b.2）：
- 事件轴、历史喂入时机、执行序列取价来源、信号调用位置、未来函数水位、
  runtime 协议与权益回调**不在此模块**，由经典/内置各自保留；
- CODE ``StrategyRuntime`` 的逐仓全平全开/事件价/事件时钟、IR 引擎不接入；
- 本模块不得 import ``BacktestEngine``/``BuiltinSignalRuntime``，避免
  application → infrastructure → application 循环。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from futures_trading.common.instrument import SHFE_LIKE_EXCHANGES
from futures_trading.common.order_contract import Offset
from futures_trading.common.risk_severity import RiskSeverity

from .....common.market_data_dto import Bar
from .....common.trading_calendar import trading_day_of
from .....common.types import ZERO, Money, Price, Quantity
from ....domain.model.order import Order
from ....domain.model.position import Fill, Position
from ....domain.model.strategy import StrategyInstance
from ....domain.roll_policy import (
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_OFFSET_CLOSE,
    ROLL_OFFSET_CLOSE_TODAY,
    ROLL_OFFSET_CLOSE_YESTERDAY,
    RollInput,
    RollPolicy,
)
from ...roll import (
    ROLL_VERDICT_MAX_LAG,
    BarRollPriceAnchor,
    RollEvent,
    RollExecutionPlan,
    RollExecutor,
    RollFillLedger,
    RollLeg,
    RollScheduleDecision,
    RollVerdict,
    TradingDayFirstBarScheduler,
    build_roll_event_row,
    validate_roll_adjust,
)
from .signal_pipeline import SignalOutcome


def belongs_to(symbol: str, contract: str) -> bool:
    """contract 是否属于 symbol（含 rb9999 主连标签，大小写不敏感）。"""
    if not symbol or not contract:
        return False
    prefix = symbol.strip().lower()
    value = contract.strip().lower()
    return value.startswith(prefix) and value[len(prefix) :].isdigit()


ROLL_OFFSET_TO_ORDER: dict[str, Offset] = {
    ROLL_OFFSET_CLOSE: Offset.CLOSE,
    ROLL_OFFSET_CLOSE_TODAY: Offset.CLOSE_TODAY,
    ROLL_OFFSET_CLOSE_YESTERDAY: Offset.CLOSE_YESTERDAY,
}


def roll_positions_to_new_day(instance: StrategyInstance, broker: object) -> None:
    """交易日切换：实例与 broker 的今仓同时转昨仓（两处持仓必须同源）。"""
    for position in instance.positions.values():
        position.roll_new_year()
    broker.roll_positions_to_new_day()  # type: ignore[attr-defined]


class DailyPnlTracker:
    """日亏重置（单日亏损限额按日计；跨日必须清零）。

    只承载「当前自然日」状态；调用时机由事件轴决定（经典按 bar ts、
    内置按执行/信号 bar 收盘时间），因此本类不自行取时钟。
    """

    def __init__(
        self, instance: StrategyInstance, current_day: date | None = None
    ) -> None:
        self._instance = instance
        self._current_day = current_day

    def reset_if_new_day(self, day: date) -> None:
        if self._current_day is None:
            self._current_day = day
        elif day != self._current_day:
            self._instance.daily_pnl = Money(ZERO)
            self._current_day = day


def atr_of(history: list[Bar]) -> Decimal:
    """sizing ATR 吃 raw 序列（真实点数；无足够历史给非零值）。"""
    if len(history) < 2:
        return Decimal("1")
    trs = [
        max(
            Decimal(b.high) - Decimal(b.low),
            abs(Decimal(b.high) - Decimal(b.close)),
            abs(Decimal(b.low) - Decimal(b.close)),
        )
        for b in history[-20:]
    ]
    atr = sum(trs, Decimal("0")) / Decimal(len(trs))
    return atr if atr > ZERO else Decimal("1")


class AdjustedBarSeries:
    """后复权序列的增量游标（与经典 engine ``_adjusted_bar`` 逐位一致）。

    difference：pending_gap 初始 = 全部事件 gap 之和，事件交易日 <= bar
    交易日时扣减（加减精确，与 ``adjust_bars`` 全量求和逐位一致）；
    ratio：每根按剩余事件重算因子（避免连除舍入）。
    """

    def __init__(
        self,
        roll_by_symbol: Mapping[str, list[RollEvent]],
        roll_adjust: str,
        event_trading_day: Callable[[str, RollEvent], date],
    ) -> None:
        self._roll_adjust = validate_roll_adjust(roll_adjust)
        self._timelines: dict[str, list[tuple[date, RollEvent]]] = {}
        self._cursor: dict[str, int] = {}
        self._gap: dict[str, Decimal] = {}
        for symbol, events in roll_by_symbol.items():
            if roll_adjust == "none" or not events:
                self._timelines[symbol] = []
                self._cursor[symbol] = 0
                self._gap[symbol] = ZERO
                continue
            timeline = [
                (event_trading_day(symbol, event), event) for event in events
            ]
            self._timelines[symbol] = timeline
            self._cursor[symbol] = 0
            self._gap[symbol] = sum((event.gap for _, event in timeline), ZERO)

    def adjusted_bar(self, symbol: str, bar: Bar, bar_td: date) -> Bar:
        timeline = self._timelines.get(symbol)
        if not timeline:
            return bar
        cursor = self._cursor[symbol]
        while cursor < len(timeline) and timeline[cursor][0] <= bar_td:
            cursor += 1
        self._cursor[symbol] = cursor
        later = timeline[cursor:]
        if not later:
            self._gap[symbol] = ZERO
            return bar
        if self._roll_adjust == "difference":
            offset = sum((event.gap for _, event in later), ZERO)
            self._gap[symbol] = offset
            if offset == ZERO:
                return bar
            return replace(
                bar,
                open=Price(Decimal(bar.open) + offset),
                high=Price(Decimal(bar.high) + offset),
                low=Price(Decimal(bar.low) + offset),
                close=Price(Decimal(bar.close) + offset),
                adj=True,
            )
        factor = Decimal("1")
        for _, event in later:
            if event.old_price != 0:
                factor *= event.new_price / event.old_price
        if factor == 1:
            return bar
        return replace(
            bar,
            open=Price(Decimal(bar.open) * factor),
            high=Price(Decimal(bar.high) * factor),
            low=Price(Decimal(bar.low) * factor),
            close=Price(Decimal(bar.close) * factor),
            adj=True,
            adj_factor=factor,
        )


class VerdictTracker:
    """B-6 换月裁决缓存：每根已收信号 bar 后只写既有结论，换月根只读。"""

    def __init__(self, instance: StrategyInstance) -> None:
        self._instance = instance
        self._seq: dict[str, int] = {}
        self._last: dict[str, RollVerdict] = {}

    def last(self, symbol: str) -> RollVerdict | None:
        return self._last.get(symbol)

    def seq(self, symbol: str) -> int:
        return self._seq.get(symbol, 0)

    def update(
        self, bars_now: Mapping[str, Bar], outcomes: list[SignalOutcome]
    ) -> None:
        by_symbol: dict[str, list[SignalOutcome]] = {}
        for outcome in outcomes:
            by_symbol.setdefault(outcome.signal.symbol, []).append(outcome)
        for symbol, bar in bars_now.items():
            self._seq[symbol] = self._seq.get(symbol, 0) + 1
            self._last[symbol] = self._derive(
                symbol,
                bar.ts + timedelta(minutes=bar.interval_minutes),
                by_symbol.get(symbol, []),
            )

    def _derive(
        self, symbol: str, ts: datetime, outcomes: list[SignalOutcome]
    ) -> RollVerdict:
        seq = self._seq.get(symbol, 0)
        executed = [
            outcome for outcome in outcomes if outcome.status == "EXECUTED"
        ]
        if executed:
            last = executed[-1]
            direction = last.signal.direction
            position = self._symbol_position(symbol)
            if position is not None and position.direction is not direction:
                # EXECUTED 平仓：本根已提交平仓指令（INV-B6-1 只读该结论）。
                return RollVerdict("FLAT", None, ts, seq)
            return RollVerdict("HOLD", direction, ts, seq)
        position = self._symbol_position(symbol)
        if position is not None:
            return RollVerdict("HOLD", position.direction, ts, seq)
        return RollVerdict("FLAT", None, ts, seq)

    def _symbol_position(self, symbol: str) -> Position | None:
        for position in self._instance.open_positions():
            if belongs_to(symbol, position.contract):
                return position
        return None


class RollFillBook:
    """换月成交回填外层：账本列表与成交流水由调用方持有（报告口径唯一）。"""

    def __init__(
        self,
        pending: list[RollFillLedger],
        trade_log: list[dict[str, object]],
    ) -> None:
        self._pending = pending
        self._trade_log = trade_log

    def record(
        self, order: Order, bars_now: Mapping[str, Bar] | None = None
    ) -> None:
        """把换月订单的实际成交价/执行 bar 回填到事件（报告可复核）。"""
        bar = bars_now.get(order.symbol) if bars_now else None
        for pending in list(self._pending):
            outcome = pending.apply(
                order, bar=bar, trade_log=self._trade_log
            )
            if outcome is None:
                continue
            if outcome:
                self._pending.remove(pending)
            return


class InstanceFillApplier:
    """实例侧成交入账（INV-4/INV-6）：CLOSE 先于 OPEN、单合约标签、反向拒单。"""

    def __init__(
        self,
        instance: StrategyInstance,
        instruments: Mapping[str, object],
        risk_events: RiskEventLog,
        roll_fills: RollFillBook,
    ) -> None:
        self._instance = instance
        self._instruments = instruments
        self._risk_events = risk_events
        self._roll_fills = roll_fills

    def apply_fills(
        self, filled: list[Order], bars_now: Mapping[str, Bar] | None = None
    ) -> None:
        # INV-6：同一时刻 CLOSE 类必须先于 OPEN 应用（稳定排序，同类保持提交序）。
        for order in sorted(filled, key=lambda item: item.offset is Offset.OPEN):
            if order.avg_fill_price is None:
                continue
            instrument = self._instruments.get(order.symbol) or self._instruments.get(
                order.contract
            )
            if instrument is None:
                continue
            fill = Fill(
                quantity=Quantity(order.filled_quantity),
                price=Price(order.avg_fill_price),
            )
            if order.offset is Offset.OPEN:
                same = self._instance.positions.get(order.contract)
                if (
                    same is not None
                    and not same.is_flat()
                    and same.direction is not order.direction
                ):
                    self._risk_events.record(
                        "OPPOSITE_POSITION",
                        f"{order.symbol}/{order.contract} 已有反向持仓，"
                        f"拒绝开仓 {order.direction}",
                    )
                    continue
                conflict = [
                    position
                    for position in self._instance.open_positions()
                    if position.contract != order.contract
                    and belongs_to(order.symbol, position.contract)
                ]
                if conflict:
                    self._risk_events.record(
                        "CONTRACT_CONFLICT",
                        f"{order.symbol} 已有持仓 {conflict[0].contract}，"
                        f"拒绝开仓 {order.contract}",
                    )
                    continue
                position = self._instance.position_for(
                    order.contract,
                    order.direction,
                    instrument.multiplier,  # type: ignore[attr-defined]
                )
                position.add(fill)
            else:
                existing = self._instance.positions.get(order.contract)
                if existing is not None and not existing.is_flat():
                    realized = self._reduce_instance_position(existing, order, fill)
                    self._instance.daily_pnl = Money(
                        Decimal(self._instance.daily_pnl) + Decimal(realized)
                    )
                    if existing.is_flat():
                        self._instance.close_position(order.contract)
            self._roll_fills.record(order, bars_now)

    @staticmethod
    def _reduce_instance_position(
        position: Position, order: Order, fill: Fill
    ) -> Decimal:
        """实例持仓按订单开平标志扣减（与 broker 今昨桶同序，禁止只减总量）。"""
        if order.offset is Offset.CLOSE_TODAY:
            return Decimal(position.reduce(fill, close_today=True))
        if order.offset is Offset.CLOSE_YESTERDAY:
            return Decimal(position.reduce(fill, close_today=False))
        quantity = Decimal(fill.quantity)
        today_qty = min(Decimal(position.today_quantity), quantity)
        realized = ZERO
        if today_qty > ZERO:
            realized += Decimal(
                position.reduce(
                    Fill(Quantity(today_qty), fill.price), close_today=True
                )
            )
        rest = quantity - today_qty
        if rest > ZERO:
            realized += Decimal(
                position.reduce(Fill(Quantity(rest), fill.price), close_today=False)
            )
        return realized


class RiskEventLog:
    """风险事件 sink；broker 拒单必须转发为报告可见的 risk_event。"""

    def __init__(self) -> None:
        self.rows: list[dict[str, object]] = []

    def __iter__(self) -> Iterator[dict[str, object]]:
        return iter(self.rows)

    def __len__(self) -> int:
        return len(self.rows)

    def record(
        self, code: str, detail: str, *, ts: str = "", severity: RiskSeverity | str = ""
    ) -> None:
        row: dict[str, object] = {"code": code, "detail": detail, "ts": ts}
        if severity:
            row["severity"] = severity
        self.rows.append(row)

    def drain_broker_rejections(self, broker: object) -> None:
        """把撮合层拒单（设计 A-3）转成 risk_events，保证报告可见。"""
        for row in broker.drain_rejected_fills():  # type: ignore[attr-defined]
            ts = row.get("ts")
            self.record(
                str(row.get("reason") or "OPPOSITE_POSITION"),
                f"{row.get('symbol')}/{row.get('contract')} 已有反向持仓，"
                f"拒绝 {row.get('direction')} OPEN（order={row.get('order_id')}）",
                ts=ts.isoformat() if isinstance(ts, datetime) else str(ts or ""),
            )


class BuiltinRollCoordinator:
    """经典/内置共用的换月编排（事件游标/调度/RollPolicy/B-6/腿/状态/风险）。

    只处理当前时间戳有执行 bar 的品种；事件交易日无任何 bar 时记
    ``SKIPPED_NO_BAR``，未到期则等待。调用方差异只通过 ``prev_close``
    getter、``last_contract`` 映射与返回行的消费方式注入。
    """

    def __init__(
        self,
        *,
        instance: StrategyInstance,
        broker: object,
        instruments: Mapping[str, object],
        roll_by_symbol: Mapping[str, list[RollEvent]],
        position_cap: Quantity | None,
        risk_events: RiskEventLog,
        pending_rolls: list[RollFillLedger],
        fills: InstanceFillApplier,
        verdicts: VerdictTracker,
        last_contract: Mapping[str, str],
    ) -> None:
        self._instance = instance
        self._broker = broker
        self._instruments = instruments
        self._roll_by_symbol = roll_by_symbol
        self._position_cap = position_cap
        self._risk_events = risk_events
        self._pending_rolls = pending_rolls
        self._fills = fills
        self._verdicts = verdicts
        self._last_contract = last_contract
        self._roll_policy = RollPolicy()
        self._roll_cursor: dict[str, int] = {
            symbol: 0 for symbol in roll_by_symbol
        }
        self._bar_trading_day: dict[str, date] = {}
        self._event_trading_day: dict[tuple[str, datetime], date] = {}

    def event_trading_day(self, symbol: str, event: RollEvent) -> date:
        """事件所属交易日（与 bar 同源；日历不可用即抛错）。"""
        key = (symbol, event.ts)
        cached = self._event_trading_day.get(key)
        if cached is None:
            cached = trading_day_of(event.ts)
            self._event_trading_day[key] = cached
        return cached

    def advance(
        self,
        execution_bars: Mapping[str, Bar],
        prev_close: Callable[[str], Price | None],
    ) -> list[dict[str, object]]:
        """按执行序列推进换月，返回本时间戳产生的报告行。"""
        rows: list[dict[str, object]] = []
        for symbol, events in self._roll_by_symbol.items():
            bar = execution_bars.get(symbol)
            if bar is None:
                continue
            bar_trading_day = trading_day_of(bar.ts)
            day_first = self._bar_trading_day.get(symbol) != bar_trading_day
            cursor = self._roll_cursor[symbol]
            previous = prev_close(symbol)
            while cursor < len(events):
                event = events[cursor]
                decision = TradingDayFirstBarScheduler(
                    event_trading_day=self.event_trading_day(symbol, event),
                    bar_trading_day=bar_trading_day,
                    bar_is_day_first=day_first,
                ).decide(event.ts, bar.ts)
                if decision is RollScheduleDecision.SKIP:
                    rows.append(self._skip_roll(symbol, event))
                    cursor += 1
                    continue
                if decision is RollScheduleDecision.WAIT:
                    break
                rows.append(self._roll_symbol(symbol, event, bar, previous))
                cursor += 1
            self._roll_cursor[symbol] = cursor
            self._bar_trading_day[symbol] = bar_trading_day
        return rows

    def _roll_symbol(
        self,
        symbol: str,
        event: RollEvent,
        bar: Bar,
        prev_close: Price | None,
    ) -> dict[str, object]:
        """单条换月事件：校验不变量 → RollPolicy → force_fill 平旧开新。"""
        anchor = BarRollPriceAnchor(
            prev_close=Decimal(prev_close) if prev_close is not None else None,
            bar_open=Decimal(bar.open),
        )
        old_price = anchor.old_price
        new_price = anchor.new_price
        positions = [
            position
            for position in self._instance.open_positions()
            if belongs_to(symbol, position.contract)
        ]
        row = build_roll_event_row(
            symbol=symbol,
            event=event,
            exec_ts=bar.ts,
            old_price=old_price,
            new_price=new_price,
            position=positions[0] if positions else None,
        )
        if not positions:
            row["status"] = "SKIPPED_NO_POSITION"
            return row
        if len(positions) > 1:
            return self._reject_roll(
                row,
                "CONTRACT_CONFLICT",
                f"{symbol} 同时存在多个合约持仓 "
                f"{[p.contract for p in positions]}",
            )
        position = positions[0]
        label = bar.contract or self._last_contract.get(symbol) or position.contract
        if label != position.contract:
            return self._reject_roll(
                row,
                "CONTRACT_CONFLICT",
                f"{symbol} 持仓 {position.contract} 与当前标签 {label} 不一致",
            )
        broker_position = self._broker.positions.get(  # type: ignore[attr-defined]
            (self._instance.instance_id, position.contract)
        )
        if (
            broker_position is None
            or broker_position.quantity != position.quantity
            or broker_position.direction is not position.direction
        ):
            return self._reject_roll(
                row,
                "POSITION_MISMATCH",
                f"{symbol}/{position.contract} 实例与撮合账本持仓不一致",
            )

        instrument = self._instruments.get(symbol) or self._instruments.get(
            position.contract
        )
        shfe_like = (
            instrument.exchange in SHFE_LIKE_EXCHANGES  # type: ignore[attr-defined]
            if instrument is not None
            else None
        )
        decision = self._roll_policy.decide(
            RollInput(
                symbol=symbol,
                old_contract=event.old_contract,
                new_contract=event.new_contract,
                direction=position.direction,
                net_qty=position.quantity,
                strategy_qty=position.quantity,
                manual_qty=Quantity(ZERO),
                today_qty=position.today_quantity,
                yesterday_qty=position.yesterday_quantity,
                position_cap_remaining=self._position_cap,
                cost_basis_price=position.avg_price,
                quote_ready=True,
                shfe_like=shfe_like,
            )
        )
        row["qty"] = str(decision.planned_qty)
        row["close_qty"] = str(decision.close_qty)
        row["open_qty"] = str(decision.open_qty)
        row["reduced_qty"] = str(decision.reduced_qty)
        row["blocked_reasons"] = list(decision.blocked_reasons)
        row["cost_basis_source"] = decision.cost_basis_source
        if (
            decision.manual_required
            or not decision.executable
            or decision.close_qty <= ZERO
        ):
            row["status"] = decision.initial_status
            return row

        verdict = self._verdicts.last(symbol)
        lag = (
            self._verdicts.seq(symbol) - verdict.seq
            if verdict is not None
            else 0
        )
        row["verdict_action"] = verdict.action if verdict is not None else None
        row["verdict_direction"] = (
            verdict.direction.value
            if verdict is not None and verdict.direction is not None
            else None
        )
        row["verdict_ts"] = (
            verdict.ts.isoformat()
            if verdict is not None and verdict.ts is not None
            else None
        )
        close_only = True
        reason = "VERDICT_MISSING"
        if verdict is None:
            pass
        elif lag > ROLL_VERDICT_MAX_LAG:
            reason = "VERDICT_STALE"
        elif verdict.action != "HOLD" or verdict.direction is not position.direction:
            reason = "SIGNAL_EXIT"
        else:
            close_only = False
            reason = ""

        self._broker.cancel_pending(symbol)  # type: ignore[attr-defined]
        stamp = f"{symbol}-{bar.ts.strftime('%Y%m%d%H%M')}"
        close_legs = [
            RollLeg(
                contract=position.contract,
                direction=position.direction.opposite,
                offset=ROLL_OFFSET_TO_ORDER[leg.offset],
                quantity=leg.quantity,
                price=old_price,
                order_id=f"ROLL-C-{stamp}-{index}",
                idempotency_key=f"ROLL-C-{stamp}-{index}",
            )
            for index, leg in enumerate(decision.close_legs)
        ]
        open_legs = (
            []
            if close_only
            else [
                RollLeg(
                    contract=label,
                    direction=position.direction,
                    offset=Offset.OPEN,
                    quantity=leg.quantity,
                    price=new_price,
                    order_id=f"ROLL-O-{stamp}-{index}",
                    idempotency_key=f"ROLL-O-{stamp}-{index}",
                )
                for index, leg in enumerate(decision.open_legs)
                if leg.leg_group == ROLL_LEG_GROUP_STRATEGY
            ]
        )
        plan = RollExecutionPlan(
            symbol=symbol,
            exec_ts=bar.ts,
            close_legs=tuple(close_legs),
            open_legs=tuple(open_legs),
            close_only=close_only,
            reason=reason if close_only else None,
        )
        orders = RollExecutor.execute(
            plan, self._instance.instance_id, self._broker, bar.ts  # type: ignore[arg-type]
        )

        row["status"] = "EXECUTING"
        if close_only:
            row["open_qty"] = "0"
            row["reason"] = reason
        else:
            row["reason"] = None
        pending = RollFillLedger(
            event=row,
            close_order_ids=tuple(
                order.order_id for order in orders if order.offset is not Offset.OPEN
            ),
            open_order_ids=tuple(
                order.order_id for order in orders if order.offset is Offset.OPEN
            ),
            close_only=close_only,
        )
        self._pending_rolls.append(pending)
        self._fills.apply_fills(orders)
        if close_only:
            exec_ts = bar.ts.isoformat()
            detail = (
                f"{symbol} 换月只平旧（{reason}）"
                f" verdict={row['verdict_action']}/{row['verdict_direction']}/"
                f"{row['verdict_ts']}"
            )
            self._risk_events.record(
                "ROLL_CLOSE_ONLY", detail, ts=exec_ts, severity="INFO"
            )
            if reason != "SIGNAL_EXIT":
                self._risk_events.record(
                    "RISK_ROLL_VERDICT_MISSING",
                    f"{symbol} 换月裁决{reason}，fail-closed 只平旧不开新"
                    f"（{detail}）",
                    ts=exec_ts,
                    severity=RiskSeverity.HIGH,
                )
        return row

    @staticmethod
    def _skip_roll(symbol: str, event: RollEvent) -> dict[str, object]:
        """事件所属交易日在行情里没有任何 bar：一次性跳过并留痕（不重试）。"""
        row = build_roll_event_row(
            symbol=symbol,
            event=event,
            exec_ts=None,
            old_price=Decimal(event.old_price),
            new_price=Decimal(event.new_price),
            position=None,
        )
        row["status"] = "SKIPPED_NO_BAR"
        row["price_source"] = "event"
        return row

    def _reject_roll(
        self, row: dict[str, object], code: str, detail: str
    ) -> dict[str, object]:
        """拒绝该笔换月并记风险事件；不抛 InvariantViolationError（F5/U3）。"""
        row["status"] = "REJECTED"
        existing = row.get("blocked_reasons")
        reasons = list(existing) if isinstance(existing, list) else []
        reasons.append(code)
        row["blocked_reasons"] = reasons
        self._risk_events.record(code, detail, ts=str(row.get("exec_bar_ts") or ""))
        return row


__all__ = [
    "AdjustedBarSeries",
    "BuiltinRollCoordinator",
    "DailyPnlTracker",
    "InstanceFillApplier",
    "ROLL_OFFSET_TO_ORDER",
    "RiskEventLog",
    "RollFillBook",
    "VerdictTracker",
    "atr_of",
    "belongs_to",
    "roll_positions_to_new_day",
]
