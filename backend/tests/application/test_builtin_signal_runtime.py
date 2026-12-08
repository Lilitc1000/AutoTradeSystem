"""批次 3 A2：BuiltinSignalRuntime 双周期时序/无未来函数单测。

覆盖设计页 A2 放行条件：
- 同一时间戳先执行后信号、换月先于撮合；
- 信号在 signal bar 收盘产生，成交只能落在下一根 execution bar；
- signal==execution 不在信号 bar 当根成交；
- signal<execution 走 A2c pending，在下一根执行 bar open 截断重确认后成交；
- 内置适配器复用经典 RollPolicy/价格锚/交易日首根执行 bar 语义。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.trading.application.roll import RollBook, RollEvent
from futures_trading.trading.application.strategy.backtest.builtin_signal_runtime import (
    BuiltinSignalRuntime,
)
from futures_trading.trading.application.strategy.backtest.engine import BacktestConfig
from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
    MultiPeriodBacktestEngine,
)
from futures_trading.trading.domain.model.signal import Direction
from futures_trading.trading.domain.model.strategy import StrategyType
from tests.support import backtest_equivalence_baseline as h
from tests.support import builtin_runtime_equivalence as eq
from tests.support.cost import legacy_cost_model


def _config(interval: str) -> BacktestConfig:
    return BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        universe=("rb",),
        params=dict(h.DEFAULT_PARAMS),
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        cost_model=legacy_cost_model(symbol="rb"),
        interval=interval,
    )


def _run(
    *,
    signal_interval: str,
    execution_interval: str,
    start: datetime,
    signal_count: int = 8,
    execution_count: int = 32,
    plan_ts: datetime | None = None,
) -> tuple[Any, Any, list, list]:
    signal_bars = eq.make_bars(
        interval=signal_interval,
        start=start,
        count=signal_count,
        price=Decimal("3500"),
        step=Decimal("1"),
    )
    execution_bars = eq.make_bars(
        interval=execution_interval,
        start=start,
        count=execution_count,
        price=Decimal("3500"),
        step=Decimal("1"),
    )
    generator = h.ScriptedGenerator(
        {plan_ts or signal_bars[0].ts: Direction.LONG}
    )
    config = _config(signal_interval)
    runtime = BuiltinSignalRuntime(
        config, {"rb": get_instrument("rb")}, generator=generator
    )
    engine = MultiPeriodBacktestEngine(
        runtime,
        {("rb", eq.interval_minutes(signal_interval)): signal_bars},
        {"rb": execution_bars},
        roll_book=config.roll_book,
        roll_adjust=config.roll_adjust,
    )
    return engine.run(), runtime, signal_bars, execution_bars


def _opens(result: Any) -> list[dict[str, object]]:
    return [trade for trade in result.trades if trade["offset"] == "OPEN"]


def test_signal_gt_execution_fills_next_execution_open() -> None:
    start = datetime(2026, 1, 5, 9, 0)
    result, _runtime, signal_bars, execution_bars = _run(
        signal_interval="15m",
        execution_interval="5m",
        start=start,
    )
    signal_close = signal_bars[0].ts + timedelta(minutes=15)
    expected_bar = next(bar for bar in execution_bars if bar.ts >= signal_close)
    opens = _opens(result)
    assert len(opens) == 1
    trade = opens[0]
    assert trade["ts"] == expected_bar.ts
    assert trade["ts"] >= signal_close
    assert Decimal(str(trade["price"])) >= Decimal(expected_bar.open)
    # 信号产生前不得有任何成交（不得把订单回填到过去）。
    assert all(trade["ts"] >= signal_close for trade in result.trades)


def test_signal_equals_execution_fills_next_bar_not_signal_bar() -> None:
    start = datetime(2026, 1, 5, 9, 0)
    result, _runtime, signal_bars, _execution_bars = _run(
        signal_interval="5m",
        execution_interval="5m",
        start=start,
    )
    signal_close = signal_bars[0].ts + timedelta(minutes=5)
    opens = _opens(result)
    assert len(opens) == 1
    assert opens[0]["ts"] == signal_close
    assert opens[0]["ts"] > signal_bars[0].ts


def test_signal_lt_execution_uses_pending_and_fills_next_execution_open() -> None:
    """A2c：5m 信号 + 15m 执行 → pending 在 09:15 open 确认后成交。"""
    start = datetime(2026, 1, 5, 9, 0)
    signal_bars = eq.make_bars(
        interval="5m",
        start=start,
        count=8,
        price=Decimal("3500"),
        step=Decimal("1"),
    )
    execution_bars = eq.make_bars(
        interval="15m",
        start=start,
        count=8,
        price=Decimal("3500"),
        step=Decimal("1"),
    )
    generator = h.ScriptedGenerator({signal_bars[0].ts: Direction.LONG})
    config = _config("5m")
    runtime = BuiltinSignalRuntime(
        config, {"rb": get_instrument("rb")}, generator=generator
    )
    engine = MultiPeriodBacktestEngine(
        runtime,
        {("rb", 5): signal_bars},
        {"rb": execution_bars},
        roll_book=config.roll_book,
        roll_adjust=config.roll_adjust,
    )
    result = engine.run()
    signal_close = signal_bars[0].ts + timedelta(minutes=5)
    expected_bar = next(bar for bar in execution_bars if bar.ts >= signal_close)
    opens = _opens(result)
    assert len(opens) == 1
    assert opens[0]["ts"] == expected_bar.ts
    assert Decimal(str(opens[0]["price"])) >= Decimal(expected_bar.open)
    assert result.pending_stats["created"] == 1
    assert result.pending_stats["filled"] == 1
    audit = result.pending_audit[0]
    assert audit["status"] == "FILLED"
    assert audit["fill_ts"] == expected_bar.ts.isoformat()
    assert audit["exec_bar_open"] == str(expected_bar.open)
    assert audit["confirmation_input_ts"] <= audit["decision_bar_ts"]


def test_roll_execution_happens_before_execution_fill() -> None:
    """同 ts 顺序：换月先于执行撮合；换月锚取执行根前一根 close/本根 open。"""
    start = datetime(2026, 1, 5, 9, 0)
    first_day = eq.make_bars(
        interval="1m",
        start=start,
        count=60,
        price=Decimal("3500"),
        step=Decimal("1"),
    )
    second_day = eq.make_bars(
        interval="1m",
        start=datetime(2026, 1, 6, 9, 0),
        count=10,
        price=Decimal("3560"),
        step=Decimal("1"),
    )
    bars = first_day + second_day
    roll_event = RollEvent(
        symbol="rb",
        ts=second_day[0].ts,
        old_contract="rb2510",
        new_contract="rb2605",
        old_price=Decimal("3480"),
        new_price=Decimal("3520"),
    )
    config = BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        universe=("rb",),
        params=dict(h.DEFAULT_PARAMS),
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        cost_model=legacy_cost_model(symbol="rb"),
        roll_book=RollBook({"rb": [roll_event]}, source_present=True),
        interval="1m",
    )
    generator = h.ScriptedGenerator({bars[0].ts: Direction.LONG})
    runtime = BuiltinSignalRuntime(
        config, {"rb": get_instrument("rb")}, generator=generator
    )
    result = MultiPeriodBacktestEngine(
        runtime,
        {("rb", 1): bars},
        {"rb": bars},
        roll_book=config.roll_book,
        roll_adjust=config.roll_adjust,
        roll_pause_bars=0,
    ).run()
    row = result.roll_events[0]
    assert row["status"] == "EXECUTED"
    assert row["price_source"] == "bars"
    assert Decimal(str(row["old_price"])) == Decimal(first_day[-1].close)
    assert Decimal(str(row["new_price"])) == Decimal(second_day[0].open)
    roll_trades = [
        trade
        for trade in result.trades
        if str(trade.get("order_id", "")).startswith(("ROLL-C-", "ROLL-O-"))
    ]
    assert [trade["offset"] for trade in roll_trades][0] in {
        "CLOSE",
        "CLOSE_TODAY",
        "CLOSE_YESTERDAY",
    }
    assert [trade["offset"] for trade in roll_trades][-1:] == ["OPEN"]
    # 换月成交（执行根 open/前一根 close）必须早于同根执行 bar 的其它撮合。
    assert all(trade["ts"] == second_day[0].ts for trade in roll_trades)
