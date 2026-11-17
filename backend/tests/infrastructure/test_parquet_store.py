"""parquet_store.append_bars：skip_existing 不得覆盖磁盘已有官方 K（S2）。

实时通道（tq_stream）重放的历史 1m / 聚合桶与 backfill/build 的官方 K
同 ts 时，官方值优先；同一批内 TQ 定稿仍可覆盖 tick 末根（批内后值生效）。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from futures_trading.common.types import Price, Quantity
from futures_trading.trading.application.dtos import Bar
from futures_trading.trading.infrastructure import parquet_store


def _bar(ts: str, close: float) -> Bar:
    value = Decimal(str(close))
    return Bar(
        symbol="rb",
        interval_minutes=5,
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


def _read(tmp_path: Path) -> pd.DataFrame:
    return pd.read_parquet(tmp_path / "bars" / "5m" / "rb.parquet")


def test_skip_existing_keeps_official_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """磁盘已有 ts 保留原值，只追加新 ts。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    official = _bar("2026-11-10T09:00:00", 3500)
    assert parquet_store.append_bars([official], "rb", "5m") == 1

    added = parquet_store.append_bars(
        [
            _bar("2026-11-10T09:00:00", 9999),  # 与官方同 ts：不得覆盖
            _bar("2026-11-10T09:05:00", 3505),
        ],
        "rb",
        "5m",
        skip_existing=True,
    )
    assert added == 1
    rows = _read(tmp_path)
    assert rows["close"].tolist() == [3500.0, 3505.0]


def test_skip_existing_all_duplicates_is_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    bar = _bar("2026-11-10T09:00:00", 3500)
    parquet_store.append_bars([bar], "rb", "5m")

    assert (
        parquet_store.append_bars(
            [_bar("2026-11-10T09:00:00", 9999)], "rb", "5m", skip_existing=True
        )
        == 0
    )
    assert _read(tmp_path)["close"].tolist() == [3500.0]


def test_last_wins_within_same_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TQ 定稿覆盖 tick 末根：同一批同 ts 仍取后值。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    parquet_store.append_bars(
        [_bar("2026-11-10T09:00:00", 3500), _bar("2026-11-10T09:00:00", 3501)],
        "rb",
        "5m",
        skip_existing=True,
    )
    assert _read(tmp_path)["close"].tolist() == [3501.0]


def test_load_bars_range_filters_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """区间读取只返回 [start, end) 的 bar（启动 day seed 不得整份反序列化）。"""
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    parquet_store.append_bars(
        [
            _bar("2026-11-10T08:55:00", 3400),
            _bar("2026-11-10T09:00:00", 3500),
            _bar("2026-11-10T09:05:00", 3505),
            _bar("2026-11-10T15:00:00", 3600),
        ],
        "rb",
        "5m",
    )
    frame = parquet_store.load_bars_range(
        "rb",
        "5m",
        datetime(2026, 11, 10, 9, 0),
        datetime(2026, 11, 10, 15, 0),
    )
    assert frame is not None
    assert [pd.Timestamp(ts).isoformat() for ts in frame["ts"]] == [
        "2026-11-10T09:00:00",
        "2026-11-10T09:05:00",
    ]
    # 文件缺失按无历史返回 None，不抛异常
    assert (
        parquet_store.load_bars_range(
            "ag", "5m", datetime(2026, 11, 10), datetime(2026, 11, 11)
        )
        is None
    )
