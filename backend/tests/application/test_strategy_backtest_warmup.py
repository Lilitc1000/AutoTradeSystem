"""CODE 回测预热：spec/API 字段、start_date 前 bar 选择、runtime.preload 不触发 on_bar。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError as PydanticValidationError

from futures_trading.common.errors import ValidationError
from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.strategy.backtest import backtest_service
from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
    MultiPeriodBacktestEngine,
)
from futures_trading.trading.application.strategy.live.strategy_runtime import StrategyRuntime
from futures_trading.trading.router import backtest as backtest_router
from tests.support.cost import legacy_cost_model

BASE = datetime(2026, 1, 5, 9, tzinfo=UTC)


def _bar(minutes: int, ts: datetime, price: str = "3500") -> Bar:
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


def _spec(**overrides):
    raw = {
        "symbols": ["rb"],
        "params": {},
        "signal_intervals": ["15m"],
        "execution_interval": "15m",
        "start_date": "2024-01-10",
        "end_date": "2024-01-20",
        "warmup_bars": 3,
        **overrides,
    }
    return backtest_service.BacktestJobSpec.from_dict(raw)


def test_spec_parses_serializes_warmup_bars() -> None:
    spec = _spec(warmup_bars=60)
    assert spec.warmup_bars == 60
    assert spec.to_dict()["warmup_bars"] == 60
    assert backtest_service.BacktestJobSpec.from_dict({"symbols": ["rb"]}).warmup_bars == 0


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"warmup_bars": -1}, "0～1000"),
        ({"warmup_bars": 1001}, "0～1000"),
        ({"start_date": None, "warmup_bars": 5}, "start_date"),
        ({"strategy_kind": "IR", "warmup_bars": 5}, "仅支持 CODE"),
    ],
)
def test_spec_rejects_invalid_warmup(overrides, fragment: str) -> None:
    with pytest.raises(ValidationError, match=fragment):
        _spec(**overrides).validate()


def test_router_warmup_field_default_and_bounds() -> None:
    assert backtest_router.JobRequest(symbols=["rb"]).warmup_bars == 0
    assert backtest_router.JobRequest(symbols=["rb"], warmup_bars=120).warmup_bars == 120
    with pytest.raises(PydanticValidationError):
        backtest_router.JobRequest(symbols=["rb"], warmup_bars=1001)
    with pytest.raises(PydanticValidationError):
        backtest_router.JobRequest(symbols=["rb"], warmup_bars=-1)


def test_load_warmup_bars_selects_only_pre_start_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(warmup_bars=3)
    start_boundary = datetime(2024, 1, 10, 9, 0)
    start = start_boundary
    all_bars = [
        _bar(15, start - timedelta(days=4)),
        _bar(15, start - timedelta(days=3)),
        _bar(15, start - timedelta(days=2)),
        _bar(15, start - timedelta(days=1)),
        _bar(15, start),
        _bar(15, start + timedelta(hours=1)),
    ]
    captured: dict[str, object] = {}
    calls: list[dict[str, object]] = []

    def _fake_load_bars(symbol, interval, *, start=None, end=None):
        calls.append({"symbol": symbol, "interval": interval, "start": start, "end": end})
        return all_bars

    class _Book:
        def adjust_bars(self, bars, *, mode="ratio"):
            captured["adjust_count"] = len(bars)
            captured["mode"] = mode
            return list(bars)

    monkeypatch.setattr(backtest_service, "load_bars", _fake_load_bars)
    book = _Book()
    rows = backtest_service._load_warmup_bars("rb", "15m", spec, roll_book=book)
    assert [row.ts for row in rows] == [
        start - timedelta(days=3),
        start - timedelta(days=2),
        start - timedelta(days=1),
    ]
    assert captured == {"adjust_count": 3, "mode": "ratio"}
    assert len(calls) == 1
    assert calls[0]["end"] == datetime(2024, 1, 10, 0, 0)

    # no pre-start bars -> [] (no exception / no synthetic data)
    def _only_start_bar(symbol, interval, *, start=None, end=None):
        del symbol, interval, start, end
        return [_bar(15, start_boundary)]

    monkeypatch.setattr(backtest_service, "load_bars", _only_start_bar)
    assert backtest_service._load_warmup_bars("rb", "15m", spec, roll_book=book) == []


def test_preload_warms_ctx_bars_without_calling_on_bar_or_trading() -> None:
    code = """
from futures_trading.strategy_sdk import Strategy, Bar

class WarmupDemo(Strategy):
    def on_bar(self, ctx, bar: Bar) -> None:
        state = dict(ctx.state())
        calls = int(state.get("calls", 0))
        count = len(ctx.bars("rb", ctx.interval, 200))
        if calls == 0:
            state["first_bars"] = count
        state["calls"] = calls + 1
        state["last_bars"] = count
        ctx.save_state(state)
"""
    runtime = StrategyRuntime(
        instance_id="si-warmup",
        strategy_code=code,
        params={},
        subscriptions=[{"symbol": "rb", "interval": "15m"}],
        mode="BACKTEST",
        capital_slice=Decimal("1000000"),
        slice_peak=Decimal("1000000"),
        daily_pnl=Decimal("0"),
        state={},
        cost_model=legacy_cost_model(),
    )
    base = datetime(2026, 1, 5, 9, tzinfo=UTC)
    warmup = [_bar(15, base - timedelta(minutes=15 * (5 - i))) for i in range(5)]
    samples = [_bar(15, base), _bar(15, base + timedelta(minutes=15))]
    runtime.preload({("rb", 15): warmup})
    engine = MultiPeriodBacktestEngine(runtime, {("rb", 15): samples}, {"rb": samples})
    result = engine.run()
    assert result.trades == []
    assert runtime.state["calls"] == 2
    assert runtime.state["first_bars"] == 6
    assert runtime.state["last_bars"] == 7
