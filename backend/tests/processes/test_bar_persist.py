"""canonical 落盘辅助：定稿覆盖 tick 行、写 dirty、失败事件。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.processes.bar_persist import (
    append_canonical_bars,
    persist_tick_bar,
)
from futures_trading.trading.infrastructure.market_data import parquet_store


def _persist_bar(ts: str, close: float) -> Bar:
    value = Decimal(str(close))
    return Bar(
        symbol="rb",
        interval_minutes=1,
        ts=datetime.fromisoformat(ts),
        open=Price(value),
        high=Price(value),
        low=Price(value),
        close=Price(value),
        volume=Quantity(Decimal("10")),
        open_interest=Quantity(Decimal("1000")),
        contract="rb2701",
        final=True,
    )


def _capture_persist() -> tuple[
    list[tuple[str, dict]],
    list[tuple[str, str, datetime, str]],
    object,
    object,
]:
    published: list[tuple[str, dict]] = []
    dirty: list[tuple[str, str, datetime, str]] = []

    def publish(name: str, payload: dict) -> None:
        published.append((name, payload))

    def mark_dirty(symbol: str, interval: str, ts: datetime, *, reason: str = "") -> None:
        dirty.append((symbol, interval, ts, reason))

    return published, dirty, publish, mark_dirty


def test_official_overwrites_tick_and_marks_dirty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    parquet_store.append_bars([_persist_bar("2026-11-10T14:59:00", 3500)], "rb", "1m", source="tick")
    published, dirty, publish, mark_dirty = _capture_persist()

    append_canonical_bars(
        [_persist_bar("2026-11-10T14:59:00", 3600)],
        "rb",
        "1m",
        "tq",
        publish=publish,
        mark_derived_dirty=mark_dirty,
    )

    rows = parquet_store.load_bars_df("rb", "1m")
    assert rows is not None
    assert rows["close"].tolist() == [3600.0]
    assert rows["source"].tolist() == ["tq"]
    # tq_stream canonical 落盘未来行必须 series=contract（可追溯，不空）。
    assert rows["series"].tolist() == ["rb2701"]
    assert rows["contract"].tolist() == ["rb2701"]
    assert [name for name, _ in published] == ["md.bar.tick_overwritten"]
    assert dirty == [("rb", "1m", datetime(2026, 11, 10, 14, 59), "tick_overwritten")]


def test_tick_source_never_overwrites_existing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    parquet_store.append_bars([_persist_bar("2026-11-10T14:59:00", 3500)], "rb", "1m", source="tq")
    published, dirty, publish, mark_dirty = _capture_persist()

    persist_tick_bar(
        _persist_bar("2026-11-10T14:59:00", 9999),
        "1m",
        on_error=lambda message: published.append(("error", {"reason": message})),
    )

    rows = parquet_store.load_bars_df("rb", "1m")
    assert rows is not None
    assert rows["close"].tolist() == [3500.0]
    assert rows["source"].tolist() == ["tq"]
    assert published == []
    assert dirty == []


def test_day_overwrite_does_not_mark_derived_dirty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    day = Bar(
        symbol="rb",
        interval_minutes=1440,
        ts=datetime(2026, 11, 10),
        open=Price(Decimal("3500")),
        high=Price(Decimal("3510")),
        low=Price(Decimal("3490")),
        close=Price(Decimal("3505")),
        volume=Quantity(Decimal("100")),
        open_interest=Quantity(Decimal("1000")),
        contract="rb2701",
        final=True,
    )
    parquet_store.append_bars([day], "rb", "day", source="tick")
    published, dirty, publish, mark_dirty = _capture_persist()

    append_canonical_bars(
        [day],
        "rb",
        "day",
        "tq",
        publish=publish,
        mark_derived_dirty=mark_dirty,
    )

    assert dirty == []
    assert [name for name, _ in published] == ["md.bar.tick_overwritten"]


def test_tick_persist_write_failure_calls_on_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """W-T-10：tick 落盘失败不冒泡，必须回调 on_error（上层据此发事件）。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)

    def _boom(_bars: list[object], **_kwargs: object) -> object:
        raise OSError("disk full")

    monkeypatch.setattr(parquet_store, "bars_to_df", _boom)
    errors: list[str] = []

    added = persist_tick_bar(
        _persist_bar("2026-11-10T14:59:00", 3500),
        "1m",
        on_error=errors.append,
    )

    assert added == 0
    assert len(errors) == 1
    assert "disk full" in errors[0]


def test_publish_bar_persist_failed_publishes_observable_event() -> None:
    """W-T-10：落盘失败事件带 symbol/interval/source/reason，不静默。"""
    from futures_trading.processes.bar_persist import publish_bar_persist_failed

    published: list[tuple[str, dict]] = []

    def publish(name: str, payload: dict) -> None:
        published.append((name, payload))

    publish_bar_persist_failed(publish, "rb", "1m", "tick", "disk full")

    assert [name for name, _ in published] == ["md.bar.persist_failed"]
    payload = published[0][1]
    assert payload["event"] == "BAR_PERSIST_FAILED"
    assert payload["symbol"] == "rb"
    assert payload["interval"] == "1m"
    assert payload["source"] == "tick"
    assert "disk full" in payload["reason"]

def test_tq_canonical_overwrites_tdx_and_legacy_but_not_ctp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TQ 实时定稿是 tdx/legacy 的更高权威：同 ts 可覆盖；CTP 不被 TQ 覆盖。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    parquet_store.append_bars([_persist_bar("2026-11-10T14:57:00", 3500)], "rb", "1m", source="tdx")
    parquet_store.append_bars([_persist_bar("2026-11-10T14:58:00", 3501)], "rb", "1m", source=None)
    parquet_store.append_bars([_persist_bar("2026-11-10T14:59:00", 3502)], "rb", "1m", source="ctp")
    published, dirty, publish, mark_dirty = _capture_persist()

    append_canonical_bars(
        [
            _persist_bar("2026-11-10T14:57:00", 3600),
            _persist_bar("2026-11-10T14:58:00", 3601),
            _persist_bar("2026-11-10T14:59:00", 3602),
        ],
        "rb",
        "1m",
        "tq",
        publish=publish,
        mark_derived_dirty=mark_dirty,
    )

    rows = parquet_store.load_bars_df("rb", "1m").set_index("ts")
    assert rows.loc[pd.Timestamp("2026-11-10T14:57:00"), "close"] == 3600.0
    assert rows.loc[pd.Timestamp("2026-11-10T14:58:00"), "close"] == 3601.0
    assert rows.loc[pd.Timestamp("2026-11-10T14:57:00"), "source"] == "tq"
    assert rows.loc[pd.Timestamp("2026-11-10T14:58:00"), "source"] == "tq"
    # ctp 是更高优先级：TQ 不覆盖，也不触发覆盖 dirty。
    assert rows.loc[pd.Timestamp("2026-11-10T14:59:00"), "close"] == 3502.0
    assert rows.loc[pd.Timestamp("2026-11-10T14:59:00"), "source"] == "ctp"
    assert [name for name, _ in published] == [
        "md.bar.persist_skipped_existing",
        "md.bar.tick_overwritten",
    ]
    assert dirty == [
        ("rb", "1m", datetime(2026, 11, 10, 14, 57), "tick_overwritten"),
        ("rb", "1m", datetime(2026, 11, 10, 14, 58), "tick_overwritten"),
    ]
