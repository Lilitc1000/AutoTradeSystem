"""build_intervals：合并逻辑（F-104）+ 5m/15m/60m 与实时聚合一致性。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.types import Price, Quantity
from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
    MultiIntervalAggregator,
    bucket_start,
)
from scripts.data.build_intervals import (
    _aggregate_intervals,
    _aggregate_session,
    _check_no_nan_overwrite,
    build_symbol,
)


def _bars(rows: list[tuple[str, float, object, float]]) -> pd.DataFrame:
    """构造 bar DataFrame（row = ts, close, contract, open_interest）。"""
    return pd.DataFrame(
        {
            "symbol": ["rb"] * len(rows),
            "interval_minutes": [1] * len(rows),
            "ts": pd.to_datetime([r[0] for r in rows]),
            "open": [r[1] for r in rows],
            "high": [r[1] + 2 for r in rows],
            "low": [r[1] - 2 for r in rows],
            "close": [r[1] for r in rows],
            "volume": [100.0] * len(rows),
            "open_interest": [r[3] for r in rows],
            "contract": [r[2] for r in rows],
        }
    )


def _capture_build(
    monkeypatch: pytest.MonkeyPatch,
    df1: pd.DataFrame,
    existing: pd.DataFrame,
    *,
    replace: bool = False,
    replace_start: str | None = None,
) -> tuple[dict[str, pd.DataFrame], int]:
    """注入 load/save，执行 build_symbol("rb") 并返回捕获的写入结果。"""
    saved: dict[str, pd.DataFrame] = {}

    def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
        if interval == "1m":
            return df1
        if interval == "5m":
            return existing
        return None

    def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
        saved[interval] = df

    monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
    monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)
    if replace:
        written = build_symbol("rb", replace=True)
    elif replace_start is not None:
        written = build_symbol("rb", replace_start=replace_start)
    else:
        written = build_symbol("rb")
    return saved, written


class TestBuildIntervalsMerge:
    """默认合并保留既有官方分钟 K，只补空白 ts；--replace 才覆盖。"""

    def test_default_merge_keeps_existing_and_only_fills_blank_ts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1m 覆盖 2026-10-22 09:00-09:09（换月后 rb2701）
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
                ("2026-10-22 09:04", 3504.0, "rb2701", 1004.0),
                ("2026-10-22 09:05", 3505.0, "rb2701", 1005.0),
                ("2026-10-22 09:06", 3506.0, "rb2701", 1006.0),
                ("2026-10-22 09:07", 3507.0, "rb2701", 1007.0),
                ("2026-10-22 09:08", 3508.0, "rb2701", 1008.0),
                ("2026-10-22 09:09", 3509.0, "rb2701", 1009.0),
            ]
        )
        # 现有 5m：历史长尾（rb2610）+ 与 1m 同 ts 的官方行
        existing = _bars(
            [
                ("2026-10-20 09:00", 3400.0, "rb2610", 500.0),
                ("2026-10-22 09:00", 3490.0, "rb2610", 500.0),
            ]
        )
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        # 不完整最后桶按守卫跳过写入，因此写入周期数不再恒等于全部周期。
        assert build_symbol("rb") > 0

        out = saved["5m"].set_index("ts")
        # 历史长尾（1m 未覆盖）：contract/OI 原样保留
        old = out.loc[pd.Timestamp("2026-10-20 09:00")]
        assert old["contract"] == "rb2610"
        assert old["open_interest"] == 500.0
        # 同 ts 的既有官方行优先：不被 1m 聚合覆盖
        kept = out.loc[pd.Timestamp("2026-10-22 09:00")]
        assert kept["close"] == 3490.0
        assert kept["contract"] == "rb2610"
        assert kept["open_interest"] == 500.0
        # agg 仅补空白 ts（09:05 既有数据没有）
        added = out.loc[pd.Timestamp("2026-10-22 09:05")]
        assert added["close"] == 3509.0
        assert added["contract"] == "rb2701"
        assert added["open_interest"] == 1009.0
        # 既有行不被整列 NaN 清空
        assert out["open_interest"].notna().all()
        assert out["contract"].notna().all()

    def test_incomplete_1m_bucket_does_not_overwrite_existing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """缺口 1m 聚合出的失真桶不得覆盖已有官方分钟 K。"""
        # 5m 09:00 桶缺 09:04：聚合 open/high/low/close 已失真
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
            ]
        )
        existing = _bars([("2026-10-22 09:00", 3490.0, "rb2610", 500.0)])
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        build_symbol("rb")

        out = saved["5m"].set_index("ts")
        kept = out.loc[pd.Timestamp("2026-10-22 09:00")]
        assert kept["close"] == 3490.0
        assert kept["contract"] == "rb2610"
        assert kept["open_interest"] == 500.0

    def test_incomplete_last_bucket_guard_applies_to_replace_start(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """replace-start 不得用缺 09:04 的半成品桶覆盖 10-22 既有官方行。"""
        df1 = _bars(
            [
                ("2026-10-21 09:00", 3400.0, "rb2701", 600.0),
                ("2026-10-21 09:01", 3401.0, "rb2701", 601.0),
                ("2026-10-21 09:02", 3402.0, "rb2701", 602.0),
                ("2026-10-21 09:03", 3403.0, "rb2701", 603.0),
                ("2026-10-21 09:04", 3404.0, "rb2701", 604.0),
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
            ]
        )
        existing = _bars(
            [
                ("2026-10-21 09:00", 3390.0, "rb2610", 500.0),
                ("2026-10-22 09:00", 3490.0, "rb2610", 500.0),
                ("2026-10-22 09:05", 3495.0, "rb2610", 500.0),
            ]
        )
        saved, _written = _capture_build(
            monkeypatch, df1, existing, replace_start="2026-10-22"
        )

        out = saved["5m"].set_index("ts")
        assert out.loc[pd.Timestamp("2026-10-21 09:00"), "close"] == 3390.0
        assert out.loc[pd.Timestamp("2026-10-22 09:00"), "close"] == 3490.0
        assert out.loc[pd.Timestamp("2026-10-22 09:05"), "close"] == 3495.0
        # 缺根 10-22 09:00 桶没有被 1m 聚合新增/覆盖
        assert out.loc[pd.Timestamp("2026-10-22 09:00"), "contract"] == "rb2610"

    def test_existing_rows_keep_legacy_source_and_new_rows_use_agg_source(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """既有行无 source：不得被 1m 聚合 source 填充；新补行才带 agg source。"""
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
                ("2026-10-22 09:04", 3504.0, "rb2701", 1004.0),
                ("2026-10-22 09:05", 3505.0, "rb2701", 1005.0),
                ("2026-10-22 09:06", 3506.0, "rb2701", 1006.0),
                ("2026-10-22 09:07", 3507.0, "rb2701", 1007.0),
                ("2026-10-22 09:08", 3508.0, "rb2701", 1008.0),
                ("2026-10-22 09:09", 3509.0, "rb2701", 1009.0),
            ]
        )
        df1["source"] = "tq"
        # 既有 5m 文件没有 source 列（CTP-B 前的旧文件）
        existing = _bars([("2026-10-22 09:00", 3490.0, "rb2610", 500.0),
                          ("2026-10-21 09:00", 3400.0, "rb2610", 500.0)])
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        build_symbol("rb")

        out = saved["5m"].set_index("ts")
        # 旧行保持 legacy，不被 agg 的 tq 填充
        assert out.loc[pd.Timestamp("2026-10-22 09:00"), "source"] == "legacy"
        assert out.loc[pd.Timestamp("2026-10-21 09:00"), "source"] == "legacy"
        # 1m 聚合新补的 09:05 桶带真实来源 tq
        assert out.loc[pd.Timestamp("2026-10-22 09:05"), "source"] == "tq"

    def test_replace_overwrites_existing_official_rows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--replace 才允许 1m 聚合覆盖既有行（整文件重建）。"""
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
                ("2026-10-22 09:04", 3504.0, "rb2701", 1004.0),
            ]
        )
        existing = _bars(
            [
                ("2026-10-22 09:00", 3490.0, "rb2610", 500.0),
                ("2026-10-22 09:05", 3495.0, "rb2610", 500.0),
            ]
        )
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        build_symbol("rb", replace=True)

        out = saved["5m"].set_index("ts")
        # 1m 聚合覆盖同 ts 既有行
        replaced = out.loc[pd.Timestamp("2026-10-22 09:00")]
        assert replaced["close"] == 3504.0
        assert replaced["contract"] == "rb2701"
        assert replaced["open_interest"] == 1004.0
        # 整文件替换：1m 未覆盖的既有行不保留
        assert pd.Timestamp("2026-10-22 09:05") not in out.index

    def test_replace_start_only_covers_rows_on_or_after_start(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """replace-start：旧行原样保留，start 后同 ts 被覆盖，缺失 ts 不删除。"""
        df1 = _bars(
            [
                ("2026-10-20 09:00", 3410.0, "rb2701", 600.0),
                ("2026-10-20 09:01", 3411.0, "rb2701", 601.0),
                ("2026-10-20 09:02", 3412.0, "rb2701", 602.0),
                ("2026-10-20 09:03", 3413.0, "rb2701", 603.0),
                ("2026-10-20 09:04", 3414.0, "rb2701", 604.0),
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
                ("2026-10-22 09:04", 3504.0, "rb2701", 1004.0),
            ]
        )
        existing = _bars(
            [
                ("2026-10-20 09:00", 3400.0, "rb2610", 500.0),
                ("2026-10-22 09:00", 3490.0, "rb2610", 500.0),
                ("2026-10-22 09:05", 3495.0, "rb2610", 500.0),
            ]
        )
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        build_symbol("rb", replace_start="2026-10-22")

        out = saved["5m"].set_index("ts")
        # 早于 replace-start 的既有行原样保留（同 ts 也不被 1m 覆盖）。
        old = out.loc[pd.Timestamp("2026-10-20 09:00")]
        assert old["close"] == 3400.0
        assert old["contract"] == "rb2610"
        assert old["open_interest"] == 500.0
        # replace-start 当天同 ts 被 1m 聚合覆盖。
        replaced = out.loc[pd.Timestamp("2026-10-22 09:00")]
        assert replaced["close"] == 3504.0
        assert replaced["contract"] == "rb2701"
        assert replaced["open_interest"] == 1004.0
        # replace-start 之后但 1m 聚合没有的既有行保留（不删除）。
        kept = out.loc[pd.Timestamp("2026-10-22 09:05")]
        assert kept["close"] == 3495.0
        assert kept["contract"] == "rb2610"
        assert kept["open_interest"] == 500.0

    def test_replace_and_replace_start_are_mutually_exclusive(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "scripts.data.build_intervals.load_bars_df",
            lambda _symbol, _interval: _bars([("2026-10-22 09:00", 3500.0, "rb2701", 1.0)]),
        )
        with pytest.raises(ValueError, match="互斥"):
            build_symbol("rb", replace=True, replace_start="2026-10-22")

    def test_nan_oi_from_1m_does_not_clear_history(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # TDX 来源 1m 无 OI（整列 NaN）：不得把已有历史 OI 覆盖成 NaN
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", float("nan")),
                ("2026-10-22 09:01", 3501.0, "rb2701", float("nan")),
            ]
        )
        existing = _bars(
            [
                ("2026-10-20 09:00", 3400.0, "rb2610", 500.0),
                ("2026-10-22 09:00", 3490.0, "rb2610", 500.0),
            ]
        )
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        build_symbol("rb")

        out = saved["5m"].set_index("ts")
        assert out.loc[pd.Timestamp("2026-10-20 09:00"), "open_interest"] == 500.0
        assert out.loc[pd.Timestamp("2026-10-22 09:00"), "open_interest"] == 500.0

    def test_swap_boundary_nan_stays_nan_without_history(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """无历史值时不 ffill，NaN 保持并交给数据校验暴露（最后桶须完整）。"""
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
                ("2026-10-22 09:04", 3504.0, "rb2701", 1004.0),
                ("2026-10-22 09:05", 3505.0, float("nan"), float("nan")),
                ("2026-10-22 09:06", 3506.0, float("nan"), float("nan")),
                ("2026-10-22 09:07", 3507.0, float("nan"), float("nan")),
                ("2026-10-22 09:08", 3508.0, float("nan"), float("nan")),
                ("2026-10-22 09:09", 3509.0, float("nan"), float("nan")),
            ]
        )
        existing = _bars([("2026-10-22 09:00", 3490.0, "rb2610", 500.0)])
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        build_symbol("rb")

        out = saved["5m"].set_index("ts")
        assert pd.isna(out.loc[pd.Timestamp("2026-10-22 09:05"), "contract"])
        assert pd.isna(out.loc[pd.Timestamp("2026-10-22 09:05"), "open_interest"])

    def test_nan_overwrite_guard_raises(self) -> None:
        before = pd.DataFrame(
            {"contract": ["rb2610"], "open_interest": [500.0]},
            index=pd.to_datetime(["2026-10-20 09:00"]),
        )
        after = pd.DataFrame(
            {"contract": [None], "open_interest": [float("nan")]},
            index=pd.to_datetime(["2026-10-20 09:00"]),
        )
        with pytest.raises(ValueError, match="被 NaN 覆盖"):
            _check_no_nan_overwrite(before, after, ("contract", "open_interest"))

    def test_nan_overwrite_guard_allows_clean_merge(self) -> None:
        before = pd.DataFrame(
            {"contract": ["rb2610"], "open_interest": [500.0]},
            index=pd.to_datetime(["2026-10-20 09:00"]),
        )
        after = before.copy()
        _check_no_nan_overwrite(before, after, ("contract", "open_interest"))


