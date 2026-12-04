"""回测换月共享执行机制单测（批次 3 A1）。

只测机制：计划/排序/价格锚/调度/force_fill/成交回填/状态/成本/报告行。
决策语义仍由经典 ``RollPolicy`` 与 CODE 逐仓全平全开各自决定，不在本文件覆盖；
经典/CODE 的完整回归由 ``tests/infrastructure/test_backtest_roll.py`` 与
``tests/application/test_strategy_backtest.py`` 负责。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.roll import RollEvent
from futures_trading.trading.application.roll_execution import (
    ROLL_STATUS_CLOSE_ONLY,
    ROLL_STATUS_EXECUTED,
    ROLL_STATUS_PARTIAL,
    ROLL_STATUS_SKIPPED_NO_POSITION,
    BarRollPriceAnchor,
    EventClockScheduler,
    EventRollPriceAnchor,
    RollExecutionPlan,
    RollExecutor,
    RollFillLedger,
    RollLeg,
    RollScheduleDecision,
    TradingDayFirstBarScheduler,
    build_roll_event_row,
    build_roll_orders,
    force_fill_orders,
    roll_status_from_handled,
)
from futures_trading.trading.domain.model.order import Offset, Order, PriceType
from futures_trading.trading.domain.model.signal import Direction

TS = datetime(2026, 1, 6, 9, 0)
DAY = date(2026, 1, 6)


def _leg(
    order_id: str,
    *,
    offset: Offset,
    price: str,
    contract: str = "rb9999",
    direction: Direction = Direction.LONG,
    quantity: str = "1",
    idempotency_key: str | None = None,
) -> RollLeg:
    return RollLeg(
        contract=contract,
        direction=direction,
        offset=offset,
        quantity=Quantity(Decimal(quantity)),
        price=Decimal(price),
        order_id=order_id,
        idempotency_key=idempotency_key or order_id,
    )


def _order(
    order_id: str,
    *,
    offset: Offset,
    filled: str = "0",
    avg_price: str | None = None,
) -> Order:
    order = Order(
        order_id=order_id,
        idempotency_key=order_id,
        instance_id="bt-1",
        contract="rb9999",
        symbol="rb",
        direction=Direction.LONG if offset is Offset.OPEN else Direction.SHORT,
        offset=offset,
        quantity=Quantity(Decimal("2")),
        price_type=PriceType.LIMIT,
        limit_price=Decimal("3000"),
    )
    order.filled_quantity = Quantity(Decimal(filled))
    order.avg_fill_price = Decimal(avg_price) if avg_price is not None else None
    return order


class _RecordingBroker:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Quantity, Price, datetime]] = []

    def force_fill(
        self,
        order: Order,
        quantity: Quantity,
        price: Price,
        ts: datetime,
    ) -> None:
        self.calls.append((order.order_id, quantity, price, ts))


class TestPriceAnchors:
    def test_bar_anchor_prefers_previous_close_and_uses_exec_open(self) -> None:
        anchor = BarRollPriceAnchor(
            prev_close=Decimal("3000"), bar_open=Decimal("3020")
        )
        assert anchor.old_price == Decimal("3000")
        assert anchor.new_price == Decimal("3020")

    def test_bar_anchor_first_bar_falls_back_to_open(self) -> None:
        anchor = BarRollPriceAnchor(prev_close=None, bar_open=Decimal("3020"))
        assert anchor.old_price == Decimal("3020")
        assert anchor.new_price == Decimal("3020")

    def test_event_anchor_keeps_event_prices(self) -> None:
        anchor = EventRollPriceAnchor(
            event_old_price=Decimal("3400"), event_new_price=Decimal("3700")
        )
        assert anchor.old_price == Decimal("3400")
        assert anchor.new_price == Decimal("3700")


class TestSchedulers:
    def test_trading_day_scheduler_skips_when_event_day_has_no_bar(self) -> None:
        decision = TradingDayFirstBarScheduler(
            event_trading_day=date(2026, 1, 5),
            bar_trading_day=DAY,
            bar_is_day_first=True,
        ).decide(event_ts=TS, bar_ts=TS)
        assert decision is RollScheduleDecision.SKIP

    def test_trading_day_scheduler_waits_future_or_non_first_bar(self) -> None:
        future = TradingDayFirstBarScheduler(
            event_trading_day=date(2026, 1, 7),
            bar_trading_day=DAY,
            bar_is_day_first=True,
        ).decide(event_ts=TS, bar_ts=TS)
        not_first = TradingDayFirstBarScheduler(
            event_trading_day=DAY,
            bar_trading_day=DAY,
            bar_is_day_first=False,
        ).decide(event_ts=TS, bar_ts=TS)
        assert future is RollScheduleDecision.WAIT
        assert not_first is RollScheduleDecision.WAIT

    def test_trading_day_scheduler_executes_on_first_bar(self) -> None:
        decision = TradingDayFirstBarScheduler(
            event_trading_day=DAY,
            bar_trading_day=DAY,
            bar_is_day_first=True,
        ).decide(event_ts=TS, bar_ts=TS)
        assert decision is RollScheduleDecision.EXECUTE

    def test_event_clock_is_due_at_or_after_event_ts(self) -> None:
        scheduler = EventClockScheduler()
        assert scheduler.is_due(TS, TS)
        assert scheduler.is_due(TS, TS.replace(minute=1))
        assert not scheduler.is_due(TS, TS - timedelta(minutes=1))


class TestExecutionPlan:
    def test_ordered_legs_put_close_before_open(self) -> None:
        close = _leg("C", offset=Offset.CLOSE_YESTERDAY, price="3000")
        open_leg = _leg("O", offset=Offset.OPEN, price="3020")
        # 即使调用方先放 open 再放 close，计划仍先平后开。
        plan = RollExecutionPlan(
            symbol="rb",
            exec_ts=TS,
            close_legs=(close,),
            open_legs=(open_leg,),
        )
        assert [leg.order_id for leg in plan.ordered_legs()] == ["C", "O"]

    def test_build_orders_preserves_identity_and_order(self) -> None:
        plan = RollExecutionPlan(
            symbol="rb",
            exec_ts=TS,
            close_legs=(
                _leg("ROLL-C-1", offset=Offset.CLOSE, price="3000"),
            ),
            open_legs=(
                _leg("ROLL-O-1", offset=Offset.OPEN, price="3020"),
            ),
        )
        orders = build_roll_orders(plan, "bt-1")
        assert [order.order_id for order in orders] == ["ROLL-C-1", "ROLL-O-1"]
        assert [order.idempotency_key for order in orders] == ["ROLL-C-1", "ROLL-O-1"]
        assert [order.offset for order in orders] == [Offset.CLOSE, Offset.OPEN]
        assert [Decimal(order.limit_price or 0) for order in orders] == [
            Decimal("3000"),
            Decimal("3020"),
        ]


class TestForceFill:
    def test_force_fill_uses_order_price_in_close_open_order(self) -> None:
        plan = RollExecutionPlan(
            symbol="rb",
            exec_ts=TS,
            close_legs=(_leg("C", offset=Offset.CLOSE, price="3000"),),
            open_legs=(_leg("O", offset=Offset.OPEN, price="3020"),),
        )
        orders = build_roll_orders(plan, "bt-1")
        broker = _RecordingBroker()
        force_fill_orders(orders, broker, TS)
        assert [call[0] for call in broker.calls] == ["C", "O"]
        assert [call[2] for call in broker.calls] == [
            Price(Decimal("3000")),
            Price(Decimal("3020")),
        ]


class TestRollExecutor:
    def test_execute_builds_and_force_fills_in_close_open_order(self) -> None:
        plan = RollExecutionPlan(
            symbol="rb",
            exec_ts=TS,
            close_legs=(_leg("C", offset=Offset.CLOSE, price="3000"),),
            open_legs=(_leg("O", offset=Offset.OPEN, price="3020"),),
        )
        broker = _RecordingBroker()
        orders = RollExecutor.execute(plan, "bt-1", broker, TS)
        assert [order.order_id for order in orders] == ["C", "O"]
        assert [call[0] for call in broker.calls] == ["C", "O"]
        assert [call[2] for call in broker.calls] == [
            Price(Decimal("3000")),
            Price(Decimal("3020")),
        ]


class TestFillLedger:
    def _event(self) -> dict[str, object]:
        return {
            "status": "EXECUTING",
            "close_qty": "2",
            "open_qty": "2",
            "cost": "NOT_APPLICABLE",
            "filled_close_qty": "0",
            "filled_open_qty": "0",
        }

    def test_ledger_records_partial_then_executed_and_cost(self) -> None:
        event = self._event()
        ledger = RollFillLedger(
            event=event,
            close_order_ids=("C",),
            open_order_ids=("O",),
        )
        trade_log = [{"order_id": "C", "commission": "10"}]
        assert (
            ledger.apply(
                _order("C", offset=Offset.CLOSE, filled="2", avg_price="3000"),
                bar=None,
                trade_log=trade_log,
            )
            is False
        )
        assert event["status"] == ROLL_STATUS_PARTIAL
        assert event["close_price"] == "3000"
        assert event["cost"] == "10"
        trade_log.append({"order_id": "O", "commission": "12"})
        assert (
            ledger.apply(
                _order("O", offset=Offset.OPEN, filled="2", avg_price="3020"),
                bar=None,
                trade_log=trade_log,
            )
            is True
        )
        assert event["status"] == ROLL_STATUS_EXECUTED
        assert event["open_price"] == "3020"
        assert event["cost"] == "22"

    def test_ledger_close_only_completes_without_open(self) -> None:
        event = self._event()
        ledger = RollFillLedger(
            event=event,
            close_order_ids=("C",),
            open_order_ids=("O",),
            close_only=True,
        )
        assert (
            ledger.apply(
                _order("C", offset=Offset.CLOSE, filled="2", avg_price="3000"),
                bar=None,
                trade_log=[{"order_id": "C", "commission": "10"}],
            )
            is True
        )
        assert event["status"] == ROLL_STATUS_CLOSE_ONLY
        assert event["filled_open_qty"] == "0"

    def test_ledger_ignores_unrelated_order(self) -> None:
        event = self._event()
        ledger = RollFillLedger(event=event, close_order_ids=("C",))
        assert (
            ledger.apply(
                _order("X", offset=Offset.CLOSE, filled="1", avg_price="3000"),
                bar=None,
                trade_log=[],
            )
            is None
        )
        assert event["status"] == "EXECUTING"


class TestReportRow:
    def test_suspicious_event_price_is_marked(self) -> None:
        event = RollEvent(
            symbol="rb",
            ts=TS,
            old_contract="rb2505",
            new_contract="rb2510",
            old_price=Decimal("3000"),
            new_price=Decimal("4000"),
        )
        row = build_roll_event_row(
            symbol="rb",
            event=event,
            exec_ts=TS,
            old_price=Decimal("3300"),
            new_price=Decimal("4300"),
            position=None,
        )
        assert row["price_check"] == "suspicious"
        assert row["price_source"] == "bars"
        assert row["basis"] == "1000"

    def test_normal_event_price_has_no_suspicious_flag(self) -> None:
        event = RollEvent(
            symbol="rb",
            ts=TS,
            old_contract="rb2505",
            new_contract="rb2510",
            old_price=Decimal("3000"),
            new_price=Decimal("3020"),
        )
        row = build_roll_event_row(
            symbol="rb",
            event=event,
            exec_ts=TS,
            old_price=Decimal("3010"),
            new_price=Decimal("3030"),
            position=None,
        )
        assert "price_check" not in row


class TestStatusHelper:
    def test_code_status_from_handled(self) -> None:
        assert roll_status_from_handled(0, False) == ROLL_STATUS_SKIPPED_NO_POSITION
        assert roll_status_from_handled(1, True) == ROLL_STATUS_CLOSE_ONLY
        assert roll_status_from_handled(1, False) == ROLL_STATUS_EXECUTED
