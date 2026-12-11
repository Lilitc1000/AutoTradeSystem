"""source=tick provisional 末根的 parquet 读写语义（session-end 兜底）。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.infrastructure.market_data import parquet_store


def _tick_bar(ts: str, close: float) -> Bar:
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


def _load_frame() -> Any:
    return parquet_store.load_bars_df("rb", "5m")


class TestTickProvisionalRows:
    """source=tick 是唯一允许落盘的 provisional 终态。"""

    def test_tick_is_mapped_to_provisional_on_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars(
            [_tick_bar("2026-11-10T14:59:00", 3500)], "rb", "5m", source="tick"
        )

        frame = parquet_store.load_bars_df("rb", "5m")
        assert frame is not None
        assert frame["source"].tolist() == ["tick"]
        bars = parquet_store.df_to_bars(frame, symbol="rb", interval_minutes=5)
        assert len(bars) == 1
        assert bars[0].final is True
        assert bars[0].provisional is True

    def test_load_bars_filters_tick_by_default_and_can_keep_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars(
            [
                _tick_bar("2026-11-10T14:58:00", 3499),
                _tick_bar("2026-11-10T14:59:00", 3500),
            ],
            "rb",
            "5m",
            source="tq",
        )
        # 末根由 tick 覆盖为 provisional（模拟 session-end 写盘）
        parquet_store.append_bars(
            [_tick_bar("2026-11-10T14:59:00", 3501)], "rb", "5m", source="tick"
        )

        default = parquet_store.load_bars("rb", "5m")
        assert default is not None
        assert [bar.ts.minute for bar in default] == [58]
        assert all(bar.provisional is False for bar in default)

        kept = parquet_store.load_bars("rb", "5m", include_provisional=True)
        assert kept is not None
        assert [bar.ts.minute for bar in kept] == [58, 59]
        assert kept[-1].provisional is True

    @pytest.mark.parametrize("official_source", ["tq", "ctp", "tdx"])
    def test_tick_never_overwrites_official_rows(
        self,
        official_source: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars(
            [_tick_bar("2026-11-10T14:59:00", 3500)],
            "rb",
            "5m",
            source=official_source,
        )
        skipped: list[datetime] = []
        added = parquet_store.append_bars(
            [_tick_bar("2026-11-10T14:59:00", 9999)],
            "rb",
            "5m",
            skip_existing=True,
            source="tick",
            on_skipped=skipped.extend,
        )
        assert added == 0
        assert skipped == [datetime(2026, 11, 10, 14, 59)]
        rows = _load_frame()
        assert rows["close"].tolist() == [3500.0]
        assert rows["source"].tolist() == [official_source]

    @pytest.mark.parametrize("official_source", ["tq", "ctp", "tdx"])
    def test_official_source_overwrites_tick_row(
        self,
        official_source: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars(
            [_tick_bar("2026-11-10T14:59:00", 3500)], "rb", "5m", source="tick"
        )
        overwritten: list[datetime] = []
        skipped: list[datetime] = []
        added = parquet_store.append_bars(
            [_tick_bar("2026-11-10T14:59:00", 3600)],
            "rb",
            "5m",
            skip_existing=True,
            source=official_source,
            overwrite_sources={"tick"},
            on_overwrote=overwritten.extend,
            on_skipped=skipped.extend,
        )
        assert added == 0
        assert overwritten == [datetime(2026, 11, 10, 14, 59)]
        assert skipped == []
        rows = _load_frame()
        assert rows["close"].tolist() == [3600.0]
        assert rows["source"].tolist() == [official_source]

    def test_official_source_does_not_overwrite_other_official_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars(
            [_tick_bar("2026-11-10T14:59:00", 3500)], "rb", "5m", source="tq"
        )
        skipped: list[datetime] = []
        parquet_store.append_bars(
            [_tick_bar("2026-11-10T14:59:00", 3600)],
            "rb",
            "5m",
            skip_existing=True,
            source="ctp",
            overwrite_sources={"tick"},
            on_skipped=skipped.extend,
        )
        assert skipped == [datetime(2026, 11, 10, 14, 59)]
        rows = _load_frame()
        assert rows["close"].tolist() == [3500.0]
        assert rows["source"].tolist() == ["tq"]

    def test_overwrite_sources_default_keeps_old_skip_behavior(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        parquet_store.append_bars(
            [_tick_bar("2026-11-10T14:59:00", 3500)], "rb", "5m", source="tick"
        )
        parquet_store.append_bars(
            [_tick_bar("2026-11-10T14:59:00", 3600)],
            "rb",
            "5m",
            skip_existing=True,
            source="tq",
        )
        rows = _load_frame()
        assert rows["close"].tolist() == [3500.0]
        assert rows["source"].tolist() == ["tick"]

    def test_invalid_overwrite_source_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="overwrite_sources"):
            parquet_store.append_bars(
                [_tick_bar("2026-11-10T14:59:00", 3500)],
                "rb",
                "5m",
                overwrite_sources={"mixed"},
            )