def _minute_range(start: str, end: str) -> list[datetime]:
    """[start, end) 逐分钟时间序列。"""
    cursor = datetime.fromisoformat(start)
    stop = datetime.fromisoformat(end)
    rows: list[datetime] = []
    while cursor < stop:
        rows.append(cursor)
        cursor += timedelta(minutes=1)
    return rows


def _live_bars(
    symbol: str, timestamps: list[datetime], contract: str | None = None
) -> list[Bar]:
    """构造 1m final 序列（与 build 输入同一份 OHLCV）。"""
    label = contract or f"{symbol}2701"
    return [
        Bar(
            symbol=symbol,
            interval_minutes=1,
            ts=ts,
            open=Price(Decimal(str(3500 + index))),
            high=Price(Decimal(str(3501 + index))),
            low=Price(Decimal(str(3499 + index))),
            close=Price(Decimal(str(3500 + index))),
            volume=Quantity(Decimal("10")),
            open_interest=Quantity(Decimal(str(1000 + index))),
            contract=label,
            final=True,
        )
        for index, ts in enumerate(timestamps)
    ]


def _bars_frame(bars: list[Bar]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "symbol": [bar.symbol for bar in bars],
            "interval_minutes": [bar.interval_minutes for bar in bars],
            "ts": pd.to_datetime([bar.ts for bar in bars]),
            "open": [float(bar.open) for bar in bars],
            "high": [float(bar.high) for bar in bars],
            "low": [float(bar.low) for bar in bars],
            "close": [float(bar.close) for bar in bars],
            "volume": [float(bar.volume) for bar in bars],
            "open_interest": [float(bar.open_interest) for bar in bars],
            "contract": [bar.contract for bar in bars],
        }
    )


