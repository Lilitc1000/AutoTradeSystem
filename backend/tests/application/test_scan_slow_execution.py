"""A2c/A3 慢执行扫描契约（A2c-E09）。

覆盖：``signal<execution`` 预检放行；缺前序 confirmation 数据 422；
候选端到端成功、响应 ``pending_stats``、重复执行一致。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import ZERO, Price, Quantity
from futures_trading.trading.application.roll import RollBook
from futures_trading.trading.application.strategy.backtest import scan as scan_service
from futures_trading.trading.application.strategy.backtest.scan import (
    ScanData,
    ScanRequestError,
    execute_scan,
    load_scan_data,
    normalize_scan,
)
from futures_trading.trading.application.strategy.pending_execution import (
    PENDING_STAT_KEYS,
)
from tests.support.cost import default_cost_model


def _raw(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "symbols": ["rb"],
        "signal_intervals": ["5m"],
        "execution_interval": "15m",
        "params": {"fast_window": 2, "slow_window": 5, "atr_window": 2},
        "grid": {"fast_window": [2]},
        "initial_capital": "1000000",
        "risk_per_trade_pct": "0.01",
        "stop_multiplier": "2",
    }
    payload.update(overrides)
    return payload


def _bar(
    interval_minutes: int,
    ts: datetime,
    close: Decimal,
    *,
    symbol: str = "rb",
) -> Bar:
    return Bar(
        symbol=symbol,
        interval_minutes=interval_minutes,
        ts=ts,
        open=Price(close),
        high=Price(close + Decimal("2")),
        low=Price(close - Decimal("2")),
        close=Price(close),
        volume=Quantity(Decimal("100")),
        open_interest=Quantity(ZERO),
        contract="rb9999",
    )


def _bars_from_closes(
    interval_minutes: int, start: datetime, closes: list[Decimal]
) -> list[Bar]:
    bars: list[Bar] = []
    previous = closes[0]
    for index, close in enumerate(closes):
        bars.append(
            Bar(
                symbol="rb",
                interval_minutes=interval_minutes,
                ts=start + timedelta(minutes=interval_minutes * index),
                open=Price(previous),
                high=Price(max(previous, close) + Decimal("2")),
                low=Price(min(previous, close) - Decimal("2")),
                close=Price(close),
                volume=Quantity(Decimal("100")),
                open_interest=Quantity(ZERO),
                contract="rb9999",
            )
        )
        previous = close
    return bars


def test_normalize_allows_slow_execution() -> None:
    plan = normalize_scan(
        _raw(signal_intervals=["15m"], execution_interval="60m")
    )
    assert plan.execution_interval == "60m"
    assert plan.signal_intervals == ("15m",)


def test_invalid_execution_interval_still_422() -> None:
    with pytest.raises(ScanRequestError) as exc:
        normalize_scan(_raw(execution_interval="2h"))
    assert exc.value.code == "SCAN_EXECUTION_INTERVAL_INVALID"


def test_missing_confirmation_coverage_is_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = normalize_scan(_raw(signal_intervals=["15m"], execution_interval="60m"))
    start = datetime(2026, 1, 5, 9, 0)

    def _fake_load(symbol: str, interval: str) -> list[Bar]:
        del symbol
        if interval == "15m":
            # 信号序列整体晚于执行序列：没有可撮合的下一根 execution bar。
            return [
                _bar(15, start + timedelta(hours=8, minutes=15 * index), Decimal("3500"))
                for index in range(4)
            ]
        return [
            _bar(60, start + timedelta(hours=index), Decimal("3500"))
            for index in range(4)
        ]

    monkeypatch.setattr(scan_service, "load_bars", _fake_load)
    monkeypatch.setattr(scan_service, "get_instrument", lambda _symbol: object())
    monkeypatch.setattr(
        scan_service, "_load_scan_roll_book", lambda _start, _end: RollBook({})
    )
    with pytest.raises(ScanRequestError) as exc:
        load_scan_data(plan)
    assert exc.value.code == "SCAN_DATA_MISSING"
    assert exc.value.context["cycle"] == "confirmation"
    assert exc.value.context["interval"] == "15m"


def test_slow_scan_end_to_end_and_pending_stats() -> None:
    start = datetime(2026, 1, 5, 9, 0)
    closes = [
        Decimal("3500") - Decimal("2") * index for index in range(20)
    ] + [Decimal("3460") + Decimal("2") * (index + 1) for index in range(60)]
    signal_bars = _bars_from_closes(5, start, closes)
    execution_closes = [
        Decimal("3500") - Decimal("0.1") * index for index in range(240)
    ]
    execution_bars = _bars_from_closes(15, start, execution_closes)
    data = ScanData(
        signal_bars={("rb", 5): signal_bars},
        execution_bars={"rb": execution_bars},
        instruments={"rb": scan_service.get_instrument("rb")},
        roll_book=RollBook({}),
    )
    plan = normalize_scan(_raw())
    first = execute_scan(plan, data, default_cost_model())
    second = execute_scan(plan, data, default_cost_model())

    assert first == second
    assert first["execution_interval"] == "15m"
    assert len(first["results"]) == 1
    row = first["results"][0]
    assert row["signal_interval"] == "5m"
    assert row["execution_interval"] == "15m"
    assert set(row["pending_stats"]) == set(PENDING_STAT_KEYS)
    assert row["pending_stats"]["created"] >= 1
    assert first["pending_stats"] == row["pending_stats"]
    assert (
        first["pending_stats"]["filled"]
        + first["pending_stats"]["invalidated"]
        + first["pending_stats"]["expired"]
        + first["pending_stats"]["risk_rejected"]
        + first["pending_stats"]["rejected"]
        + first["pending_stats"]["cancelled"]
        == first["pending_stats"]["created"]
    )
