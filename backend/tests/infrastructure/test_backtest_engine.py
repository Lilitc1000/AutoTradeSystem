"""BacktestEngine 测试：合成数据端到端 + 可复现性。"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.common.order_contract import Direction
from futures_trading.common.types import ZERO, Money
from futures_trading.trading.application.strategy.backtest.engine import (
    BacktestConfig,
    BacktestEngine,
)
from futures_trading.trading.application.strategy.signals import SignalGenerator
from futures_trading.trading.domain.model.signal import Signal
from futures_trading.trading.infrastructure.backtest.backtest_broker import BacktestBroker
from futures_trading.trading.infrastructure.backtest.clock import BacktestClock
from futures_trading.trading.infrastructure.backtest.market_data import BacktestMarketData
from tests.support.cost import legacy_cost_model

START = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def synthesize(symbol: str, count: int = 300, seed: int = 42, start_day: int = 0) -> list[Bar]:
    """确定性合成日线：两段趋势 + 噪声。"""
    rng = random.Random(seed)
    bars: list[Bar] = []
    price = Decimal("3500")
    ts = START + timedelta(days=start_day)
    for i in range(count):
        drift = Decimal("1.2") if 80 <= i < 200 else Decimal("-0.4")
        change = Decimal(str(rng.gauss(float(drift), 8.0)))
        open_price = price
        close = max(Decimal("1"), open_price + change)
        bars.append(
            Bar(
                symbol=symbol,
                interval_minutes=1440,
                ts=ts,
                open=open_price,
                high=max(open_price, close) + Decimal(str(abs(rng.gauss(0, 3)))),
                low=min(open_price, close) - Decimal(str(abs(rng.gauss(0, 3)))),
                close=close,
                volume=Decimal(str(rng.randint(1000, 5000))),
            )
        )
        price = close
        ts += timedelta(days=1)
    return bars


@pytest.fixture
def bars() -> dict[str, list[Bar]]:
    return {"rb": synthesize("rb")}


@pytest.fixture
def instruments() -> dict[str, object]:
    return {"rb": get_instrument("rb")}


def make_engine(
    bars: dict[str, list[Bar]],
    instruments: dict[str, object],
    **param_overrides: object,
) -> BacktestEngine:
    from futures_trading.trading.domain.model.strategy import StrategyType

    params = {"fast_window": 5, "slow_window": 20, "atr_window": 20}
    params.update(param_overrides)
    cost_model = legacy_cost_model()
    config = BacktestConfig(
        strategy_type=StrategyType.TREND_ATR,
        param_version=1,
        universe=("rb",),
        params=params,
        initial_capital=Decimal("1000000"),
        risk_per_trade_pct=Decimal("0.01"),
        cost_model=cost_model,
    )
    market_data = BacktestMarketData(bars)
    broker = BacktestBroker(
        initial_capital=Decimal("1000000"),
        cost_model=cost_model,
        instruments=instruments,  # type: ignore[arg-type]
    )
    return BacktestEngine(config, market_data, broker, instruments)  # type: ignore[arg-type]


class TestEngineEndToEnd:
    def test_runs_and_produces_curve(
        self, bars: dict[str, list[Bar]], instruments: dict[str, object]
    ) -> None:
        engine = make_engine(bars, instruments)
        result = engine.run()
        assert result.bars_processed == len(bars["rb"])
        assert len(result.equity_curve) == len(bars["rb"])
        # 时间单调
        timestamps = [ts for ts, _ in result.equity_curve]
        assert timestamps == sorted(timestamps)

    def test_reproducible(
        self, bars: dict[str, list[Bar]], instruments: dict[str, object]
    ) -> None:
        first = make_engine(bars, instruments).run()
        second = make_engine(bars, instruments).run()
        assert [e for _, e in first.equity_curve] == [e for _, e in second.equity_curve]
        assert len(first.trades) == len(second.trades)

    def test_trend_segment_produces_trades(
        self, bars: dict[str, list[Bar]], instruments: dict[str, object]
    ) -> None:
        result = make_engine(bars, instruments).run()
        # 合成数据有趋势段，应至少产生一次信号处理
        assert len(result.outcomes) > 0
        statuses = {o.status for o in result.outcomes}
        assert statuses <= {"EXECUTED", "REJECTED", "IGNORED", "SIZED_OUT"}

    def test_no_lookahead(self) -> None:
        """时钟回滚必须抛错（未来函数防护）。"""
        clock = BacktestClock(START)
        clock.advance(START + timedelta(days=1))
        with pytest.raises(ValueError, match="时钟回滚被禁止"):
            clock.advance(START)


class _BuyOnFirstBar(SignalGenerator):
    def on_bar(self, bars, instance, ts):  # noqa: ANN001, ANN201
        if len(bars["rb"]) == 1 and not instance.open_positions():
            return [Signal(instance.instance_id, "rb", Direction.LONG, ts, reason="buy")]
        return []


class _OpenThenClose(SignalGenerator):
    def on_bar(self, bars, instance, ts):  # noqa: ANN001, ANN201
        history = bars["rb"]
        if len(history) == 2:
            return [Signal(instance.instance_id, "rb", Direction.LONG, ts, reason="open")]
        if len(history) == 3:
            return [Signal(instance.instance_id, "rb", Direction.SHORT, ts, reason="close")]
        return []


class _TradingDayObserver(SignalGenerator):
    """跨日/夜盘：记录每根 bar 决策时的今昨仓，验证引擎按交易日滚动。"""

    def __init__(self, *, close_at: int | None = 3) -> None:
        self.today: list[Decimal | None] = []
        self.bars_seen: list[int] = []
        self.close_at = close_at

    def on_bar(self, bars, instance, ts):  # noqa: ANN001, ANN201
        history = bars["rb"]
        position = instance.positions.get("rb2510")
        self.bars_seen.append(len(history))
        self.today.append(Decimal(position.today_quantity) if position else None)
        if len(history) == 1:
            return [Signal(instance.instance_id, "rb", Direction.LONG, ts, reason="open")]
        if self.close_at is not None and len(history) == self.close_at:
            return [Signal(instance.instance_id, "rb", Direction.SHORT, ts, reason="close")]
        return []


class _Recorder(SignalGenerator):
    def __init__(self) -> None:
        self.lengths: list[dict[str, int]] = []

    def on_bar(self, bars, _instance, _ts):  # noqa: ANN001, ANN201
        self.lengths.append({symbol: len(history) for symbol, history in bars.items()})
        return []


class TestExecutionTiming:
    def test_signal_fills_on_next_bar_open(
        self, bars: dict[str, list[Bar]], instruments: dict[str, object]
    ) -> None:
        engine = make_engine(bars, instruments)
        engine.generator = _BuyOnFirstBar()
        result = engine.run()
        assert len(result.trades) == 1
        trade = result.trades[0]
        # 第 1 根 bar 收盘出信号 → 第 2 根 bar 开盘成交（+1 tick 滑点）
        assert trade["ts"] == bars["rb"][1].ts
        assert Decimal(str(trade["price"])) == Decimal(bars["rb"][1].open) + Decimal("1")

    def test_close_signal_closes_real_contract(
        self, bars: dict[str, list[Bar]], instruments: dict[str, object]
    ) -> None:
        engine = make_engine(bars, instruments)
        engine.generator = _OpenThenClose()
        result = engine.run()
        assert len(result.trades) == 2
        assert result.trades[0]["offset"] == "OPEN"
        assert result.trades[0]["ts"] == bars["rb"][2].ts
        assert result.trades[1]["offset"] in {"CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY"}
        assert result.trades[1]["ts"] == bars["rb"][3].ts
        assert result.trades[1]["pnl"] is not None
        assert engine.instance.open_positions() == []


class TestTradingDayRoll:
    @staticmethod
    def _bar(ts: datetime, price: str = "3500", *, minutes: int = 1440) -> Bar:
        value = Decimal(price)
        return Bar(
            symbol="rb",
            interval_minutes=minutes,
            ts=ts,
            open=value,
            high=value + Decimal("5"),
            low=value - Decimal("5"),
            close=value,
            volume=Decimal("100"),
            contract="rb2510",
        )

    def test_cross_day_roll_moves_today_to_yesterday_before_close(
        self, instruments: dict[str, object]
    ) -> None:
        # 1/5 开仓信号 → 1/6 成交；1/7 新交易日先日切，再按昨仓平仓。
        bars = {
            "rb": [
                self._bar(datetime(2026, 1, 5, 9, tzinfo=UTC), "3500"),
                self._bar(datetime(2026, 1, 6, 9, tzinfo=UTC), "3500"),
                self._bar(datetime(2026, 1, 7, 9, tzinfo=UTC), "3600"),
                self._bar(datetime(2026, 1, 8, 9, tzinfo=UTC), "3700"),
            ]
        }
        engine = make_engine(bars, instruments)
        observer = _TradingDayObserver()
        engine.generator = observer
        result = engine.run()
        # 1/7 决策时今仓已转昨仓（引擎在撮合前日切）。
        assert observer.today[2] == Decimal("0")
        assert engine.instance.positions.get("rb2510") is None  # 1/8 平光后移除
        assert [trade["offset"] for trade in result.trades] == [
            "OPEN",
            "CLOSE_YESTERDAY",
        ]
        assert result.trades[-1]["close_bucket"] == "YESTERDAY"

    def test_night_session_belongs_to_next_trading_day(
        self, instruments: dict[str, object]
    ) -> None:
        # 周一 21:00 夜盘属周二交易日；周二 00:30 仍在同一交易日，不日切；
        # 周二 21:00 才进入周三交易日并日切。
        bars = {
            "rb": [
                self._bar(datetime(2026, 11, 9, 21, 0), minutes=1),
                self._bar(datetime(2026, 11, 9, 21, 1), minutes=1),
                self._bar(datetime(2026, 11, 10, 0, 30), minutes=1),
                self._bar(datetime(2026, 11, 10, 21, 0), minutes=1),
            ]
        }
        engine = make_engine(bars, instruments)
        observer = _TradingDayObserver(close_at=None)
        engine.generator = observer
        engine.run()
        # 21:01 成交后今仓非 0；00:30 仍是同一交易日 → 今仓保留；
        # 11/10 21:00 进入下一交易日 → 0。
        assert observer.today[2] is not None and observer.today[2] > ZERO
        assert observer.today[3] == Decimal("0")


class TestMarketDataAlignment:
    def test_timeline_is_union(self) -> None:
        bars_a = synthesize("a", count=3, seed=1, start_day=0)
        bars_b = synthesize("b", count=2, seed=2, start_day=10)  # 错峰 → 日历差异
        market_data = BacktestMarketData({"a": bars_a, "b": bars_b})
        assert len(market_data.timeline) == 5  # 3 + 2，时间戳不重叠

    def test_timeline_uses_bar_close_time(self) -> None:
        bars_a = synthesize("a", count=1, seed=1)
        market_data = BacktestMarketData({"a": bars_a})
        assert market_data.timeline[0] == bars_a[0].ts + timedelta(minutes=1440)

    def test_bars_at_current_only_returns_new_bars(self) -> None:
        bars_a = synthesize("a", count=3, seed=1, start_day=0)
        bars_b = synthesize("b", count=2, seed=2, start_day=10)
        market_data = BacktestMarketData({"a": bars_a, "b": bars_b})
        assert set(market_data.bars_at_current()) == {"a"}
        market_data.advance()
        assert set(market_data.bars_at_current()) == {"a"}
        market_data.advance()
        assert set(market_data.bars_at_current()) == {"a"}
        market_data.advance()
        assert set(market_data.bars_at_current()) == {"b"}
        market_data.advance()
        assert set(market_data.bars_at_current()) == {"b"}

    def test_latest_bar_tracks_cursor(self) -> None:
        bars_a = synthesize("a", count=3, seed=1)
        market_data = BacktestMarketData({"a": bars_a})
        market_data.at_beginning()
        assert market_data.latest_bar("a", 1440) is not None
        assert market_data.advance() is not None
        assert market_data.latest_bar("a", 1440).ts == bars_a[1].ts  # type: ignore[union-attr]

    def test_multi_symbol_history_not_duplicated(self) -> None:
        bars_a = synthesize("a", count=3, seed=1, start_day=0)
        bars_b = synthesize("b", count=2, seed=2, start_day=10)
        instruments = {
            "a": get_instrument("a"),
            "b": get_instrument("b"),
        }
        market_data = BacktestMarketData({"a": bars_a, "b": bars_b})
        cost_model = legacy_cost_model()
        broker = BacktestBroker(
            Money(Decimal("1000000")),
            cost_model=cost_model,
            instruments=instruments,  # type: ignore[arg-type]
        )
        engine = BacktestEngine(
            BacktestConfig(universe=("a", "b"), params={}, cost_model=cost_model),
            market_data,
            broker,
            instruments,  # type: ignore[arg-type]
        )
        recorder = _Recorder()
        engine.generator = recorder
        result = engine.run()
        assert result.bars_processed == 5
        assert recorder.lengths == [
            {"a": 1, "b": 0},
            {"a": 2, "b": 0},
            {"a": 3, "b": 0},
            {"a": 3, "b": 1},
            {"a": 3, "b": 2},
        ]

    def test_empty_rejected(self) -> None:
        from futures_trading.common.errors import ValidationError

        with pytest.raises(ValidationError, match="不能为空"):
            BacktestMarketData({})