def _live_aggregate(bars: list[Bar], symbol: str, minutes: int) -> dict[datetime, Bar]:
    """实时 MultiIntervalAggregator 产出的大周期 final（按 ts 索引）。"""
    aggregator = MultiIntervalAggregator(symbol, {f"{minutes}m": minutes})
    finals: dict[datetime, Bar] = {}
    for bar in bars:
        for final in aggregator.on_final(bar):
            finals[final.ts] = final
    return finals


def _assert_matches_live(build_df: pd.DataFrame, live: dict[datetime, Bar]) -> None:
    indexed = build_df.set_index("ts") if "ts" in build_df.columns else build_df
    assert {ts.to_pydatetime() for ts in indexed.index} == set(live)
    for ts, bar in live.items():
        row = indexed.loc[pd.Timestamp(ts)]
        assert Decimal(str(row["open"])) == Decimal(bar.open)
        assert Decimal(str(row["high"])) == Decimal(bar.high)
        assert Decimal(str(row["low"])) == Decimal(bar.low)
        assert Decimal(str(row["close"])) == Decimal(bar.close)
        assert Decimal(str(row["volume"])) == Decimal(bar.volume)
        assert Decimal(str(row["open_interest"])) == Decimal(bar.open_interest)
        assert str(row["contract"]) == bar.contract


