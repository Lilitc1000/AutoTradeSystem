"""derived_consistency：交易日窗口最后桶检查、numeric/lineage 分离与 dirty 下界。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from futures_trading.processes import derived_consistency as dc
from futures_trading.processes.derived_bucket_consistency import entries_consistency_issues

from ._derived_consistency_frames import (
    TRADING_DAY,
    bucket_derived_frame,
    bucket_loaders,
    bucket_one_minute_frame,
    derived_frame,
    loader_for,
    one_minute_frame,
)


class TestEntryDays:
    """dirty entry late_ts → 交易日/一致性检查日与 --replace-start 下界。"""

    def test_entry_days_uses_late_ts_trading_day(self) -> None:
        entries = [
            # 11-05 21:15 夜盘归属 11-06 交易日
            {"symbol": "rb", "late_ts": "2026-11-05T21:15:00"},
            {"symbol": "rb", "late_ts": "bad-value"},
        ]
        assert dc.entry_days(entries) == [TRADING_DAY]

    def test_entry_days_does_not_add_today_without_entry(self) -> None:
        """12-10 dirty、today=12-11：只查 12-10，不误查尚无 1m 的 12-11。"""
        entries = [{"symbol": "rb", "late_ts": "2026-12-10T14:55:00"}]
        assert dc.entry_days(entries) == [date(2026, 12, 10)]

    def test_entry_days_checks_today_when_entry_is_today(self) -> None:
        entries = [{"symbol": "rb", "late_ts": "2026-12-11T14:55:00"}]
        assert dc.entry_days(entries) == [date(2026, 12, 11)]

    def test_entry_days_empty_without_valid_entry(self) -> None:
        assert dc.entry_days([]) == []
        assert dc.entry_days([{"symbol": "rb", "late_ts": "bad-value"}]) == []

    def test_dirty_start_day_early_morning_covers_previous_night(self) -> None:
        """凌晨迟到必须从交易日窗口起点（前一夜盘）开始重建，否则漏夜盘桶。"""
        entries = [{"symbol": "au", "late_ts": "2026-11-06T00:30:00"}]
        assert dc.dirty_start_days(entries)["au"] == date(2026, 11, 5)


class TestConsistency:
    """只比较指定日最后桶：价格容差 0.01、volume 精确收敛。"""

    def test_matching_last_bucket_passes(self) -> None:
        loader = loader_for(one_minute_frame(), derived_frame())
        assert dc.consistency_issues(["rb"], TRADING_DAY, loader=loader) == []
        assert dc.consistency_ok(["rb"], TRADING_DAY, loader=loader)

    def test_price_difference_over_tolerance_fails(self) -> None:
        loader = loader_for(one_minute_frame(), derived_frame(close=3505.02))
        problems = dc.consistency_issues(["rb"], TRADING_DAY, loader=loader)
        assert any("5m 最后桶 14:55 close 不一致" in problem for problem in problems)
        assert not dc.consistency_ok(["rb"], TRADING_DAY, loader=loader)

    def test_price_difference_within_tolerance_passes(self) -> None:
        loader = loader_for(one_minute_frame(), derived_frame(close=3505.01))
        assert dc.consistency_issues(["rb"], TRADING_DAY, loader=loader) == []

    def test_volume_difference_fails(self) -> None:
        loader = loader_for(one_minute_frame(), derived_frame(volume=51.0))
        problems = dc.consistency_issues(["rb"], TRADING_DAY, loader=loader)
        assert any("volume 不一致" in problem for problem in problems)

    def test_empty_or_no_today_rows_are_skipped(self) -> None:
        stale = derived_frame(day=date(2026, 11, 5))
        loader = loader_for(one_minute_frame(), stale)
        assert dc.consistency_issues(["rb"], TRADING_DAY, loader=loader) == []

        empty_loader = loader_for(pd.DataFrame(), derived_frame())
        assert dc.consistency_issues(["rb"], TRADING_DAY, loader=empty_loader) == []

    def test_derived_today_row_without_matching_1m_bucket_fails(self) -> None:
        one = one_minute_frame().assign(
            ts=pd.to_datetime(
                [
                    datetime.combine(TRADING_DAY, datetime.min.time()).replace(hour=9, minute=minute)
                    for minute in range(5)
                ]
            )
        )
        loader = loader_for(one, derived_frame())
        problems = dc.consistency_issues(["rb"], TRADING_DAY, loader=loader)
        assert any("无对应 1m 数据" in problem for problem in problems)

    def test_legacy_series_vs_concrete_contract_is_lineage_not_numeric(self) -> None:
        """12-07/09 AP：1m (apl8, NULL, legacy) vs 派生 (ap701, ap701, tq)。"""
        day = date(2026, 12, 7)
        start = datetime(2026, 12, 7, 14, 55)
        one = pd.DataFrame(
            {
                "ts": pd.to_datetime([start + timedelta(minutes=i) for i in range(5)]),
                "open": [100.0] * 5,
                "high": [101.0] * 5,
                "low": [99.0] * 5,
                "close": [100.5] * 5,
                "volume": [10.0] * 5,
                "series": ["apl8"] * 5,
                "contract": ["apl8"] * 5,
                "source": ["legacy"] * 5,
            }
        )
        derived = pd.DataFrame(
            {
                "ts": pd.to_datetime([start]),
                "open": [100.0],
                "high": [101.0],
                "low": [99.0],
                "close": [100.5],
                "volume": [50.0],
                "series": ["ap701"],
                "contract": ["ap701"],
                "source": ["tq"],
            }
        )
        loader = loader_for(one, derived)

        report = dc.consistency_report(["AP"], day, loader=loader)

        assert report.numeric == ()
        assert len(report.lineage) == 1
        assert "血缘不一致" in report.lineage[0].message
        assert dc.consistency_issues(["AP"], day, loader=loader) == []
        assert dc.consistency_ok(["AP"], day, loader=loader)

    def test_same_lineage_missing_last_minute_is_numeric(self) -> None:
        """12-10 同血缘末根缺失：numeric FAIL，不能当 lineage 放过。"""
        day = date(2026, 12, 10)
        start = datetime(2026, 12, 10, 14, 55)
        one = pd.DataFrame(
            {
                "ts": pd.to_datetime([start + timedelta(minutes=i) for i in range(4)]),
                "open": [100.0] * 4,
                "high": [101.0] * 4,
                "low": [99.0] * 4,
                "close": [100.5] * 4,
                "volume": [10.0] * 4,
                "series": ["ap705"] * 4,
                "contract": ["ap705"] * 4,
                "source": ["tq"] * 4,
            }
        )
        derived = pd.DataFrame(
            {
                "ts": pd.to_datetime([start]),
                "open": [100.0],
                "high": [101.0],
                "low": [99.0],
                "close": [100.5],
                "volume": [50.0],
                "series": ["ap705"],
                "contract": ["ap705"],
                "source": ["tq"],
            }
        )
        report = dc.consistency_report(["AP"], day, loader=loader_for(one, derived))

        assert report.lineage == ()
        assert any("桶内 1m 不完整" in issue.message for issue in report.numeric)
        assert not dc.consistency_ok(["AP"], day, loader=loader_for(one, derived))

    def test_night_bucket_uses_trading_day_window(self) -> None:
        """au 02:30 前夜盘：按交易日窗口检查，缺 23:59 必须 numeric。"""
        day = date(2026, 12, 10)  # 交易日窗口 = 12-09 21:00 ~ 12-10 15:00
        start = datetime(2026, 12, 9, 21, 0)
        stamps = [start + timedelta(minutes=i) for i in range(179)]
        one = pd.DataFrame(
            {
                "ts": pd.to_datetime(stamps),
                "open": [100.0] * len(stamps),
                "high": [101.0] * len(stamps),
                "low": [99.0] * len(stamps),
                "close": [100.5] * len(stamps),
                "volume": [1.0] * len(stamps),
                "series": ["au2602"] * len(stamps),
                "contract": ["au2602"] * len(stamps),
                "source": ["tq"] * len(stamps),
            }
        )
        derived = pd.DataFrame(
            {
                # 4h 左标签 20:00（桶覆盖 21:00 起夜盘）
                "ts": pd.to_datetime([datetime(2026, 12, 9, 20, 0)]),
                "open": [100.0],
                "high": [101.0],
                "low": [99.0],
                "close": [100.5],
                "volume": [180.0],
                "series": ["au2602"],
                "contract": ["au2602"],
                "source": ["tq"],
            }
        )

        def loader(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return one
            if interval == "4h":
                return derived
            return None

        report = dc.consistency_report(["au"], day, loader=loader)

        assert any("桶内 1m 不完整" in issue.message for issue in report.numeric)

    def test_treasury_1515_last_bucket_is_checked(self) -> None:
        """TS/TF/TL 15:15 收盘：最后 15m 桶 15:00–15:15，缺 15:14 必须 numeric。"""
        day = date(2026, 12, 10)
        start = datetime(2026, 12, 10, 15, 0)
        stamps = [start + timedelta(minutes=i) for i in range(14)]
        one = pd.DataFrame(
            {
                "ts": pd.to_datetime(stamps),
                "open": [100.0] * len(stamps),
                "high": [101.0] * len(stamps),
                "low": [99.0] * len(stamps),
                "close": [100.5] * len(stamps),
                "volume": [1.0] * len(stamps),
                "series": ["ts2603"] * len(stamps),
                "contract": ["ts2603"] * len(stamps),
                "source": ["tq"] * len(stamps),
            }
        )
        derived = pd.DataFrame(
            {
                "ts": pd.to_datetime([start]),
                "open": [100.0],
                "high": [101.0],
                "low": [99.0],
                "close": [100.5],
                "volume": [15.0],
                "series": ["ts2603"],
                "contract": ["ts2603"],
                "source": ["tq"],
            }
        )

        def loader(_symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "1m":
                return one
            if interval == "15m":
                return derived
            return None

        report = dc.consistency_report(["TS"], day, loader=loader)

        assert any("桶内 1m 不完整" in issue.message for issue in report.numeric)

    def test_loader_exception_is_fail_closed(self) -> None:
        def boom(_symbol: str, _interval: str) -> pd.DataFrame | None:
            raise OSError("坏文件")

        problems = dc.consistency_issues(["rb"], TRADING_DAY, loader=boom)
        assert any("一致性检查异常" in problem for problem in problems)
        assert not dc.consistency_ok(["rb"], TRADING_DAY, loader=boom)

    def test_no_source_symbol_is_skipped(self) -> None:
        assert dc.consistency_issues(["WH"], TRADING_DAY, loader=lambda *_a: None) == []


class TestIncompleteLastMinute:
    """修复前置门禁：整桶 1m 不完整时 deferred，不 build。"""

    @staticmethod
    def _entry(late_interval: str, late_ts: str) -> dict[str, str]:
        return {"symbol": "rb", "late_interval": late_interval, "late_ts": late_ts}

    @staticmethod
    def _minute_loader(missing: set[datetime] | frozenset[datetime] = frozenset()):
        """按请求范围构造每分钟 1m（可剔除指定分钟），模拟区间读取。"""

        def load(_symbol: str, _interval: str, start: datetime, end: datetime):
            stamps = []
            cursor = start
            while cursor < end:
                if cursor not in missing:
                    stamps.append(cursor)
                cursor += timedelta(minutes=1)
            return pd.DataFrame({"ts": pd.to_datetime(stamps)})

        return load

    def test_four_hour_bucket_start_outside_session_missing_root_defers(self) -> None:
        """4h 最后桶起点 12:00 不在任何 session，缺 14:59 仍必须 deferred。"""
        problem = dc.incomplete_last_minute(
            "rb",
            [self._entry("4h", "2026-11-06T12:00:00")],
            range_loader=self._minute_loader({datetime(2026, 11, 6, 14, 59)}),
        )

        assert problem is not None
        assert "4h 桶 11-06 12:00" in problem
        assert "14:59" in problem

    def test_middle_minute_missing_defers_even_if_last_minute_exists(self) -> None:
        """桶内中间分钟缺根也要 deferred：末根在不能掩盖整桶不完整。"""
        problem = dc.incomplete_last_minute(
            "rb",
            [self._entry("60m", "2026-11-05T10:00:00")],
            range_loader=self._minute_loader({datetime(2026, 11, 5, 10, 30)}),
        )

        assert problem is not None
        assert "60m 桶 11-05 10:00" in problem
        assert "10:30" in problem

    def test_last_minute_missing_defers(self) -> None:
        problem = dc.incomplete_last_minute(
            "rb",
            [self._entry("5m", "2026-11-06T14:55:00")],
            range_loader=self._minute_loader({datetime(2026, 11, 6, 14, 59)}),
        )

        assert problem is not None
        assert "14:59" in problem

    def test_night_session_four_hour_bucket_missing_last_minute_defers(self) -> None:
        """夜盘 4h 桶起点 20:00 不在 session，缺 22:59 也必须 deferred。"""
        problem = dc.incomplete_last_minute(
            "rb",
            [self._entry("4h", "2026-11-05T20:00:00")],
            range_loader=self._minute_loader({datetime(2026, 11, 5, 22, 59)}),
        )

        assert problem is not None
        assert "4h 桶 11-05 20:00" in problem
        assert "22:59" in problem

    def test_cross_midnight_four_hour_bucket_missing_last_minute_defers(self) -> None:
        """凌晨 00:00 桶按 02:30 夜盘收盘校验（au 夜盘跨午夜）。"""
        problem = dc.incomplete_last_minute(
            "au",
            [
                {
                    "symbol": "au",
                    "late_interval": "4h",
                    "late_ts": "2026-11-06T00:00:00",
                }
            ],
            range_loader=self._minute_loader({datetime(2026, 11, 6, 2, 29)}),
        )

        assert problem is not None
        assert "4h 桶 11-06 00:00" in problem
        assert "02:29" in problem

    def test_treasury_1515_bucket_missing_last_minute_defers(self) -> None:
        """国债 15:15 收盘：最后桶 expected 必须覆盖到 15:14。"""
        problem = dc.incomplete_last_minute(
            "T",
            [self._entry("60m", "2026-11-06T15:00:00")],
            range_loader=self._minute_loader({datetime(2026, 11, 6, 15, 14)}),
        )

        assert problem is not None
        assert "15:14" in problem

    def test_complete_day_allows_build(self) -> None:
        assert (
            dc.incomplete_last_minute(
                "rb",
                [self._entry("4h", "2026-11-06T12:00:00")],
                range_loader=self._minute_loader(),
            )
            is None
        )

    def test_missing_minute_filled_allows_build(self) -> None:
        """补齐缺失分钟后下一轮恢复 build（dirty 保留到通过）。"""
        missing = {datetime(2026, 11, 6, 14, 59)}
        loader = self._minute_loader(missing)
        entries = [self._entry("4h", "2026-11-06T12:00:00")]

        assert dc.incomplete_last_minute("rb", entries, range_loader=loader) is not None
        missing.clear()
        assert dc.incomplete_last_minute("rb", entries, range_loader=loader) is None

    def test_unfinalized_bucket_is_not_blocked(self) -> None:
        """未定稿桶 build 不会产出，不能因此永久 deferred。"""
        assert (
            dc.incomplete_last_minute(
                "rb",
                [self._entry("60m", "2026-11-06T14:00:00")],
                range_loader=self._minute_loader({datetime(2026, 11, 6, 14, 59)}),
                now=datetime(2026, 11, 6, 14, 30),
            )
            is None
        )

    def test_no_entry_uses_latest_bar(self) -> None:
        def latest(_symbol: str, _interval: str):
            return datetime(2026, 11, 6, 14, 59)

        assert (
            dc.incomplete_last_minute(
                "rb",
                (),
                latest_loader=latest,
                range_loader=self._minute_loader(),
            )
            is None
        )

    def test_no_1m_data_is_incomplete_not_rebuilt(self) -> None:
        problem = dc.incomplete_last_minute(
            "rb",
            (),
            latest_loader=lambda _symbol, _interval: None,
        )
        assert problem is not None
        assert "无数据" in problem

    def test_unknown_symbol_is_not_blocked(self) -> None:
        def range_loader(*_args: object):
            raise AssertionError("未知品种无 session 时不应读取 1m")

        assert (
            dc.incomplete_last_minute(
                "zz",
                [self._entry("4h", "2026-11-06T12:00:00")],
                range_loader=range_loader,
            )
            is None
        )

    def test_no_source_symbol_is_not_blocked(self) -> None:
        """NO_SOURCE 品种没有 1m，不能永久 deferred（一致性白名单会清 dirty）。"""

        def range_loader(*_args: object):
            raise AssertionError("NO_SOURCE 品种不应读取 1m")

        assert (
            dc.incomplete_last_minute(
                "jr",
                [{"symbol": "jr", "late_interval": "1m", "late_ts": "2026-11-06T14:55:00"}],
                range_loader=range_loader,
            )
            is None
        )


class TestEntriesConsistencyIssues:
    """repair_worker 前置校验：受影响桶（非最后桶）也要逐字段比较。"""

    @staticmethod
    def _issues(one: pd.DataFrame, derived: pd.DataFrame, *, now: datetime | None = None) -> list[str]:
        loader, range_loader = bucket_loaders(one, derived)
        return entries_consistency_issues(
            "rb",
            [{"symbol": "rb", "late_interval": "1m", "late_ts": "2026-11-06T10:14:00"}],
            loader=loader,
            range_loader=range_loader,
            now=now or datetime(2026, 11, 6, 15, 30),
        )

    def test_non_last_bucket_mismatch_is_not_masked_by_last_bucket(self) -> None:
        one = bucket_one_minute_frame()
        derived = bucket_derived_frame(one)
        mask = (derived["interval"] == "5m") & (derived["ts"] == pd.Timestamp("2026-11-06 10:10"))
        derived.loc[mask, "close"] = derived.loc[mask, "close"] + 5.0
        loader, _ = bucket_loaders(one, derived)

        assert any("5m 桶 11-06 10:10 close 不一致" in issue for issue in self._issues(one, derived))
        # 只查最后桶的旧检查会通过：新校验不能被它替代。
        assert dc.consistency_issues(["rb"], TRADING_DAY, loader=loader) == []

    def test_consistent_buckets_pass(self) -> None:
        one = bucket_one_minute_frame()
        derived = bucket_derived_frame(one)
        assert set(derived["source"]) == {"tq"}  # 值相同且来源非 tick 才允许清 dirty
        assert self._issues(one, derived) == []

    def test_unfinalized_bucket_is_reported_not_cleared(self) -> None:
        """未定稿桶（60m/4h）不能被当作一致而清 dirty。"""
        one = bucket_one_minute_frame()
        issues = self._issues(one, bucket_derived_frame(one), now=datetime(2026, 11, 6, 10, 30))
        assert any("未定稿" in issue for issue in issues)
        assert any("60m" in issue or "4h" in issue for issue in issues)

    def test_missing_minute_is_reported(self) -> None:
        one = bucket_one_minute_frame()
        one = one[one["ts"] != pd.Timestamp("2026-11-06 10:14")]
        assert any("10:14" in issue for issue in self._issues(one, bucket_derived_frame(one)))

    def test_missing_derived_row_or_column_is_reported(self) -> None:
        one = bucket_one_minute_frame()
        derived = bucket_derived_frame(one)
        missing_row = derived[~((derived["interval"] == "5m") & (derived["ts"] == pd.Timestamp("2026-11-06 10:10")))]
        assert any("5m 桶 11-06 10:10 派生行缺失" in issue for issue in self._issues(one, missing_row))
        assert any("派生行缺 open 列" in issue for issue in self._issues(one, derived.drop(columns=["open"])))

    def test_values_equal_but_source_not_final_needs_rebuild(self) -> None:
        one = bucket_one_minute_frame()
        derived = bucket_derived_frame(one)
        for mutated, expected in (
            (derived.assign(source="tick"), "source=tick"),
            (derived.drop(columns=["source"]), "缺 source 列"),
        ):
            assert any(expected in issue and "需重建" in issue for issue in self._issues(one, mutated))

    def test_nan_1m_value_is_not_consistent(self) -> None:
        one = bucket_one_minute_frame()
        one.loc[one["ts"] == pd.Timestamp("2026-11-06 10:14"), "close"] = float("nan")
        assert any("NaN" in issue for issue in self._issues(one, bucket_derived_frame(one)))

    def test_uncheckable_targets_are_not_consistent(self) -> None:
        for symbol, late_ts, moment in (
            ("zz", "2026-11-06T10:14:00", datetime(2026, 11, 6, 15, 30)),
            ("rb", "2026-11-07T10:14:00", datetime(2026, 11, 7, 15, 30)),
        ):
            entries = [{"symbol": symbol, "late_interval": "1m", "late_ts": late_ts}]
            issues = entries_consistency_issues(
                symbol, entries, loader=lambda *_a: None, range_loader=lambda *_a: None, now=moment
            )
            assert issues

    def test_derived_loader_is_cached_per_symbol_interval(self) -> None:
        one = bucket_one_minute_frame()
        loader, range_loader = bucket_loaders(one, bucket_derived_frame(one))

        def counting(symbol: str, interval: str) -> pd.DataFrame | None:
            calls.append((symbol, interval))
            return loader(symbol, interval)

        calls: list[tuple[str, str]] = []
        entries = [
            {"symbol": "rb", "late_interval": "1m", "late_ts": ts}
            for ts in ("2026-11-06T10:14:00", "2026-11-06T10:34:00")
        ]
        issues = entries_consistency_issues(
            "rb", entries, loader=counting, range_loader=range_loader, now=datetime(2026, 11, 6, 15, 30)
        )
        assert issues == [] and len(calls) == len(set(calls))

    def test_str_allowed_intervals_is_rejected(self) -> None:
        """误传 str 会被拆成字符并 fail-open，入口必须显式 TypeError。"""
        one = bucket_one_minute_frame()
        loader, range_loader = bucket_loaders(one, bucket_derived_frame(one))
        with pytest.raises(TypeError, match="allowed_intervals"):
            entries_consistency_issues(
                "rb",
                [{"symbol": "rb", "late_interval": "1m", "late_ts": "2026-11-06T10:14:00"}],
                loader=loader,
                range_loader=range_loader,
                now=datetime(2026, 11, 6, 15, 30),
                allowed_intervals="5m",
            )

    def test_str_allowed_intervals_is_rejected_before_no_source_shortcut(self) -> None:
        """入口检查在 NO_SOURCE 早退之前，避免误传被静默接受。"""
        with pytest.raises(TypeError, match="allowed_intervals"):
            entries_consistency_issues("jr", [], allowed_intervals="5m")
