"""verify_data 校验测试：OHLC 缺列/NaN（F-93）+ 未来日期（F-90）+ L7 层覆盖
+ 数据质量例外（精确匹配/过期/格式错误 fail-closed）。
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from scripts.data import verify_data
from scripts.data.verify_data import (
    ExceptionEntry,
    Issue,
    Report,
    _check_future,
    _check_jumps,
    _check_ohlc,
    _load_roll_jump_days,
    classify_issues,
    load_exceptions,
)

# 无 ExHq/tqsdk 数据源、长期停更的品种（与 instrument_registry.NO_SOURCE_SYMBOLS 同源）
NO_SOURCE_SYMBOLS = ("JR", "LR", "PM", "RI", "WH")


def _rows() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts": pd.to_datetime(["2026-10-22 09:00", "2026-10-22 09:01"]),
            "open": [3000.0, 3002.0],
            "high": [3005.0, 3006.0],
            "low": [2995.0, 3000.0],
            "close": [3002.0, 3004.0],
            "volume": [100.0, 120.0],
        }
    )


def test_in_session_distinguishes_cffex_0930_from_commodity_0900() -> None:
    """CFFEX 09:30 开盘：09:15 不算盘中，09:30 算；商品仍按 09:00。"""
    assert not verify_data._in_session(pd.Timestamp("2026-10-22 09:15"), "IF")
    assert verify_data._in_session(pd.Timestamp("2026-10-22 09:15"), "rb")
    # 集合竞价 09:25 不在可交易盘中（CFFEX_SESSIONS 从 09:30 起）
    assert not verify_data._in_session(pd.Timestamp("2026-10-22 09:25"), "IF")
    assert verify_data._in_session(pd.Timestamp("2026-10-22 09:30"), "IF")
    assert verify_data._in_session(pd.Timestamp("2026-10-22 15:15"), "T")
    assert not verify_data._in_session(pd.Timestamp("2026-10-22 15:15"), "rb")


def test_normal_rows_produce_no_issue() -> None:
    rep = Report()
    _check_ohlc(rep, "rb", "1m", _rows())
    assert rep.issues == []


def test_missing_column_is_reported_not_raised() -> None:
    rep = Report()
    _check_ohlc(rep, "rb", "1m", _rows().drop(columns=["volume"]))
    assert any("缺列" in m and "volume" in m for m in rep.issues)


def test_nan_values_are_reported() -> None:
    df = _rows()
    df.loc[1, "high"] = float("nan")
    rep = Report()
    _check_ohlc(rep, "rb", "1m", df)
    assert any("NaN/None" in m for m in rep.issues)


def test_all_null_high_low_is_reported_without_type_error() -> None:
    df = _rows()
    # object dtype + None：旧实现会比较 object 列触发 TypeError
    df["high"] = pd.Series([None, None], dtype=object)
    df["low"] = pd.Series([None, None], dtype=object)
    rep = Report()
    _check_ohlc(rep, "rb", "1m", df)
    assert any("high/low 全为 null" in m for m in rep.issues)


def _verify_with_frame(monkeypatch: pytest.MonkeyPatch, df: pd.DataFrame) -> Report:
    """只跑 1m 周期，load_bars_df 返回被测坏帧（不做文件 IO）。"""
    monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"1m": 1})
    monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: df)
    rep = Report()
    verify_data.verify_symbol("rb", rep, "2026-10-22", check_cross=False)
    return rep


def test_verify_symbol_missing_close_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rep = _verify_with_frame(monkeypatch, _rows().drop(columns=["close"]))
    assert any("缺列" in m and "close" in m for m in rep.issues)


def test_verify_symbol_missing_ts_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rep = _verify_with_frame(monkeypatch, _rows().drop(columns=["ts"]))
    assert any("缺列 ts" in m for m in rep.issues)


def test_verify_symbol_all_null_close_object_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    df = _rows()
    df["close"] = pd.Series([None, None], dtype=object)
    rep = _verify_with_frame(monkeypatch, df)
    assert any("NaN/None" in m for m in rep.issues)


def test_verify_symbol_string_ts_dtype_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Q-15：ts 被写成字符串时必须在 verify 源头报出，而非只靠下游 to_datetime。"""
    df = _rows()
    df["ts"] = df["ts"].astype(str)
    rep = _verify_with_frame(monkeypatch, df)
    assert any(issue.kind == verify_data.KIND_TS_DTYPE for issue in rep.records)
    assert any("ts 列不是时间类型" in m for m in rep.issues)


class TestFutureDates:
    def test_future_day_bar_is_reported(self) -> None:
        """F-90：ts.date() > today 的 bar 必须报未来日期。"""
        df = _rows()
        df.loc[1, "ts"] = pd.Timestamp("2026-11-09 00:00")
        rep = Report()

        _check_future(rep, "rb", "day", df, "2026-11-08")

        assert any("未来日期" in m and "2026-11-09" in m for m in rep.issues)

    def test_target_day_itself_is_not_future(self) -> None:
        rep = Report()
        _check_future(rep, "rb", "day", _rows(), "2026-10-22")
        assert rep.issues == []

    def test_verify_symbol_reports_future_bar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        df = _rows()
        df.loc[1, "ts"] = pd.Timestamp("2026-11-09 09:00")
        rep = _verify_with_frame(monkeypatch, df)
        # 主层消息同样带层名前缀，便于与 bars_l7 区分
        assert any("bars/1m/rb" in m and "未来日期" in m for m in rep.issues)

    def test_future_only_ignores_other_issues(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """--future-only 只查未来日期：缺列等噪音不参与门禁。"""
        df = _rows().drop(columns=["volume"])
        df.loc[1, "ts"] = pd.Timestamp("2026-11-09 09:00")
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"1m": 1})
        monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: df)
        rep = Report()

        verify_data.verify_future_symbol("rb", rep, "2026-11-08")

        assert len(rep.issues) == 1
        assert "未来日期" in rep.issues[0]