class TestSessionAggregationMatchesLive:
    """全部分钟周期：build 的 session 边界聚合与实时 MultiIntervalAggregator 一致。"""

    def test_day_all_minute_intervals_match_live(self) -> None:
        timestamps = (
            _minute_range("2026-11-10 09:00", "2026-11-10 10:15")
            + _minute_range("2026-11-10 10:30", "2026-11-10 11:30")
            + _minute_range("2026-11-10 13:30", "2026-11-10 15:00")
        )
        bars = _live_bars("rb", timestamps)
        frame = _bars_frame(bars)
        for minutes in (3, 5, 15, 30, 60, 240):
            live = _live_aggregate(bars, "rb", minutes)
            assert live, f"{minutes}m 实时聚合未产出 final"
            _assert_matches_live(_aggregate_session(frame, "rb", minutes), live)

    def test_60m_10_00_bucket_spans_small_break(self) -> None:
        timestamps = _minute_range("2026-11-10 10:00", "2026-11-10 10:15") + _minute_range(
            "2026-11-10 10:30", "2026-11-10 11:00"
        )
        bars = _live_bars("rb", timestamps)
        build = _aggregate_session(_bars_frame(bars), "rb", 60).set_index("ts")
        live = _live_aggregate(bars, "rb", 60)
        _assert_matches_live(build, live)
        assert list(live) == [datetime(2026, 11, 10, 10, 0)]
        # 10:15 小节休息不是 60m 桶结束：10:00–10:14 + 10:30–10:59 共 45 根
        assert Decimal(str(build.loc[pd.Timestamp("2026-11-10 10:00"), "volume"])) == Decimal(
            "450"
        )

    def test_night_session_and_early_morning_close_match_live(self) -> None:
        timestamps = _minute_range("2026-11-10 21:00", "2026-11-11 02:30")
        bars = _live_bars("ag", timestamps)
        frame = _bars_frame(bars)
        for minutes in (3, 5, 15, 30, 60, 240):
            _assert_matches_live(_aggregate_session(frame, "ag", minutes), _live_aggregate(bars, "ag", minutes))
        index_60 = {
            ts.to_pydatetime()
            for ts in _aggregate_session(frame, "ag", 60)["ts"]
        }
        assert datetime(2026, 11, 11, 2, 0) in index_60  # 02:00 桶到 02:30 收盘
        assert datetime(2026, 11, 11, 3, 0) not in index_60

    def test_4h_night_roll_buckets_match_live(self) -> None:
        """4h 跨夜盘：20:00 桶到 23:00、00:00 桶到 02:30，与实时同口径。"""
        timestamps = _minute_range("2026-11-10 21:00", "2026-11-11 02:30")
        bars = _live_bars("ag", timestamps)
        build = _aggregate_session(_bars_frame(bars), "ag", 240).set_index("ts")
        live = _live_aggregate(bars, "ag", 240)
        _assert_matches_live(build, live)
        assert set(live) == {datetime(2026, 11, 10, 20, 0), datetime(2026, 11, 11, 0, 0)}

    def test_day_close_60m_bucket(self) -> None:
        timestamps = _minute_range("2026-11-10 14:00", "2026-11-10 15:00")
        bars = _live_bars("rb", timestamps)
        build = _aggregate_session(_bars_frame(bars), "rb", 60).set_index("ts")
        live = _live_aggregate(bars, "rb", 60)
        _assert_matches_live(build, live)
        assert list(live) == [datetime(2026, 11, 10, 14, 0)]

    def test_non_trading_rows_are_dropped_like_live(self) -> None:
        """午休/夜盘收盘后的脏 1m 不得进入大周期桶（实时会跳过这些桶）。"""
        timestamps = sorted(
            _minute_range("2026-11-10 09:00", "2026-11-10 10:00")
            + [datetime(2026, 11, 10, 12, 0), datetime(2026, 11, 10, 23, 30)]
        )
        bars = _live_bars("rb", timestamps)
        build = _aggregate_session(_bars_frame(bars), "rb", 60).set_index("ts")
        live = _live_aggregate(bars, "rb", 60)
        _assert_matches_live(build, live)
        index_60 = {ts.to_pydatetime() for ts in build.index}
        assert datetime(2026, 11, 10, 12, 0) not in index_60
        assert datetime(2026, 11, 10, 23, 0) not in index_60

    @pytest.mark.parametrize(
        ("ts", "minutes"),
        [
            ("2026-11-10 09:07:00", 5),
            ("2026-11-10 14:59:00", 15),
            ("2026-11-10 23:59:00", 60),
            ("2026-11-11 02:29:00", 60),
        ],
    )
    def test_floor_matches_bucket_start(self, ts: str, minutes: int) -> None:
        """向量化 floor 必须与实时 bucket_start 完全同义（分桶起点一致性）。"""
        moment = datetime.fromisoformat(ts)
        assert pd.Timestamp(moment).floor(f"{minutes}min").to_pydatetime() == bucket_start(
            moment, minutes
        )

    def test_contract_uses_last_non_empty_like_live(self) -> None:
        """桶内末根 contract 为空时取最后一个非空值（实时 aggregate_bucket 语义）。"""
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 09:05")
        bars = _live_bars("rb", timestamps)
        bars[-1] = Bar(
            symbol=bars[-1].symbol,
            interval_minutes=1,
            ts=bars[-1].ts,
            open=bars[-1].open,
            high=bars[-1].high,
            low=bars[-1].low,
            close=bars[-1].close,
            volume=bars[-1].volume,
            open_interest=bars[-1].open_interest,
            contract="",
            final=True,
        )
        build = _aggregate_session(_bars_frame(bars), "rb", 5).set_index("ts")
        live = _live_aggregate(bars, "rb", 5)
        _assert_matches_live(build, live)
        assert str(build.loc[pd.Timestamp("2026-11-10 09:00"), "contract"]) == "rb2701"

    def test_unknown_symbol_falls_back_to_natural_alignment(self) -> None:
        """无静态 session 表的品种不能被整品种过滤成空文件。"""
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 10:00")
        bars = _live_bars("rb", timestamps)
        aggregated = _aggregate_intervals(_bars_frame(bars), "zz")
        assert not aggregated["5m"].empty
        assert not aggregated["15m"].empty
        assert not aggregated["60m"].empty


