"""tq_stream TQ 订阅改造：只订阅 1m、限流退避、失败隔离、启动缺口标记。"""

from __future__ import annotations

import sys
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.processes import tq_stream


class _FakeApi:
    def __init__(self, fail_substrings: tuple[str, ...] = ()) -> None:
        self.fail_substrings = fail_substrings
        self.kline_calls: list[str] = []
        self.quote_calls: list[str] = []

    def get_kline_serial(self, symbol: str, _seconds: int, data_length: int = 0) -> Any:
        _ = data_length
        self.kline_calls.append(symbol)
        if any(part in symbol for part in self.fail_substrings):
            raise RuntimeError("TQ rate limited")
        return object()

    def get_quote_list(self, _symbols: list[str]) -> list[Any]:
        raise RuntimeError("batch failed")

    def get_quote(self, symbol: str) -> Any:
        self.quote_calls.append(symbol)
        if "hc" in symbol:
            raise RuntimeError("quote failed")
        return SimpleNamespace(instrument_id=symbol)


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tq_stream, "SUBSCRIBE_RETRIES", 1)
    monkeypatch.setattr(tq_stream, "SUBSCRIBE_BACKOFF_SECONDS", (0, 0, 0))
    monkeypatch.setattr(tq_stream, "SUBSCRIBE_BATCH_PAUSE_SECONDS", 0)


def test_normalize_intervals_only_accepts_1m() -> None:
    assert tq_stream._normalize_intervals(["1m"]) == ["1m"]
    assert tq_stream._normalize_intervals(["1m", "5m", "15m", "60m"]) == ["1m"]
    assert tq_stream._normalize_intervals([]) == ["1m"]


def test_main_defaults_to_1m(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _fake_run(symbols: list[str], intervals: list[str]) -> int:
        captured["symbols"] = symbols
        captured["intervals"] = intervals
        return 0

    monkeypatch.setattr(tq_stream, "run", _fake_run)
    monkeypatch.setattr(sys, "argv", ["tq_stream"])
    assert tq_stream.main() == 0
    assert captured["intervals"] == ["1m"]


def test_with_retry_retries_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tq_stream, "SUBSCRIBE_RETRIES", 3)
    calls: list[int] = []

    def _action() -> str:
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("busy")
        return "ok"

    assert tq_stream._with_retry(_action, what="test") == "ok"
    assert len(calls) == 3


def test_kline_subscribe_failure_isolated_per_symbol() -> None:
    api = _FakeApi(fail_substrings=("hc",))
    failures: list[tuple[str, str]] = []

    klines = tq_stream._subscribe_klines(
        api, ["rb", "hc"], lambda symbol, reason: failures.append((symbol, reason))
    )

    assert ("rb", "1m") in klines
    assert ("hc", "1m") not in klines
    assert failures and failures[0][0] == "hc"
    # 失败品种不阻断后续品种的订阅
    assert len(api.kline_calls) == 2


def test_quote_batch_failure_falls_back_to_single() -> None:
    api = _FakeApi()
    failures: list[tuple[str, str]] = []

    quotes = tq_stream._subscribe_quotes(
        api, ["rb", "hc"], lambda symbol, reason: failures.append((symbol, reason))
    )

    assert list(quotes) == ["rb"]
    assert failures and failures[0][0] == "hc"


def test_detect_startup_gap_within_tq_window() -> None:
    gap = tq_stream._detect_startup_gap(
        "rb",
        datetime(2026, 11, 10, 9, 0),
        datetime(2026, 11, 10, 9, 10),
    )
    assert gap is not None
    assert gap["missing_minutes"] == 9
    assert gap["needs_backfill"] is False
    assert gap["tq_window"] == tq_stream.TQ_KLINE_LENGTH


def test_detect_startup_gap_over_tq_window_needs_backfill() -> None:
    gap = tq_stream._detect_startup_gap(
        "rb",
        datetime(2026, 11, 10, 9, 0),
        datetime(2026, 11, 11, 9, 10),
    )
    assert gap is not None
    assert gap["missing_minutes"] > tq_stream.TQ_KLINE_LENGTH
    assert gap["needs_backfill"] is True


def test_detect_startup_gap_ignores_weekend_and_covered_window() -> None:
    # 周五收盘到周一开盘没有交易分钟差；非交易间隔不算缺口
    assert (
        tq_stream._detect_startup_gap(
            "IF", datetime(2026, 11, 13, 15, 0), datetime(2026, 11, 16, 9, 30)
        )
        is None
    )
    # TQ 序列已覆盖 Parquet 水位 → 无缺口
    assert (
        tq_stream._detect_startup_gap(
            "rb", datetime(2026, 11, 10, 9, 10), datetime(2026, 11, 10, 9, 0)
        )
        is None
    )
    assert tq_stream._detect_startup_gap("rb", None, datetime(2026, 11, 10, 9, 0)) is None