class TestTodayCoverage:
    """今日覆盖只认“today 日盘”bar：周六凌晨夜盘/盘中不能造成假失败。"""

    @staticmethod
    def _verify(
        monkeypatch: pytest.MonkeyPatch,
        df: pd.DataFrame,
        today: str,
        *,
        as_of: datetime | None = None,
    ) -> Report:
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"1m": 1})
        monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: df)
        rep = Report()
        verify_data.verify_symbol("rb", rep, today, check_cross=False, as_of=as_of)
        return rep

    @staticmethod
    def _intraday_rows(day: str) -> pd.DataFrame:
        """只有今日早盘 09:00 / 11:29 两根（盘中未到收盘的正常形态）。"""
        df = _rows()
        df.loc[0, "ts"] = pd.Timestamp(f"{day} 09:00")
        df.loc[1, "ts"] = pd.Timestamp(f"{day} 11:29")
        return df

    def test_saturday_dawn_night_bars_do_not_trigger_missing_close(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """周五夜盘跨零点归自然日周六；周六 16:30 校验时不得报“未覆盖收盘”。"""
        df = _rows()
        df.loc[0, "ts"] = pd.Timestamp("2026-11-06 21:00")
        df.loc[1, "ts"] = pd.Timestamp("2026-11-07 02:29")
        rep = self._verify(monkeypatch, df, "2026-11-07", as_of=datetime(2026, 11, 7, 16, 30))
        assert not any("未覆盖收盘" in m for m in rep.issues)

    def test_missing_day_session_close_is_still_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """交易日只有早盘、没到 14:55：收盘后仍须报未覆盖收盘。"""
        monkeypatch.setattr(verify_data, "is_trading_day", lambda _day: True)
        rep = self._verify(monkeypatch, _rows(), "2026-10-22", as_of=datetime(2026, 10, 22, 16, 30))
        assert any("未覆盖收盘" in m for m in rep.issues)

    def test_intraday_1130_skips_today_coverage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """盘中 11:29（未到 16:30 收盘）不报“未覆盖收盘”，不计 issue。"""
        monkeypatch.setattr(verify_data, "is_trading_day", lambda _day: True)
        rep = self._verify(
            monkeypatch,
            self._intraday_rows("2026-11-09"),
            "2026-11-09",
            as_of=datetime(2026, 11, 9, 11, 30),
        )
        assert not any("未覆盖收盘" in m for m in rep.issues)

    def test_after_close_1630_reports_missing_close(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """16:30 maintenance 时刻仍检查当日完整收盘：早盘数据必须报未覆盖。"""
        monkeypatch.setattr(verify_data, "is_trading_day", lambda _day: True)
        rep = self._verify(
            monkeypatch,
            self._intraday_rows("2026-11-09"),
            "2026-11-09",
            as_of=datetime(2026, 11, 9, 16, 30),
        )
        assert any("未覆盖收盘" in m for m in rep.issues)

    def test_non_trading_day_skips_today_coverage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """非交易日（周末/节假日）没有“今日日盘”，即使收盘后也整体跳过。"""
        monkeypatch.setattr(verify_data, "is_trading_day", lambda _day: False)
        rep = self._verify(monkeypatch, _rows(), "2026-10-22", as_of=datetime(2026, 10, 22, 16, 30))
        assert not any("未覆盖收盘" in m for m in rep.issues)

    @staticmethod
    def _verify_day(
        monkeypatch: pytest.MonkeyPatch,
        df: pd.DataFrame,
        today: str,
        *,
        as_of: datetime,
        trading_day: bool = True,
        symbol: str = "rb",
    ) -> Report:
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440})
        monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: df)
        monkeypatch.setattr(verify_data, "is_trading_day", lambda _day: trading_day)
        rep = Report()
        verify_data.verify_symbol(symbol, rep, today, check_cross=False, as_of=as_of)
        return rep

    def test_missing_target_day_bar_is_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """交易日收盘后 day 缺目标日 = 未补，必须报 incomplete_close（不能假绿）。"""
        rep = self._verify_day(monkeypatch, _rows(), "2026-11-09", as_of=datetime(2026, 11, 9, 16, 30))
        assert any("目标日 2026-11-09 无日线 bar" in m for m in rep.issues)
        assert [record.kind for record in rep.records] == [verify_data.KIND_INCOMPLETE_CLOSE]

    def test_present_target_day_bar_is_not_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        df = _rows()
        df.loc[0, "ts"] = pd.Timestamp("2026-11-09 00:00")
        df.loc[1, "ts"] = pd.Timestamp("2026-11-08 00:00")
        rep = self._verify_day(monkeypatch, df, "2026-11-09", as_of=datetime(2026, 11, 9, 16, 30))
        assert not any("无日线 bar" in m for m in rep.issues)

    def test_non_trading_day_missing_day_bar_is_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        rep = self._verify_day(
            monkeypatch,
            _rows(),
            "2026-10-24",
            as_of=datetime(2026, 10, 24, 16, 30),
            trading_day=False,
        )
        assert not any("无日线 bar" in m for m in rep.issues)

    def test_intraday_missing_day_bar_is_skipped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """盘中（未到收盘）day 可能尚未落盘，不报缺失。"""
        rep = self._verify_day(monkeypatch, _rows(), "2026-11-09", as_of=datetime(2026, 11, 9, 11, 30))
        assert not any("无日线 bar" in m for m in rep.issues)

    def test_l7_missing_day_bar_is_not_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """L7 日线滞后不代表主层数据失败（维护只保证次主连 1m）。"""
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440})
        monkeypatch.setattr(verify_data, "_load_layer_df", lambda *_a, **_k: _rows())
        monkeypatch.setattr(verify_data, "is_trading_day", lambda _day: True)
        rep = Report()

        verify_data.verify_symbol(
            "rb",
            rep,
            "2026-11-09",
            check_cross=False,
            layer=verify_data.LAYER_L7,
            as_of=datetime(2026, 11, 9, 16, 30),
        )

        assert not any("无日线 bar" in m for m in rep.issues)

    def test_no_source_list_is_shared_constant(self) -> None:
        """NO_SOURCE 必须是 fetch_exhq/backfill/verify_data 共用的同一对象。"""
        from scripts.data import backfill, fetch_exhq

        assert frozenset(NO_SOURCE_SYMBOLS) == verify_data.NO_SOURCE
        assert verify_data.NO_SOURCE is fetch_exhq.NO_SOURCE is backfill.NO_SOURCE

    @pytest.mark.parametrize("symbol", NO_SOURCE_SYMBOLS)
    def test_no_source_missing_target_day_is_not_reported(self, monkeypatch: pytest.MonkeyPatch, symbol: str) -> None:
        """无源品种长期停更：day 目标日缺失不计维护失败（JR/LR/PM/RI/WH）。"""
        rep = self._verify_day(
            monkeypatch,
            _rows(),
            "2026-11-09",
            as_of=datetime(2026, 11, 9, 16, 30),
            symbol=symbol,
        )
        assert not any("无日线 bar" in m for m in rep.issues)

    def test_non_no_source_missing_target_day_is_still_reported(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """跳过范围仅限 5 个无源品种，其他品种 day 缺失仍报。"""
        rep = self._verify_day(
            monkeypatch,
            _rows(),
            "2026-11-09",
            as_of=datetime(2026, 11, 9, 16, 30),
            symbol="cu",
        )
        assert any("目标日 2026-11-09 无日线 bar" in m for m in rep.issues)

    @pytest.mark.parametrize("symbol", NO_SOURCE_SYMBOLS)
    def test_no_source_future_bar_is_still_reported(self, monkeypatch: pytest.MonkeyPatch, symbol: str) -> None:
        """无源品种只跳过 day 覆盖：未来日期等真实问题仍检查。"""
        df = _rows()
        df.loc[1, "ts"] = pd.Timestamp("2026-11-10 00:00")
        rep = self._verify_day(
            monkeypatch,
            df,
            "2026-11-09",
            as_of=datetime(2026, 11, 9, 16, 30),
            symbol=symbol,
        )
        assert any("未来日期" in m for m in rep.issues)

    @pytest.mark.parametrize("symbol", NO_SOURCE_SYMBOLS)
    def test_no_source_bad_file_is_still_reported(self, monkeypatch: pytest.MonkeyPatch, symbol: str) -> None:
        """无源品种的坏文件（缺列）仍报，不被 day 覆盖豁免连带跳过。"""
        rep = self._verify_day(
            monkeypatch,
            _rows().drop(columns=["volume"]),
            "2026-11-09",
            as_of=datetime(2026, 11, 9, 16, 30),
            symbol=symbol,
        )
        assert any("缺列" in m and "volume" in m for m in rep.issues)
        assert not any("无日线 bar" in m for m in rep.issues)

    @pytest.mark.parametrize(
        ("as_of", "trading_day"),
        [
            (datetime(2026, 11, 9, 11, 30), True),
            (datetime(2026, 11, 9, 16, 30), False),
        ],
        ids=["intraday", "non_trading_day"],
    )
    def test_no_source_intraday_and_non_trading_day_still_skip(
        self,
        monkeypatch: pytest.MonkeyPatch,
        as_of: datetime,
        trading_day: bool,
    ) -> None:
        """盘中/非交易日行为不变：无源与非无源品种都不做今日覆盖检查。"""
        rep = self._verify_day(
            monkeypatch,
            _rows(),
            "2026-11-09",
            as_of=as_of,
            trading_day=trading_day,
            symbol="JR",
        )
        assert not any("无日线 bar" in m for m in rep.issues)

    def test_main_no_source_day_gap_exits_zero(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """模拟 maintenance 补缺后：仅 5 个无源品种缺 day 时不得 exit 1。"""
        exceptions = tmp_path / "exceptions.json"
        exceptions.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(verify_data, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440})
        monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: _rows())
        monkeypatch.setattr(verify_data, "is_trading_day", lambda _day: True)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "verify_data.py",
                "--symbols",
                ",".join(NO_SOURCE_SYMBOLS),
                "--as-of",
                "2026-11-09T16:30",
                "--exceptions",
                str(exceptions),
            ],
        )

        assert verify_data.main() == 0
        out = capsys.readouterr().out
        assert "NO_SOURCE 品种跳过 day 覆盖检查" in out
        assert "无日线 bar" not in out

    @staticmethod
    def _run_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, as_of: str) -> int:
        exceptions = tmp_path / "exceptions.json"
        exceptions.write_text("[]", encoding="utf-8")
        df = TestTodayCoverage._intraday_rows("2026-11-09")
        monkeypatch.setattr(verify_data, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"1m": 1})
        monkeypatch.setattr(verify_data, "is_trading_day", lambda _day: True)
        monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: df)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "verify_data.py",
                "--symbols",
                "rb",
                "--as-of",
                as_of,
                "--exceptions",
                str(exceptions),
            ],
        )
        return verify_data.main()

    def test_main_intraday_exits_zero_and_prints_info(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """CLI --as-of 盘中：exit 0，仅 info 提示跳过，不计 issue。"""
        assert self._run_main(monkeypatch, tmp_path, "2026-11-09T11:30") == 0
        out = capsys.readouterr().out
        assert "跳过今日覆盖收盘检查" in out
        assert "未覆盖收盘" not in out

    def test_main_after_close_reports_missing_close(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """CLI --as-of 16:30：仍报未覆盖收盘并 exit 1（maintenance 门禁不回归）。"""
        assert self._run_main(monkeypatch, tmp_path, "2026-11-09T16:30") == 1
        out = capsys.readouterr().out
        assert "未覆盖收盘" in out


class TestJumpTimeSpan:
    """非 1m 周期的相邻 bar 跨休市/换月时不得按跳变误报（fu 4h 假阳性）。"""

    @staticmethod
    def _frame(ts: list[str], closes: list[float]) -> pd.DataFrame:
        return pd.DataFrame({"ts": pd.to_datetime(ts), "close": closes})

    def test_4h_cross_break_negative_jump_is_skipped(self) -> None:
        """12:00→20:00 跨日盘/夜盘休市，累计 -21% 属聚合正常形态，不报。"""
        df = self._frame(["2026-10-20 12:00", "2026-10-20 20:00"], [100.0, 79.0])
        rep = Report()

        verify_data._check_jumps(rep, "fu", "4h", df)

        assert rep.issues == []

    def test_4h_same_session_jump_is_still_reported(self) -> None:
        """同一交易时段内相邻 4h（08:00→12:00）真实 -21% 跳变仍必须报。"""
        df = self._frame(["2026-10-20 08:00", "2026-10-20 12:00"], [100.0, 79.0])
        rep = Report()

        verify_data._check_jumps(rep, "fu", "4h", df)

        assert len(rep.issues) == 1
        assert "价格跳变 >20% 1 处" in rep.issues[0]
        assert rep.records[0].kind == verify_data.KIND_JUMP

    def test_1m_jump_across_gap_is_still_reported(self) -> None:
        """1m 不做时间跨度豁免（真实数据缺失断档需暴露）。"""
        df = self._frame(["2026-11-06 14:59", "2026-11-09 09:00"], [100.0, 79.0])
        rep = Report()

        verify_data._check_jumps(rep, "rb", "1m", df)

        assert len(rep.issues) == 1
        assert "价格跳变 >20% 1 处" in rep.issues[0]

    def test_contract_roll_gap_on_verified_roll_day_is_skipped(self) -> None:
        df = pd.DataFrame(
            {
                "ts": pd.to_datetime(["2026-12-24 14:59", "2026-12-25 09:00"]),
                "close": [3769.5, 2485.0],
                "contract": ["ec2701", "ec2703"],
            }
        )
        rep = Report()
        _check_jumps(rep, "ec", "1m", df, roll_days=frozenset({date(2026, 12, 25)}))
        assert rep.issues == []

    def test_same_contract_extreme_jump_still_reported_with_roll_days(self) -> None:
        df = pd.DataFrame(
            {
                "ts": pd.to_datetime(["2024-01-02 14:59", "2024-01-03 09:00"]),
                "close": [1924.8, 2353.9],
                "contract": ["ecl8", "ecl8"],
            }
        )
        rep = Report()
        _check_jumps(rep, "ec", "1m", df, roll_days=frozenset({date(2024, 1, 3)}))
        assert len(rep.issues) == 1
        assert "价格跳变 >20% 1 处" in rep.issues[0]

    def test_contract_change_outside_roll_day_still_reported(self) -> None:
        df = pd.DataFrame(
            {
                "ts": pd.to_datetime(["2024-11-14 14:59", "2024-11-15 09:00"]),
                "close": [4936.0, 5943.0],
                "contract": ["RS411", "RS507"],
            }
        )
        rep = Report()
        _check_jumps(rep, "RS", "1m", df, roll_days=frozenset({date(2024, 11, 7), date(2024, 11, 8)}))
        assert len(rep.issues) == 1
        assert "价格跳变 >20% 1 处" in rep.issues[0]

    def test_load_roll_jump_days_includes_event_and_next_trading_day(self, tmp_path: Path) -> None:
        path = tmp_path / "roll.json"
        path.write_text(json.dumps({"ec": [{"ts": "2026-11-10T09:00:00"}]}), encoding="utf-8")
        days = _load_roll_jump_days(path)
        assert days["ec"] == frozenset({date(2026, 11, 10), date(2026, 11, 11)})

    def test_load_roll_jump_days_missing_file_is_empty(self, tmp_path: Path) -> None:
        assert _load_roll_jump_days(tmp_path / "missing.json") == {}


class TestL7JumpSkip:
    """L7 是次主力连续：换约跳空是预期形态，整层跳过跳变检查。

    同一个 >20% 跳变在主层必须报、在 L7 不报；L7 的间隔/OHLC 等检查不受影响。
    """

    @staticmethod
    def _jump_frame() -> pd.DataFrame:
        """同一交易时段内 5 根 1m：间隔 2 分钟（报 gap）+ close 100→79（报 jump）。"""
        return pd.DataFrame(
            {
                "ts": pd.to_datetime([f"2026-10-22 09:0{m}" for m in range(0, 10, 2)]),
                "open": [100.0, 100.0, 100.0, 100.0, 79.0],
                "high": [101.0, 101.0, 101.0, 101.0, 80.0],
                "low": [99.0, 99.0, 99.0, 99.0, 78.0],
                "close": [100.0, 100.0, 100.0, 100.0, 79.0],
                "volume": [10.0] * 5,
            }
        )

    def test_bars_layer_reports_jump(self, monkeypatch: pytest.MonkeyPatch) -> None:
        df = self._jump_frame()
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"1m": 1})
        monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: df)
        monkeypatch.setattr(verify_data, "is_trading_day", lambda _day: False)
        rep = Report()

        verify_data.verify_symbol("rb", rep, TODAY, check_cross=False, layer=verify_data.LAYER_BARS)

        assert any("bars/1m/rb: 价格跳变 >20% 1 处" in m for m in rep.issues)
        assert verify_data.KIND_JUMP in {record.kind for record in rep.records}

    def test_l7_layer_skips_jump_but_keeps_other_checks(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        df = self._jump_frame()
        df.loc[0, "high"] = 90.0  # high<low：L7 的 OHLC 检查不能被跳变豁免连带跳过
        _write_layer(tmp_path, verify_data.LAYER_L7, "1m", df)
        monkeypatch.setattr(verify_data, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"1m": 1})
        monkeypatch.setattr(verify_data, "is_trading_day", lambda _day: False)
        rep = Report()

        verify_data.verify_symbol("rb", rep, TODAY, check_cross=False, layer=verify_data.LAYER_L7)

        assert not any("价格跳变" in m for m in rep.issues)
        assert verify_data.KIND_JUMP not in {record.kind for record in rep.records}
        assert any("bars_l7/1m/rb: 间隔异常" in m for m in rep.issues)
        assert any("OHLC 异常[high<low]" in m for m in rep.issues)