class TestSeriesInheritance:
    """series 双字段：聚合结果从桶内最后一根 1m 继承 series，不丢。"""

    def test_session_aggregation_inherits_last_1m_series(self) -> None:
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 09:05")
        frame = _bars_frame(_live_bars("rb", timestamps))
        frame["series"] = ["rb2610", "rb2610", "rb2701", "rb2701", "rb2701"]

        aggregated = _aggregate_session(frame, "rb", 5).set_index("ts")

        assert aggregated.loc[pd.Timestamp("2026-11-10 09:00"), "series"] == "rb2701"
        # contract 仍取桶内最后一个非空值，与 series 互不替代
        assert aggregated.loc[pd.Timestamp("2026-11-10 09:00"), "contract"] == "rb2701"

    def test_missing_1m_series_does_not_fabricate_column(self) -> None:
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 09:05")
        aggregated = _aggregate_session(_bars_frame(_live_bars("rb", timestamps)), "rb", 5)
        assert "series" not in aggregated.columns

    def test_build_symbol_fills_series_for_new_rows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """重建派生周期：新补行带 1m 末根 series，旧行缺 series 时留空。"""
        df1 = _bars(
            [
                ("2026-10-22 09:00", 3500.0, "rb2701", 1000.0),
                ("2026-10-22 09:01", 3501.0, "rb2701", 1001.0),
                ("2026-10-22 09:02", 3502.0, "rb2701", 1002.0),
                ("2026-10-22 09:03", 3503.0, "rb2701", 1003.0),
                ("2026-10-22 09:04", 3504.0, "rb2701", 1004.0),
                ("2026-10-22 09:05", 3505.0, "rb2701", 1005.0),
                ("2026-10-22 09:06", 3506.0, "rb2701", 1006.0),
                ("2026-10-22 09:07", 3507.0, "rb2701", 1007.0),
                ("2026-10-22 09:08", 3508.0, "rb2701", 1008.0),
                ("2026-10-22 09:09", 3509.0, "rb2701", 1009.0),
            ]
        )
        df1["series"] = ["rb888"] * len(df1)
        existing = _bars(
            [
                ("2026-10-20 09:00", 3400.0, "rb2610", 500.0),
                ("2026-10-22 09:00", 3490.0, "rb2610", 500.0),
            ]
        )
        saved: dict[str, pd.DataFrame] = {}

        def fake_load(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return df1
            if interval == "5m":
                return existing
            return None

        def fake_save(df: pd.DataFrame, _symbol: str, interval: str) -> None:
            saved[interval] = df

        monkeypatch.setattr("scripts.data.build_intervals.load_bars_df", fake_load)
        monkeypatch.setattr("scripts.data.build_intervals.save_bars", fake_save)

        build_symbol("rb")

        out = saved["5m"].set_index("ts")
        assert out.loc[pd.Timestamp("2026-10-22 09:05"), "series"] == "rb888"
        assert pd.isna(out.loc[pd.Timestamp("2026-10-20 09:00"), "series"])
        assert str(out.loc[pd.Timestamp("2026-10-20 09:00"), "contract"]) == "rb2610"

    def test_unknown_symbol_fallback_attaches_series(self) -> None:
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 10:00")
        frame = _bars_frame(_live_bars("rb", timestamps))
        frame["series"] = ["rb888"] * len(frame)

        aggregated = _aggregate_intervals(frame, "zz")

        assert set(aggregated["5m"]["series"]) == {"rb888"}
        assert set(aggregated["60m"]["series"]) == {"rb888"}


class TestCrossSourceBuckets:
    """CTP-B：1m 跨 source 的桶不写（不得生成 mixed 行），同源桶带 source。"""

    def test_mixed_source_bucket_is_dropped(self) -> None:
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 09:05")
        frame = _bars_frame(_live_bars("rb", timestamps))
        frame["source"] = ["ctp", "ctp", "tq", "tq", "tq"]
        aggregated = _aggregate_session(frame, "rb", 5)
        assert aggregated.empty

    def test_single_source_bucket_keeps_source(self) -> None:
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 09:05")
        frame = _bars_frame(_live_bars("rb", timestamps))
        frame["source"] = ["ctp"] * 5
        aggregated = _aggregate_session(frame, "rb", 5).set_index("ts")
        assert aggregated["source"].tolist() == ["ctp"]

    def test_missing_source_column_is_legacy_not_mixed(self) -> None:
        """旧 1m 文件无 source 列：全部按 legacy，不能误判混源。"""
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 09:05")
        aggregated = _aggregate_session(_bars_frame(_live_bars("rb", timestamps)), "rb", 5)
        assert len(aggregated) == 1
        assert aggregated["source"].tolist() == ["legacy"]

    def test_legacy_with_tq_is_not_mixed(self) -> None:
        """legacy 只与未知合并：旧行 + 新 TQ 行不判 mixed，桶照常生成。"""
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 09:05")
        frame = _bars_frame(_live_bars("rb", timestamps))
        frame["source"] = ["legacy", "legacy", "tq", "tq", "tq"]
        aggregated = _aggregate_session(frame, "rb", 5)
        assert len(aggregated) == 1
        assert aggregated["source"].tolist() == ["tq"]

    def test_legacy_with_ctp_is_not_mixed(self) -> None:
        """legacy + CTP 不判 mixed（只有 ctp↔tq 才跨源），source 取 ctp。"""
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 09:05")
        frame = _bars_frame(_live_bars("rb", timestamps))
        frame["source"] = ["legacy", "legacy", "ctp", "ctp", "ctp"]
        aggregated = _aggregate_session(frame, "rb", 5)
        assert len(aggregated) == 1
        assert aggregated["source"].tolist() == ["ctp"]

    def test_bucket_with_tick_propagates_tick_source(self) -> None:
        """桶内含 tick 末根 → 派生桶 source=tick（读端映射 provisional）。"""
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 09:05")
        frame = _bars_frame(_live_bars("rb", timestamps))
        frame["source"] = ["tq", "tq", "tq", "tq", "tick"]
        aggregated = _aggregate_session(frame, "rb", 5)
        assert len(aggregated) == 1
        assert aggregated["source"].tolist() == ["tick"]

    def test_mixed_ctp_tq_with_tick_still_dropped(self) -> None:
        """tick 不改变 mixed ctp/tq 规则：跨源桶仍整桶剔除留 gap。"""
        timestamps = _minute_range("2026-11-10 09:00", "2026-11-10 09:05")
        frame = _bars_frame(_live_bars("rb", timestamps))
        frame["source"] = ["ctp", "tq", "tq", "tq", "tick"]
        aggregated = _aggregate_session(frame, "rb", 5)
        assert aggregated.empty
