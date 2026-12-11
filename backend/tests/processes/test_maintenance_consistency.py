"""maintenance 派生一致性门禁：numeric/lineage 分离、完整报告落盘。"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from futures_trading.processes import maintenance

from ._derived_consistency_frames import (
    TRADING_DAY,
    derived_frame,
    loader_for,
    one_minute_frame,
)


class TestDerivedConsistencyGate:
    """派生内容一致性：只查今日最后桶，OHLC 容差 0.01、volume 精确收敛。"""

    def test_matching_last_bucket_passes(self) -> None:
        loader = loader_for(one_minute_frame(), derived_frame())
        assert (
            maintenance._check_derived_consistency(
                TRADING_DAY, symbols=["rb"], loader=loader
            )
            == []
        )
        assert maintenance._derived_consistency_gate(
            TRADING_DAY, symbols=["rb"], loader=loader
        )

    def test_price_difference_over_tolerance_fails(self) -> None:
        loader = loader_for(
            one_minute_frame(), derived_frame(close=3505.02)
        )
        problems = maintenance._check_derived_consistency(
            TRADING_DAY, symbols=["rb"], loader=loader
        )
        assert any("5m 最后桶 14:55 close 不一致" in problem for problem in problems)
        assert not maintenance._derived_consistency_gate(
            TRADING_DAY, symbols=["rb"], loader=loader
        )

    def test_price_difference_within_tolerance_passes(self) -> None:
        loader = loader_for(
            one_minute_frame(), derived_frame(close=3505.01)
        )
        assert (
            maintenance._check_derived_consistency(
                TRADING_DAY, symbols=["rb"], loader=loader
            )
            == []
        )

    def test_volume_difference_fails(self) -> None:
        loader = loader_for(
            one_minute_frame(), derived_frame(volume=51.0)
        )
        problems = maintenance._check_derived_consistency(
            TRADING_DAY, symbols=["rb"], loader=loader
        )
        assert any("volume 不一致" in problem for problem in problems)

    def test_empty_or_no_today_rows_are_skipped(self) -> None:
        stale = derived_frame(day=date(2026, 11, 5))
        loader = loader_for(one_minute_frame(), stale)
        assert (
            maintenance._check_derived_consistency(
                TRADING_DAY, symbols=["rb"], loader=loader
            )
            == []
        )

        empty_loader = loader_for(pd.DataFrame(), derived_frame())
        assert (
            maintenance._check_derived_consistency(
                TRADING_DAY, symbols=["rb"], loader=empty_loader
            )
            == []
        )

    def test_derived_today_row_without_matching_1m_bucket_fails(self) -> None:
        one = one_minute_frame().assign(
            ts=pd.to_datetime(
                [
                    datetime.combine(TRADING_DAY, datetime.min.time()).replace(
                        hour=9, minute=minute
                    )
                    for minute in range(5)
                ]
            )
        )
        loader = loader_for(one, derived_frame())
        problems = maintenance._check_derived_consistency(
            TRADING_DAY, symbols=["rb"], loader=loader
        )
        assert any("无对应 1m 数据" in problem for problem in problems)

    def test_loader_exception_is_fail_closed(self) -> None:
        def boom(_symbol: str, _interval: str) -> pd.DataFrame | None:
            raise OSError("坏文件")

        problems = maintenance._check_derived_consistency(
            TRADING_DAY, symbols=["rb"], loader=boom
        )
        assert any("一致性检查异常" in problem for problem in problems)
        assert not maintenance._derived_consistency_gate(
            TRADING_DAY, symbols=["rb"], loader=boom
        )

    def test_lineage_mismatch_only_warns_and_writes_full_report(
        self, tmp_path: Path
    ) -> None:
        one = one_minute_frame().assign(
            series="apl8", contract="apl8", source="legacy"
        )
        derived = derived_frame().assign(
            series="ap701", contract="ap701", source="tq"
        )
        loader = loader_for(one, derived)

        assert maintenance._derived_consistency_gate(
            TRADING_DAY,
            symbols=["AP"],
            loader=loader,
            report_dir=tmp_path,
        )

        report = json.loads((tmp_path / f"{TRADING_DAY.isoformat()}.json").read_text())
        assert report["numeric_count"] == 0
        assert report["lineage_count"] >= 1