TODAY = "2026-10-22"


def _write_layer(root: Path, layer: str, interval: str, df: pd.DataFrame) -> None:
    """在临时 DATA_ROOT 写一个层的 parquet（测试不触碰真实 data/）。"""
    path = root / layer / interval / "rb.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)


def _future_rows() -> pd.DataFrame:
    df = _rows()
    df.loc[1, "ts"] = pd.Timestamp("2026-10-23 09:00")
    return df


class TestL7Layer:
    """F-90 补漏：--future-only 与全量校验都必须覆盖 data/bars_l7。"""

    def test_future_only_reports_l7_day_and_1m_future_rows(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _write_layer(tmp_path, verify_data.LAYER_L7, "day", _future_rows())
        _write_layer(tmp_path, verify_data.LAYER_L7, "1m", _future_rows())
        monkeypatch.setattr(verify_data, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440, "1m": 1})
        rep = Report()

        verify_data.verify_future_symbol("rb", rep, TODAY, verify_data.LAYER_L7)

        assert len(rep.issues) == 2
        assert any("bars_l7/day/rb" in m and "未来日期" in m for m in rep.issues)
        assert any("bars_l7/1m/rb" in m and "未来日期" in m for m in rep.issues)

    def test_normal_l7_is_not_reported(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _write_layer(tmp_path, verify_data.LAYER_L7, "day", _rows())
        _write_layer(tmp_path, verify_data.LAYER_L7, "1m", _rows())
        monkeypatch.setattr(verify_data, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440, "1m": 1})
        rep = Report()

        verify_data.verify_future_symbol("rb", rep, TODAY, verify_data.LAYER_L7)

        assert rep.issues == []
        assert rep.checked == 2

    def test_missing_l7_files_are_skipped_without_no_data_issue(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """L7 目录/文件缺失时只跳过，不报“无数据”（NO_SOURCE 品种不误报）。"""
        monkeypatch.setattr(verify_data, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440, "1m": 1})
        rep = Report()

        verify_data.verify_future_symbol("rb", rep, TODAY, verify_data.LAYER_L7)

        assert rep.issues == []

    def test_full_verify_reports_l7_future_row(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _write_layer(tmp_path, verify_data.LAYER_L7, "day", _future_rows())
        monkeypatch.setattr(verify_data, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440})
        monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: None)
        rep = Report()

        verify_data.verify_symbol("rb", rep, TODAY, False, verify_data.LAYER_L7)

        assert any("bars_l7/day/rb" in m and "未来日期" in m for m in rep.issues)

    def test_full_verify_l7_missing_files_is_not_no_data(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setattr(verify_data, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440, "1m": 1})
        monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: None)
        rep = Report()

        verify_data.verify_symbol("rb", rep, TODAY, False, verify_data.LAYER_L7)

        assert rep.issues == []

    def test_main_future_only_covers_l7(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _write_layer(tmp_path, verify_data.LAYER_L7, "day", _future_rows())
        exceptions = tmp_path / "exceptions.json"
        exceptions.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(verify_data, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440})
        monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: None)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "verify_data.py",
                "--symbols",
                "rb",
                "--today",
                TODAY,
                "--future-only",
                "--exceptions",
                str(exceptions),
            ],
        )

        assert verify_data.main() == 1
        assert "bars_l7/day/rb: 未来日期" in capsys.readouterr().out

    def test_main_future_only_clean_layers_returns_zero(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """主层正常 + L7 正常时不误报，退出码 0（主层结果不回归）。"""
        _write_layer(tmp_path, verify_data.LAYER_L7, "day", _rows())
        exceptions = tmp_path / "exceptions.json"
        exceptions.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(verify_data, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440})
        monkeypatch.setattr(verify_data, "load_bars_df", lambda *_a, **_k: _rows())
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "verify_data.py",
                "--symbols",
                "rb",
                "--today",
                TODAY,
                "--future-only",
                "--exceptions",
                str(exceptions),
            ],
        )

        assert verify_data.main() == 0
        assert "无未来日期" in capsys.readouterr().out


