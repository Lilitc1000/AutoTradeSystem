"""build_intervals 身份列：聚合新行必须带 symbol/interval_minutes。"""

from __future__ import annotations

import pandas as pd
import pytest

from scripts.data.build_intervals import _aggregate_intervals, _aggregate_session

from .test_build_intervals import (
    _bars,
    _bars_frame,
    _capture_build,
    _live_bars,
    _minute_range,
)


class TestBarIdentityColumns:
    """P1：聚合输出必须带 symbol/interval_minutes，新写行不得 NaN。"""

    def test_session_aggregate_outputs_symbol_and_interval(self) -> None:
        df1 = _bars(
            [
                (f"2026-10-22 09:0{i}", 3500.0 + i, "rb2701", 1000.0 + i)
                for i in range(10)
            ]
        )

        aggregated = _aggregate_session(df1, "rb", 5)

        assert not aggregated.empty
        assert set(aggregated["symbol"]) == {"rb"}
        assert set(aggregated["interval_minutes"]) == {5}
        assert aggregated["symbol"].notna().all()
        assert aggregated["interval_minutes"].notna().all()

    def test_build_symbol_writes_non_null_identity_for_new_rows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        df1 = _bars(
            [
                (f"2026-10-22 09:0{i}", 3500.0 + i, "rb2701", 1000.0 + i)
                for i in range(10)
            ]
        )
        saved, written = _capture_build(monkeypatch, df1, existing=pd.DataFrame())

        assert written > 0
        out = saved["5m"]
        assert not out.empty
        assert out["symbol"].notna().all()
        assert out["interval_minutes"].notna().all()
        assert set(out["symbol"]) == {"rb"}
        assert set(out["interval_minutes"]) == {5}

    def test_unknown_symbol_fallback_also_has_identity(self) -> None:
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 10:00")
        frame = _bars_frame(_live_bars("rb", timestamps))

        aggregated = _aggregate_intervals(frame, "zz")

        assert set(aggregated["5m"]["symbol"]) == {"zz"}
        assert set(aggregated["5m"]["interval_minutes"]) == {5}
