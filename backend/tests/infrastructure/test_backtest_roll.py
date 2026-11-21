"""经典回测换月：RollPolicy 决策、下一根 bar 成交、缩量与事件字段（Wave RC-F2）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.dtos import Bar
from futures_trading.trading.application.strategy import SignalGenerator
from futures_trading.trading.domain.model.order import Offset, Order, PriceType
from futures_trading.trading.domain.model.signal import Direction
from futures_trading.trading.domain.model.strategy import StrategyType
from futures_trading.trading.infrastructure.backtest.backtest_broker import BacktestBroker
from futures_trading.trading.infrastructure.backtest.engine import (
    BacktestConfig,
    BacktestEngine,
)
from futures_trading.trading.infrastructure.backtest.market_data import BacktestMarketData
from tests.support.cost import legacy_cost_model

BASE = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


class _NoSignal(SignalGenerator):
    def on_bar(self, _bars, _instance, _ts):  # noqa: ANN001, ANN201
        return []


def _bars(count: int = 6, *, switch_at: int = 2) -> list[Bar]:
    rows: list[Bar] = []
    for index in range(count):
        contract = "rb2510" if index < switch_at else "rb2605"
        price = Decimal("3500")
        rows.append(
            Bar(
                symbol="rb",
                interval_minutes=1,
                ts=BASE + timedelta(minutes=index),
                open=price,
                high=price + Decimal("5"),
                low=price - Decimal("5"),
                close=price,
                volume=Quantity(Decimal("100")),
                contract=contract,
            )
        )
    return rows


def _engine(
    bars: list[Bar], *, cap: str | None = None
) -> BacktestEngine:
    instrument = get_instrument("rb")
    cost_model = legacy_cost_model()
    config = BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        universe=("rb",),
        params={},
        position_cap_per_symbol=(
            Quantity(Decimal(cap)) if cap is not None else None
        ),
        cost_model=cost_model,
    )
    broker = BacktestBroker(
        initial_capital=Decimal("1000000"),
        cost_model=cost_model,
        instruments={"rb": instrument},
    )
    engine = BacktestEngine(
        config,
        BacktestMarketData({"rb": bars}),
        broker,
        {"rb": instrument},
    )
    engine.generator = _NoSignal()
    return engine


def _seed_position(engine: BacktestEngine, quantity: str) -> None:
    """在旧合约预置一笔持仓（broker + instance 两份账本同步）。"""
    order = Order(
        order_id="seed-open",
        idempotency_key="seed-open",
        instance_id=engine.instance.instance_id,
        contract="rb2510",
        symbol="rb",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=Quantity(Decimal(quantity)),
        price_type=PriceType.MARKET,
    )
    engine.broker.force_fill(order, order.quantity, Price(Decimal("3500")), BASE)
    engine._apply_fills([order])  # noqa: SLF001 - 测试需同步 instance 账本


class TestClassicRollPolicy:
    def test_happy_path_closes_old_then_opens_new_on_next_bar(self) -> None:
        bars = _bars()
        engine = _engine(bars)
        _seed_position(engine, "2")
        result = engine.run()

        assert len(result.roll_events) == 1
        event = result.roll_events[0]
        assert event["status"] == "EXECUTED"
        assert event["symbol"] == "rb"
        assert event["old_contract"] == "rb2510"
        assert event["new_contract"] == "rb2605"
        assert event["direction"] == "LONG"
        # 事件 bar = 发现合约变化的 bar；下一根 bar 开盘成交。
        assert event["decision_ts"] == (BASE + timedelta(minutes=3)).isoformat()
        assert event["exec_bar_ts"] == (BASE + timedelta(minutes=3)).isoformat()
        assert event["close_price"] is not None and event["open_price"] is not None
        # A2：换月两腿手续费按实际成交计（2 手平 + 2 手开 × 10 元/手）。
        assert Decimal(str(event["cost"])) == Decimal("40")
        assert event["trigger_source"] == "backtest"

        roll_trades = [
            trade
            for trade in result.trades
            if str(trade["contract"]) in {"rb2510", "rb2605"}
            and str(trade["order_id"]) != "seed-open"
        ]
        assert [str(t["offset"]) for t in roll_trades] == ["CLOSE_TODAY", "OPEN"]
        assert [str(t["contract"]) for t in roll_trades] == ["rb2510", "rb2605"]
        # 数量守恒：旧仓全平，新仓同量。
        assert Decimal(str(roll_trades[0]["quantity"])) == Decimal("2")
        assert Decimal(str(roll_trades[1]["quantity"])) == Decimal("2")
        assert (
            engine.instance.position_for(
                "rb2605", Direction.LONG, get_instrument("rb").multiplier
            ).quantity
            == Decimal("2")
        )

    def test_reduced_by_position_limit_keeps_no_old_position(self) -> None:
        bars = _bars()
        engine = _engine(bars, cap="1")
        _seed_position(engine, "2")
        result = engine.run()

        event = result.roll_events[0]
        assert event["status"] == "EXECUTED"
        assert Decimal(str(event["qty"])) == Decimal("2")
        assert Decimal(str(event["open_qty"])) == Decimal("1")
        assert Decimal(str(event["reduced_qty"])) == Decimal("1")
        assert "ROLL_REDUCED_BY_POSITION_LIMIT" in event["blocked_reasons"]
        # 旧仓全部平掉，差额不留在旧合约。
        assert engine.instance.positions.get("rb2510") is None
        assert (
            engine.instance.position_for(
                "rb2605", Direction.LONG, get_instrument("rb").multiplier
            ).quantity
            == Decimal("1")
        )

    def test_roll_orders_are_close_before_open(self) -> None:
        bars = _bars()
        engine = _engine(bars)
        _seed_position(engine, "1")
        result = engine.run()
        roll_trades = [
            trade for trade in result.trades if str(trade["order_id"]).startswith("BT-")
        ]
        offsets = [str(trade["offset"]) for trade in roll_trades]
        assert offsets.index("CLOSE_TODAY") < offsets.index("OPEN")
        assert result.roll_events[0]["status"] == "EXECUTED"

    def test_contract_change_without_position_records_nothing(self) -> None:
        result = _engine(_bars()).run()
        assert result.roll_events == []

    def test_runner_report_exposes_roll_events(self) -> None:
        from futures_trading.trading.application.runner import run_backtest

        report = run_backtest(
            BacktestConfig(
                strategy_type=StrategyType.TREND_ATR,
                universe=("rb",),
                params={},
                cost_model=legacy_cost_model(),
            ),
            {"rb": _bars()},
            {"rb": get_instrument("rb")},
        )
        assert report.config["roll_events"] == []

    def test_roll_cost_is_actual_commission(self) -> None:
        result = _engine(_bars()).run()
        assert result.roll_events == []
        engine = _engine(_bars())
        _seed_position(engine, "1")
        event = engine.run().roll_events[0]
        # 平旧 1 手 + 开新 1 手，各 10 元/手（测试口径）。
        assert Decimal(str(event["cost"])) == Decimal("20")
        assert "roll_cost" not in event


class TestShfeDualBucketClose:
    def test_dual_bucket_accumulates_quantity_and_weighted_price(self) -> None:
        """平今+平昨双票必须累计；close_price 是成交量加权价，不是最后一腿。"""
        from futures_trading.trading.infrastructure.backtest.engine import _PendingRoll

        engine = _engine(_bars(count=1))
        _seed_position(engine, "1")
        # 模拟跨日：先开的 1 手转昨仓，再开 1 手今仓，构成今 1/昨 1。
        engine.instance.positions["rb2510"].roll_new_year()
        engine.broker.positions[("bt-1", "rb2510")].roll_new_year()
        _seed_position(engine, "1")

        def _order(order_id: str, offset: Offset) -> Order:
            return Order(
                order_id=order_id,
                idempotency_key=order_id,
                instance_id=engine.instance.instance_id,
                contract="rb2510",
                symbol="rb",
                direction=Direction.SHORT,
                offset=offset,
                quantity=Quantity(Decimal("1")),
                price_type=PriceType.MARKET,
            )

        today = _order("roll-close-today", Offset.CLOSE_TODAY)
        yesterday = _order("roll-close-yesterday", Offset.CLOSE_YESTERDAY)
        engine.broker.force_fill(today, today.quantity, Price(Decimal("3500")), BASE)
        engine.broker.force_fill(
            yesterday, yesterday.quantity, Price(Decimal("3510")), BASE
        )
        event: dict[str, object] = {
            "close_qty": "2",
            "open_qty": "0",
            "status": "EXECUTING",
            "filled_close_qty": "0",
            "filled_open_qty": "0",
        }
        engine._pending_rolls.append(  # noqa: SLF001 - 双桶回填验证
            _PendingRoll(
                event=event,
                close_order_ids=[today.order_id, yesterday.order_id],
            )
        )

        engine._record_roll_fill(today)  # noqa: SLF001
        engine._record_roll_fill(yesterday)  # noqa: SLF001

        assert Decimal(str(event["filled_close_qty"])) == Decimal("2")
        assert Decimal(str(event["close_price"])) == Decimal("3505")
        assert event["status"] == "EXECUTED"
        assert engine._pending_rolls == []  # noqa: SLF001


class TestRollFinalize:
    def test_last_bar_roll_is_finalized_as_unfilled(self) -> None:
        """最后一根 bar 提交的换月没有后续 bar 撮合，不能停在 EXECUTING。"""
        bars = _bars(count=3, switch_at=2)
        engine = _engine(bars)
        _seed_position(engine, "1")
        result = engine.run()

        event = result.roll_events[0]
        assert event["status"] == "UNFILLED"
        assert event["exec_bar_ts"] is None
        assert Decimal(str(event["filled_close_qty"])) == Decimal("0")
        assert Decimal(str(event["filled_open_qty"])) == Decimal("0")

    def test_finalize_marks_partial_by_actual_fill(self) -> None:
        """只成交平旧腿、开新腿未成交 → PARTIAL（成交数量可见）。"""
        from futures_trading.trading.infrastructure.backtest.engine import _PendingRoll

        engine = _engine(_bars(count=1))
        _seed_position(engine, "1")
        # 模拟跨日：先开的 1 手转昨仓，再开 1 手今仓，构成今 1/昨 1。
        engine.instance.positions["rb2510"].roll_new_year()
        engine.broker.positions[("bt-1", "rb2510")].roll_new_year()
        _seed_position(engine, "1")

        def _order(order_id: str, contract: str, direction: Direction, offset: Offset) -> Order:
            return Order(
                order_id=order_id,
                idempotency_key=order_id,
                instance_id=engine.instance.instance_id,
                contract=contract,
                symbol="rb",
                direction=direction,
                offset=offset,
                quantity=Quantity(Decimal("2")),
                price_type=PriceType.MARKET,
            )

        close_order = _order("roll-close-test", "rb2510", Direction.SHORT, Offset.CLOSE)
        open_order = _order("roll-open-test", "rb2605", Direction.LONG, Offset.OPEN)
        engine.broker.force_fill(
            close_order, close_order.quantity, Price(Decimal("3500")), BASE
        )
        event: dict[str, object] = {
            "close_qty": "2",
            "open_qty": "2",
            "status": "EXECUTING",
            "filled_close_qty": "0",
            "filled_open_qty": "0",
        }
        engine._pending_rolls.append(  # noqa: SLF001 - 直接验证收尾收敛
            _PendingRoll(
                event=event,
                close_order_ids=[close_order.order_id],
                open_order_ids=[open_order.order_id],
            )
        )
        engine._finalize_pending_rolls()  # noqa: SLF001

        assert event["status"] == "PARTIAL"
        assert Decimal(str(event["filled_close_qty"])) == Decimal("2")
        assert Decimal(str(event["filled_open_qty"])) == Decimal("0")
        assert engine._pending_rolls == []  # noqa: SLF001