class TestDataQualityExceptions:
    """例外配置：空列表仍失败、精确命中只豁免一项、过期/格式错误 fail-closed。"""

    @staticmethod
    def _entry(**overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "layer": "bars",
            "symbol": "bb",
            "interval": "1m",
            "kind": "jump",
            "reason": "TDX 源换月跳变（已归档）",
            "source": "tdx",
            "evidence": "docs/agents/backend.md#数据管道",
            "created_at": "2026-01-01",
            "expires_at": "2099-12-31",
            "owner": "backend",
        }
        base.update(overrides)
        return base

    @staticmethod
    def _issue(**overrides: object) -> Issue:
        base: dict[str, object] = {
            "layer": "bars",
            "symbol": "bb",
            "interval": "1m",
            "kind": "jump",
            "date": "2026-10-24",
        }
        base.update(overrides)
        symbol = str(base["symbol"])
        return Issue(
            layer=str(base["layer"]),
            symbol=symbol,
            interval=str(base["interval"]),
            kind=str(base["kind"]),
            message=str(
                base.get(
                    "message",
                    f"bars/{base['interval']}/{symbol}: 价格跳变 >20% 8 处（换约/异常？）",
                )
            ),
            date=str(base["date"]),
        )

    @staticmethod
    def _write(tmp_path: Path, payload: object) -> Path:
        path = tmp_path / "data_quality_exceptions.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    @staticmethod
    def _fake_verify(issues: list[Issue]):
        def fake(
            _symbol: str,
            rep: Report,
            _today: str,
            _check_cross: bool,
            layer: str = verify_data.LAYER_BARS,
            **_: object,
        ) -> None:
            if layer != verify_data.LAYER_BARS:
                return
            for issue in issues:
                rep.add(
                    issue.message,
                    layer=issue.layer,
                    symbol=issue.symbol,
                    interval=issue.interval,
                    kind=issue.kind,
                    date=issue.date,
                )

        return fake

    @staticmethod
    def _run_main(
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        *,
        entries: object,
        issues: list[Issue],
        extra_args: tuple[str, ...] = (),
    ) -> int:
        path = TestDataQualityExceptions._write(tmp_path, entries)
        monkeypatch.setattr(verify_data, "verify_symbol", TestDataQualityExceptions._fake_verify(issues))
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "verify_data.py",
                "--symbols",
                "rb",
                "--today",
                TODAY,
                "--exceptions",
                str(path),
                *extra_args,
            ],
        )
        return verify_data.main()

    def test_empty_exceptions_with_31_issues_exits_1(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        issues = [self._issue(symbol=f"s{i:02d}") for i in range(31)]

        assert self._run_main(monkeypatch, tmp_path, entries=[], issues=issues) == 1

        out = capsys.readouterr().out
        assert "问题 31 条：新问题 31 条，已知豁免 0 条" in out

    def test_single_exact_entry_whitelists_only_matching_issue(self, tmp_path: Path) -> None:
        bb_jump = self._issue()
        fb_ohlc = self._issue(
            symbol="fb",
            interval="day",
            kind=verify_data.KIND_OHLC_HIGH_OPEN_CLOSE,
            message="bars/day/fb: OHLC 异常[high<max(o,c)] 42 根",
        )
        entries, errors = self._load(tmp_path, [self._entry()])
        assert errors == []

        verdict = classify_issues([bb_jump, fb_ohlc], entries, today=date(2026, 11, 9))

        assert [issue.symbol for issue, _ in verdict.known] == ["bb"]
        assert [issue.symbol for issue, _ in verdict.new_issues] == ["fb"]

    def test_wrong_match_does_not_whitelist(self, tmp_path: Path) -> None:
        entries, errors = self._load(tmp_path, [self._entry(match="不存在的错误文本")])
        assert errors == []

        verdict = classify_issues([self._issue()], entries, today=date(2026, 11, 9))

        assert verdict.known == []
        assert len(verdict.new_issues) == 1

    def test_date_narrowing_whitelists_one_day_only(self, tmp_path: Path) -> None:
        entries, errors = self._load(tmp_path, [self._entry(date="2026-10-24")])
        assert errors == []

        verdict = classify_issues(
            [self._issue(date="2026-10-24"), self._issue(date="2026-10-25")],
            entries,
            today=date(2026, 11, 9),
        )

        assert len(verdict.known) == 1
        assert [issue.date for issue, _ in verdict.new_issues] == ["2026-10-25"]

    def test_layer_mismatch_does_not_whitelist(self, tmp_path: Path) -> None:
        entries, errors = self._load(tmp_path, [self._entry(layer="bars")])
        assert errors == []

        verdict = classify_issues([self._issue(layer=verify_data.LAYER_L7)], entries, today=date(2026, 11, 9))

        assert verdict.known == []
        assert len(verdict.new_issues) == 1

    def test_expired_entry_still_fails_and_is_reported(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        entries = [self._entry(expires_at="2026-01-02")]

        assert self._run_main(monkeypatch, tmp_path, entries=entries, issues=[self._issue()]) == 1

        out = capsys.readouterr().out
        assert "新问题 1 条，已知豁免 0 条" in out
        assert "豁免已于 2026-01-02 过期" in out

    def test_active_entry_makes_main_pass(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        entries = [self._entry()]

        assert self._run_main(monkeypatch, tmp_path, entries=entries, issues=[self._issue()]) == 0

        out = capsys.readouterr().out
        assert "已知豁免 1 条" in out
        assert "全部通过" in out

    def test_aggregation_source_is_accepted_and_whitelists(self, tmp_path: Path) -> None:
        """aggregation 是合法 source（4h 聚合假阳性），且仍按精确条件生效。"""
        entry = self._entry(
            symbol="fu",
            interval="4h",
            source="aggregation",
            date="2026-10-20",
            match="价格跳变 >20% 1 处",
        )
        entries, errors = self._load(tmp_path, [entry])
        assert errors == []
        assert entries[0].source == "aggregation"

        issue = self._issue(
            symbol="fu",
            interval="4h",
            date="2026-10-20",
            message="bars/4h/fu: 价格跳变 >20% 1 处（换约/异常？）",
        )
        verdict = classify_issues([issue], entries, today=date(2026, 11, 9))

        assert verdict.new_issues == []
        assert len(verdict.known) == 1

    @pytest.mark.parametrize(
        "case",
        [
            "top_level_not_list",
            "missing_fields",
            "wildcard_symbol",
            "wildcard_interval",
            "unknown_kind",
            "unknown_source",
            "bad_date",
            "expires_before_created",
            "unknown_field",
            "wildcard_match",
            "duplicate_entry",
        ],
    )
    def test_invalid_config_fails_closed(
        self,
        case: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """任何格式错误都不得静默忽略：即使数据无问题也必须 exit 1。"""
        payload = {
            "top_level_not_list": {"not": "a list"},
            "missing_fields": [{"layer": "bars"}],
            "wildcard_symbol": [self._entry(symbol="*")],
            "wildcard_interval": [self._entry(interval="*")],
            "unknown_kind": [self._entry(kind="not_a_kind")],
            "unknown_source": [self._entry(source="unknown")],
            "bad_date": [self._entry(expires_at="2099/12/31")],
            "expires_before_created": [self._entry(expires_at="2025-12-31", created_at="2026-01-01")],
            "unknown_field": [self._entry(unexpected="field")],
            "wildcard_match": [self._entry(match="价格跳变*")],
            "duplicate_entry": [self._entry(), self._entry()],
        }[case]
        assert self._run_main(monkeypatch, tmp_path, entries=payload, issues=[]) == 1

        err = capsys.readouterr().err
        assert "例外配置无效" in err

    @staticmethod
    def _load(tmp_path: Path, payload: object) -> tuple[list[ExceptionEntry], list[str]]:
        return load_exceptions(TestDataQualityExceptions._write(tmp_path, payload))


class TestRepoAllowlist:
    """真实 allowlist 回归：条目精确、命中已确认项、不误豁免未确认项。"""

    @staticmethod
    def _entries() -> list[ExceptionEntry]:
        entries, errors = load_exceptions(verify_data.EXCEPTIONS_PATH)
        assert errors == []
        return entries

    @staticmethod
    def _issue(entry: ExceptionEntry, message: str) -> Issue:
        return Issue(
            layer=entry.layer,
            symbol=entry.symbol,
            interval=entry.interval,
            kind=entry.kind,
            message=message,
            date=entry.date,
        )

    @staticmethod
    def _message(entry: ExceptionEntry) -> str:
        """按真实 verify_data 输出格式还原 message（match 必须是其子串）。"""
        prefix = f"{entry.layer}/{entry.interval}/{entry.symbol}"
        if entry.kind == verify_data.KIND_JUMP:
            return f"{prefix}: {entry.match}（换约/异常？）"
        label = {
            verify_data.KIND_OHLC_HIGH_OPEN_CLOSE: "high<max(o,c)",
            verify_data.KIND_OHLC_LOW_OPEN_CLOSE: "low>min(o,c)",
        }[entry.kind]
        return f"{prefix}: OHLC 异常[{label}] {entry.match}"

    def test_repo_allowlist_entries_are_exact_and_unique(self) -> None:
        entries = self._entries()

        # 2026-12-25：换月-aware 跳变规则后，CJ/SA/lh/si、jd 2025-06-11 及 ec 12-25 由规则跳过；
        # 仅保留历史 OHLC 5 条 + RS/bb 数据缺失/断档 2 条 + ec 同合约旧 L8 3 跳 1 条 +
        # jd 2024-04-11 旧 L8 同标签跳空 1 条 = 9 条
        assert len(entries) == 9
        keys = [(e.layer, e.symbol, e.interval, e.kind, e.date, e.match) for e in entries]
        assert len(keys) == len(set(keys))
        assert all(e.date and e.match for e in entries)
        assert {e.source for e in entries} <= verify_data.SOURCES
        # 4h 聚合假阳性（fu 2026-10-20）已不再命中，aggregation 条目应清空
        assert [e for e in entries if e.source == "aggregation"] == []

    def test_repo_allowlist_hits_each_listed_issue(self) -> None:
        entries = self._entries()
        issues = [self._issue(entry, self._message(entry)) for entry in entries]

        verdict = classify_issues(issues, entries, today=date(2026, 11, 9))

        assert verdict.new_issues == []
        assert len(verdict.known) == len(entries)

    def test_repo_allowlist_does_not_whitelist_unresolved_issues(self) -> None:
        """未知问题仍失败：未确认品种、错误日期、错误数量都不得被现有条目命中。"""
        entries = self._entries()
        unresolved_messages = [
            ("bars", "ag", "15m", "jump", "2026-02-05", "价格跳变 >20% 1 处"),
            ("bars", "ag", "30m", "jump", "2026-02-05", "价格跳变 >20% 1 处"),
            ("bars", "sc", "4h", "jump", "2026-03-02", "价格跳变 >20% 1 处"),
            # 已确认条目的反例：数量/日期不精确时必须失败（禁止通配）
            ("bars", "bb", "1m", "jump", "2025-05-20", "价格跳变 >20% 2 处"),
            ("bars", "ec", "1m", "jump", "2025-01-15", "价格跳变 >20% 10 处"),
            ("bars", "RS", "1m", "jump", "2024-11-14", "价格跳变 >20% 1 处"),
            ("bars", "fu", "4h", "jump", "2026-10-20", "价格跳变 >20% 2 处"),
        ]
        issues = [
            Issue(
                layer=layer,
                symbol=symbol,
                interval=interval,
                kind=kind,
                message=f"{layer}/{interval}/{symbol}: {text}（换约/异常？）",
                date=day,
            )
            for layer, symbol, interval, kind, day, text in unresolved_messages
        ]

        verdict = classify_issues(issues, entries, today=date(2026, 11, 9))

        assert verdict.known == []
        assert len(verdict.new_issues) == len(issues)

    def test_repo_allowlist_expiry_stops_whitelisting(self) -> None:
        from dataclasses import replace

        entries = self._entries()
        target = entries[0]
        expired = [replace(target, expires_at="2026-01-01")]
        issue = self._issue(target, self._message(target))

        verdict = classify_issues([issue], expired, today=date(2026, 11, 9))

        assert verdict.known == []
        assert len(verdict.new_issues) == 1
        assert verdict.new_issues[0][1] == expired


class TestHistoricalDayCoverage:
    """Q-12：历史某交易日 5m/1m 有数据但主层 day 整日缺失，必须报 day_coverage。"""

    @staticmethod
    def _day(days: list[str]) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "ts": pd.to_datetime([f"{d} 00:00" for d in days]),
                "open": [100.0] * len(days),
                "high": [101.0] * len(days),
                "low": [99.0] * len(days),
                "close": [100.5] * len(days),
                "volume": [10.0] * len(days),
            }
        )

    @staticmethod
    def _minute(days: list[str]) -> pd.DataFrame:
        return pd.DataFrame({"ts": pd.to_datetime([f"{d} 09:00" for d in days])})

    def test_missing_historical_day_with_minute_data_is_reported(self) -> None:
        rep = Report()
        verify_data._check_day_coverage(
            rep,
            "rb",
            "day",
            self._day(["2026-11-11", "2026-11-13"]),
            self._minute(["2026-11-11", "2026-11-12", "2026-11-13"]),
            "2026-11-13",
            layer=verify_data.LAYER_BARS,
        )
        assert len(rep.records) == 1
        assert rep.records[0].kind == verify_data.KIND_DAY_COVERAGE
        assert rep.records[0].date == "2026-11-12"
        assert "2026-11-12" in rep.records[0].message

    def test_missing_today_is_left_to_close_coverage_check(self) -> None:
        rep = Report()
        verify_data._check_day_coverage(
            rep,
            "rb",
            "day",
            self._day(["2026-11-11"]),
            self._minute(["2026-11-11", "2026-11-12"]),
            "2026-11-12",
            layer=verify_data.LAYER_BARS,
        )
        assert rep.issues == []

    def test_complete_day_coverage_passes(self) -> None:
        rep = Report()
        verify_data._check_day_coverage(
            rep,
            "rb",
            "day",
            self._day(["2026-11-11", "2026-11-12", "2026-11-13"]),
            self._minute(["2026-11-11", "2026-11-12", "2026-11-13"]),
            "2026-11-13",
            layer=verify_data.LAYER_BARS,
        )
        assert rep.issues == []

    def test_l7_and_no_source_are_skipped(self) -> None:
        rep = Report()
        kwargs = dict(
            iv="day",
            day_df=self._day(["2026-11-11"]),
            minute_df=self._minute(["2026-11-11", "2026-11-12"]),
            today="2026-11-13",
            layer=verify_data.LAYER_BARS,
        )
        verify_data._check_day_coverage(rep, "rb", **{**kwargs, "layer": verify_data.LAYER_L7})
        verify_data._check_day_coverage(rep, "JR", **kwargs)
        assert rep.issues == []

    def test_verify_symbol_raises_historical_day_gap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        day = self._day(["2026-11-11", "2026-11-13"])
        minute = self._minute(["2026-11-11", "2026-11-12", "2026-11-13"])

        def fake_load(_layer: str, _symbol: str, interval: str) -> pd.DataFrame | None:
            if interval == "day":
                return day
            if interval == "5m":
                return minute
            return None

        monkeypatch.setattr(verify_data, "INTERVAL_MIN", {"day": 1440})
        monkeypatch.setattr(verify_data, "_load_layer_df", fake_load)
        rep = Report()
        verify_data.verify_symbol(
            "rb",
            rep,
            "2026-11-13",
            check_cross=False,
            as_of=datetime(2026, 11, 13, 17, 0),
        )
        assert any(issue.kind == verify_data.KIND_DAY_COVERAGE for issue in rep.records)
        assert any(issue.date == "2026-11-12" for issue in rep.records)
