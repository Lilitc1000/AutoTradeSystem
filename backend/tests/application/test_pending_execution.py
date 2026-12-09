"""A2c 慢执行 pending 重确认/成交/优先级（A2c-E02/E03/E05/E06/E07）。

核心断言：
- 重确认只用 ``signal_close_ts <= exec_bar.ts`` 的截断视图（无未来函数）；
- 确认通过后成交价 = execution bar open（经成本模型滑点）；
- 同向覆盖/反向撤销只保留一个 pending；
- 换月/风控/归属优先级高于 pending；过期不重试；
- 变异探针证明读取 execution bar 收盘会改变决策，测试能捕获。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.order_contract import Direction
from futures_trading.common.types import Money, Price, Quantity
from futures_trading.trading.application.roll import RollBook, RollEvent
from futures_trading.trading.application.strategy.backtest.builtin_signal_runtime import (
    BuiltinSignalRuntime,
)
from futures_trading.trading.application.strategy.backtest.engine import BacktestConfig
from futures_trading.trading.application.strategy.backtest.signal_pipeline import SignalOutcome
from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
    MultiPeriodBacktestEngine,
)
from futures_trading.trading.application.strategy.signals import TrendATRGenerator
from futures_trading.trading.domain.model.position import Position
from futures_trading.trading.domain.model.signal import Signal
from futures_trading.trading.domain.model.strategy import (
    InstanceMode,
    StrategyInstance,
    StrategyType,
)
from tests.support import backtest_equivalence_baseline as h
from tests.support import builtin_runtime_equivalence as eq
from tests.support.cost import default_cost_model


class _ThresholdGenerator(h.ScriptedGenerator):
    """按截断视图最后一根 bar 的 close 决定重确认，用于 cutoff 变异探针。"""

    def __init__(self, plan, *, threshold: Decimal) -> None:
        super().__init__(plan)
        self.threshold = threshold

    def confirm_pending(
        self,
        *,
        signal: Signal,
        intent: str,
        bars,
        instance,
        new_bar,
        adj_mode: str = "ratio",
    ) -> bool | None:
        del signal, intent, instance, new_bar, adj_mode
        history = bars.get("rb", [])
        if not history:
            return None
        return Decimal(history[-1].close) >= self.threshold


def _config(interval: str) -> BacktestConfig:
    return BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        universe=("rb",),
        params={"fast_window": 2, "slow_window": 5, "atr_window": 2},
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        stop_multiplier=Decimal("2"),
        cost_model=default_cost_model(symbol="rb"),
        interval=interval,
    )


def _run(
    *,
    signal_bars,
    execution_bars,
    generator,
    interval: str = "5m",
    roll_book: RollBook | None = None,
):
    config = _config(interval)
    if roll_book is not None:
        config = BacktestConfig(
            strategy_type=config.strategy_type,
            universe=config.universe,
            params=config.params,
            initial_capital=config.initial_capital,
            risk_per_trade_pct=config.risk_per_trade_pct,
            stop_multiplier=config.stop_multiplier,
            cost_model=config.cost_model,
            roll_book=roll_book,
            interval=interval,
        )
    runtime = BuiltinSignalRuntime(
        config, {"rb": get_instrument("rb")}, generator=generator
    )
    engine = MultiPeriodBacktestEngine(
        runtime,
        {("rb", signal_bars[0].interval_minutes): signal_bars},
        {"rb": execution_bars},
        roll_book=config.roll_book,
        roll_adjust=config.roll_adjust,
    )
    return engine.run(), runtime, engine


def _signal_bars_with_late_drop() -> list:
    """1m 信号：09:15 前维持高位，09:16 起跌到 3000（exec open 之后）。"""
    start = datetime(2026, 1, 5, 9, 0)
    bars = []
    previous = Decimal("3500")
    for index in range(30):
        close = Decimal("3500") + index if index < 16 else Decimal("3000")
        bars.append(
            eq_style_bar(
                "1m", start + timedelta(minutes=index), previous, close
            )
        )
        previous = close
    return bars


def eq_style_bar(
    interval: str,
    ts: datetime,
    previous: Decimal,
    close: Decimal,
    *,
    high: Decimal | None = None,
    low: Decimal | None = None,
):
    from futures_trading.common.market_data_dto import Bar

    minutes = 1440 if interval == "day" else int(interval.removesuffix("m"))
    return Bar(
        symbol="rb",
        interval_minutes=minutes,
        ts=ts,
        open=Price(previous),
        high=Price(high if high is not None else max(previous, close) + Decimal("2")),
        low=Price(low if low is not None else min(previous, close) - Decimal("2")),
        close=Price(close),
        volume=Quantity(Decimal("100")),
        contract="rb9999",
    )


def test_confirmation_cutoff_excludes_signal_bars_after_exec_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signal_bars = _signal_bars_with_late_drop()
    execution_bars = eq.make_bars(
        interval="15m",
        start=datetime(2026, 1, 5, 9, 0),
        count=4,
        price=Decimal("3500"),
        step=Decimal("1"),
    )
    generator = _ThresholdGenerator(
        {signal_bars[0].ts: Direction.LONG}, threshold=Decimal("3400")
    )
    result, _runtime, _engine = _run(
        signal_bars=signal_bars,
        execution_bars=execution_bars,
        generator=generator,
        interval="1m",
    )
    opens = [trade for trade in result.trades if trade["offset"] == "OPEN"]
    assert len(opens) == 1
    assert opens[0]["ts"] == execution_bars[1].ts
    audit = result.pending_audit[0]
    assert audit["status"] == "FILLED"
    assert audit["confirmation_input_ts"] == "2026-01-05T09:15:00"
    assert audit["decision_bar_ts"] == "2026-01-05T09:15:00"
    assert audit["confirmation_input_ts"] <= audit["decision_bar_ts"]

    def _buggy_cutoff(self: BuiltinSignalRuntime, bar) -> datetime:
        del self
        # 变异探针：读取 execution bar 收盘（09:30）会看到 09:15 之后的下跌，
        # 本应误判失效；生产实现必须使用 bar.ts（open）。
        return bar.ts + timedelta(minutes=bar.interval_minutes)

    monkeypatch.setattr(BuiltinSignalRuntime, "_confirmation_cutoff", _buggy_cutoff)
    mutated, _runtime, _engine = _run(
        signal_bars=signal_bars,
        execution_bars=execution_bars,
        generator=generator,
        interval="1m",
    )
    mutated_opens = [
        trade for trade in mutated.trades if trade["offset"] == "OPEN"
    ]
    assert mutated_opens == []
    assert mutated.pending_stats["invalidated"] == 1
    # 若实现绕过 _confirmation_cutoff 直接取全量历史，mutated 仍会成交，
    # 上面的断言即失败——变异探针达到目的。


def test_fill_price_is_execution_open_and_repeatable() -> None:
    start = datetime(2026, 1, 5, 9, 0)
    signal_bars = eq.make_bars(
        interval="5m", start=start, count=8, price=Decimal("3500"), step=Decimal("1")
    )
    execution_bars = eq.make_bars(
        interval="15m", start=start, count=8, price=Decimal("3500"), step=Decimal("1")
    )
    generator = h.ScriptedGenerator({signal_bars[0].ts: Direction.LONG})

    first, _runtime, _engine = _run(
        signal_bars=signal_bars,
        execution_bars=execution_bars,
        generator=generator,
    )
    second, _runtime, _engine = _run(
        signal_bars=signal_bars,
        execution_bars=execution_bars,
        generator=generator,
    )
    first_opens = [trade for trade in first.trades if trade["offset"] == "OPEN"]
    second_opens = [trade for trade in second.trades if trade["offset"] == "OPEN"]
    expected_bar = next(
        bar
        for bar in execution_bars
        if bar.ts >= signal_bars[0].ts + timedelta(minutes=5)
    )
    assert len(first_opens) == 1
    assert first_opens[0]["ts"] == expected_bar.ts
    assert Decimal(str(first_opens[0]["price"])) == Decimal(expected_bar.open)
    assert [trade["order_id"] for trade in first_opens] == [
        trade["order_id"] for trade in second_opens
    ]
    assert first.pending_stats == second.pending_stats
    assert first.pending_audit == second.pending_audit


def test_reverse_signal_cancels_pending_and_only_reverse_fills() -> None:
    start = datetime(2026, 1, 5, 9, 0)
    signal_bars = eq.make_bars(
        interval="1m", start=start, count=20, price=Decimal("3500"), step=Decimal("1")
    )
    execution_bars = eq.make_bars(
        interval="15m", start=start, count=4, price=Decimal("3500"), step=Decimal("1")
    )
    generator = h.ScriptedGenerator(
        {
            signal_bars[0].ts: Direction.LONG,
            signal_bars[5].ts: Direction.SHORT,
        }
    )
    result, _runtime, _engine = _run(
        signal_bars=signal_bars,
        execution_bars=execution_bars,
        generator=generator,
        interval="1m",
    )
    opens = [trade for trade in result.trades if trade["offset"] == "OPEN"]
    assert len(opens) == 1
    assert opens[0]["direction"] == "SHORT"
    assert result.pending_stats["cancelled_reverse"] == 1
    assert result.pending_stats["filled"] == 1
    statuses = [row["status"] for row in result.pending_audit]
    assert statuses == ["CANCELLED_REVERSE", "FILLED"]


def test_signal_after_exec_open_does_not_supersede_earlier_pending() -> None:
    """09:16 收盘的反向信号不得倒回去覆盖 09:15 open 的待确认 LONG。"""
    start = datetime(2026, 1, 5, 9, 0)
    signal_bars = eq.make_bars(
        interval="1m", start=start, count=25, price=Decimal("3500"), step=Decimal("1")
    )
    execution_bars = eq.make_bars(
        interval="15m", start=start, count=4, price=Decimal("3500"), step=Decimal("1")
    )
    generator = h.ScriptedGenerator(
        {
            signal_bars[0].ts: Direction.LONG,
            signal_bars[16].ts: Direction.SHORT,
        }
    )
    result, _runtime, _engine = _run(
        signal_bars=signal_bars,
        execution_bars=execution_bars,
        generator=generator,
        interval="1m",
    )
    first = result.pending_audit[0]
    assert first["direction"] == "LONG"
    assert first["status"] == "FILLED"
    assert first["decision_bar_ts"] == execution_bars[1].ts.isoformat()
    assert first["confirmation_input_ts"] <= first["decision_bar_ts"]
    opens = [trade for trade in result.trades if trade["offset"] == "OPEN"]
    assert opens[0]["direction"] == "LONG"
    assert opens[0]["ts"] == execution_bars[1].ts


def test_roll_cancels_pending_before_confirmation() -> None:
    # 08:59 的 1m signal 在 09:00 收盘，与换月执行根 open 同刻；换月优先取消。
    start = datetime(2026, 1, 5, 9, 0)
    signal_bars = eq.make_bars(
        interval="1m",
        start=start - timedelta(minutes=1),
        count=30,
        price=Decimal("3500"),
        step=Decimal("1"),
    )
    execution_bars = eq.make_bars(
        interval="15m", start=start, count=4, price=Decimal("3500"), step=Decimal("1")
    )
    roll = RollEvent(
        symbol="rb",
        ts=execution_bars[0].ts,
        old_contract="rb2510",
        new_contract="rb2601",
        old_price=Decimal("3490"),
        new_price=Decimal("3510"),
    )
    generator = h.ScriptedGenerator({signal_bars[0].ts: Direction.LONG})
    result, _runtime, _engine = _run(
        signal_bars=signal_bars,
        execution_bars=execution_bars,
        generator=generator,
        interval="1m",
        roll_book=RollBook({"rb": [roll]}, source_present=True),
    )
    assert [trade for trade in result.trades if trade["offset"] == "OPEN"] == []
    assert result.pending_stats["cancelled_roll"] == 1
    assert result.pending_audit[0]["status"] == "CANCELLED_ROLL"


def test_risk_rejection_terminates_pending_without_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = datetime(2026, 1, 5, 9, 0)
    signal_bars = eq.make_bars(
        interval="5m", start=start, count=8, price=Decimal("3500"), step=Decimal("1")
    )
    execution_bars = eq.make_bars(
        interval="15m", start=start, count=8, price=Decimal("3500"), step=Decimal("1")
    )
    generator = h.ScriptedGenerator({signal_bars[0].ts: Direction.LONG})
    config = _config("5m")
    runtime = BuiltinSignalRuntime(
        config, {"rb": get_instrument("rb")}, generator=generator
    )

    def _reject(signal, portfolio, bars, **kwargs):
        del portfolio, bars, kwargs
        return SignalOutcome(signal, "REJECTED", "RISK_TEST")

    monkeypatch.setattr(runtime.pipeline, "process", _reject)
    engine = MultiPeriodBacktestEngine(
        runtime,
        {("rb", 5): signal_bars},
        {"rb": execution_bars},
        roll_book=config.roll_book,
        roll_adjust=config.roll_adjust,
    )
    result = engine.run()
    assert result.trades == []
    assert result.pending_stats["risk_rejected"] == 1
    audit = result.pending_audit[0]
    assert audit["status"] == "RISK_REJECTED"
    assert audit["reason"] == "RISK_TEST"
    assert audit["fill_ts"] is None


def test_instance_mismatch_rejects_pending_without_order() -> None:
    start = datetime(2026, 1, 5, 9, 0)
    signal_bars = eq.make_bars(
        interval="5m", start=start, count=8, price=Decimal("3500"), step=Decimal("1")
    )
    execution_bars = eq.make_bars(
        interval="15m", start=start, count=8, price=Decimal("3500"), step=Decimal("1")
    )
    generator = h.ScriptedGenerator({})
    config = _config("5m")
    runtime = BuiltinSignalRuntime(
        config, {"rb": get_instrument("rb")}, generator=generator
    )
    foreign = Signal(
        "other-instance", "rb", Direction.LONG, signal_bars[0].ts, reason="SMA 金叉"
    )
    runtime._pending.register(  # noqa: SLF001 - 负路径：直接构造越权 pending
        foreign,
        intent="OPEN",
        created_ts=signal_bars[0].ts + timedelta(minutes=5),
        created_bar_ts=signal_bars[0].ts,
        signal_interval_minutes=5,
        contract="rb9999",
    )
    engine = MultiPeriodBacktestEngine(
        runtime,
        {("rb", 5): signal_bars},
        {"rb": execution_bars},
        roll_book=config.roll_book,
        roll_adjust=config.roll_adjust,
    )
    result = engine.run()
    assert result.trades == []
    assert result.pending_stats["rejected"] == 1
    assert result.pending_audit[0]["reason"] == "INSTANCE_MISMATCH"


def test_pending_without_next_execution_bar_expires() -> None:
    start = datetime(2026, 1, 5, 9, 0)
    signal_bars = eq.make_bars(
        interval="5m", start=start, count=8, price=Decimal("3500"), step=Decimal("1")
    )
    execution_bars = eq.make_bars(
        interval="15m", start=start, count=2, price=Decimal("3500"), step=Decimal("1")
    )
    generator = h.ScriptedGenerator({signal_bars[-1].ts: Direction.LONG})
    result, _runtime, _engine = _run(
        signal_bars=signal_bars,
        execution_bars=execution_bars,
        generator=generator,
    )
    assert result.trades == []
    assert result.pending_stats["expired"] == 1
    assert result.pending_audit[0]["status"] == "EXPIRED"
    assert result.pending_audit[0]["reason"] == "SIGNAL_EXPIRED"


def test_fast_execution_has_no_pending_records() -> None:
    """A2-E09/A2c-E04：signal>=execution 保持原路径，无 pending 审计。"""
    start = datetime(2026, 1, 5, 9, 0)
    signal_bars = eq.make_bars(
        interval="15m", start=start, count=8, price=Decimal("3500"), step=Decimal("1")
    )
    execution_bars = eq.make_bars(
        interval="5m", start=start, count=32, price=Decimal("3500"), step=Decimal("1")
    )
    generator = h.ScriptedGenerator({signal_bars[0].ts: Direction.LONG})
    result, _runtime, _engine = _run(
        signal_bars=signal_bars,
        execution_bars=execution_bars,
        generator=generator,
        interval="15m",
    )
    assert [trade for trade in result.trades if trade["offset"] == "OPEN"]
    assert result.pending_audit == []
    assert result.pending_stats["created"] == 0
    assert result.pending_stats["filled"] == 0


def test_trend_atr_confirm_pending_insufficient_data_and_close_branch() -> None:
    generator = TrendATRGenerator(
        fast_window=2, slow_window=3, atr_window=2, stop_multiplier=2
    )
    instance = StrategyInstance(
        instance_id="bt-1",
        strategy_id="trend_atr",
        param_version=1,
        mode=InstanceMode.BACKTEST,
        capital_slice=Money(Decimal("1000000")),
        slice_peak=Money(Decimal("1000000")),
    )
    ts = datetime(2026, 1, 5, 9, 0)
    short_history = [eq_style_bar("1m", ts, Decimal("100"), Decimal("100"))]
    assert (
        generator.confirm_pending(
            signal=Signal("bt-1", "rb", Direction.LONG, ts, reason="SMA 金叉"),
            intent="OPEN",
            bars={"rb": short_history},
            instance=instance,
            new_bar=short_history[-1],
        )
        is None
    )

    history = [
        eq_style_bar(
            "1m",
            ts + timedelta(minutes=index),
            Decimal("100"),
            Decimal("100"),
            high=Decimal("100.5"),
            low=Decimal("99.5"),
        )
        for index in range(6)
    ]
    instance.positions["rb9999"] = Position(
        instance_id="bt-1",
        contract="rb9999",
        direction=Direction.LONG,
        multiplier=Decimal("10"),
        quantity=Quantity(Decimal("1")),
        avg_price=Price(Decimal("100")),
        today_quantity=Quantity(Decimal("1")),
    )
    history[-1] = eq_style_bar(
        "1m",
        ts + timedelta(minutes=5),
        Decimal("100"),
        Decimal("90"),
        high=Decimal("90.5"),
        low=Decimal("80"),
    )
    assert (
        generator.confirm_pending(
            signal=Signal(
                "bt-1", "rb", Direction.SHORT, ts, reason="ATR 止损 95"
            ),
            intent="CLOSE",
            bars={"rb": history},
            instance=instance,
            new_bar=history[-1],
        )
        is True
    )
    quiet = [
        eq_style_bar(
            "1m",
            ts + timedelta(minutes=index),
            Decimal("100"),
            Decimal("100"),
            high=Decimal("100.5"),
            low=Decimal("99.5"),
        )
        for index in range(6)
    ]
    assert (
        generator.confirm_pending(
            signal=Signal(
                "bt-1", "rb", Direction.SHORT, ts, reason="ATR 止损 95"
            ),
            intent="CLOSE",
            bars={"rb": quiet},
            instance=instance,
            new_bar=quiet[-1],
        )
        is False
    )
