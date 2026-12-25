"""TDX 导入 contract 规范化测试（F-105）+ 凌晨时间归一（F-91）。

真实合约小写、L7/L8 保留 L 标识；TDX 交易日日期下的凌晨 bar 必须移回自然日。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from futures_trading.common.instrument import is_contract_of
from scripts.data import import_tdx


def _write_lc1(path: Path, moment: datetime, price: float, volume: int) -> None:
    """写入单根 .lc1（32 字节定长，与通达信本地导出格式一致）。"""
    arr = np.zeros(1, dtype=import_tdx.LC1_DTYPE)
    arr[0] = (
        (moment.year - 2004) * 2048 + moment.month * 100 + moment.day,
        moment.hour * 60 + moment.minute,
        price,
        price,
        price,
        price,
        0.0,
        volume,
        0,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    arr.tofile(path)


@pytest.fixture
def tdx_src(tmp_path: Path) -> Path:
    """SHFE rb：具体合约 RB2701（大写文件名）+ 连续 RBL8。"""
    _write_lc1(tmp_path / "minline" / "30#RBL8.lc1", datetime(2026, 10, 21, 9, 1), 3000, 100)
    _write_lc1(tmp_path / "minline" / "30#RB2701.lc1", datetime(2026, 10, 22, 9, 1), 3100, 200)
    return tmp_path


@pytest.fixture
def tdx_src_czce(tmp_path: Path) -> Path:
    """CZCE TA：品种代码本身大写，contract 仍按 F-105 统一小写。"""
    _write_lc1(tmp_path / "minline" / "28#TAL8.lc1", datetime(2026, 10, 21, 9, 1), 4800, 100)
    _write_lc1(tmp_path / "minline" / "28#TA2701.lc1", datetime(2026, 10, 22, 9, 1), 4900, 200)
    return tmp_path


class TestBuildSymbolContract:
    def test_specific_contract_uppercase_filename_written_lowercase(self, tdx_src: Path) -> None:
        df = import_tdx.build_symbol(tdx_src, "rb", "1m", "rb")

        assert df is not None
        contracts = set(df["contract"])
        assert "rb2701" in contracts
        assert "RB2701" not in contracts
        assert set(df["source"]) == {"tdx"}
        # series=contract：每行价格来源即其合约/连续码
        assert set(df["series"]) == contracts

    def test_continuous_contract_lowercased_but_keeps_l_marker(self, tdx_src: Path) -> None:
        df = import_tdx.build_symbol(tdx_src, "rb", "1m", "rb")

        assert df is not None
        contracts = set(df["contract"])
        assert "rbl8" in contracts
        assert "RBL8" not in contracts
        # 连续码只是可识别标签，绝不能被当成可交易真实合约
        assert not is_contract_of("rb", "rbl8")

    def test_czce_uppercase_symbol_contract_still_lowercase(self, tdx_src_czce: Path) -> None:
        df = import_tdx.build_symbol(tdx_src_czce, "TA", "1m", "TA")

        assert df is not None
        assert {"ta2701", "tal8"} <= set(df["contract"])
        assert is_contract_of("TA", "ta2701")
        assert not is_contract_of("TA", "tal8")
        assert set(df["source"]) == {"tdx"}


class TestMergeFillOnlySource:
    """CTP-B：新 TDX 行标 source=tdx，既有旧行不得被改写来源。"""

    def test_merge_fill_only_preserves_existing_rows_without_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
        new = pd.DataFrame({"ts": [pd.Timestamp("2026-11-10 09:00")], "source": ["tdx"]})
        existing = pd.DataFrame({"ts": [pd.Timestamp("2026-11-07 09:00")]})
        monkeypatch.setattr(import_tdx, "load_bars_df", lambda *_args, **_kwargs: existing)

        combined, n_new, n_added = import_tdx.merge_fill_only(new, "rb", "1m")

        by_ts = combined.set_index("ts")
        assert by_ts.loc[pd.Timestamp("2026-11-10 09:00"), "source"] == "tdx"
        # 旧行无 source → 保持缺失，读取时 normalize_bar_source 归为 legacy
        assert pd.isna(by_ts.loc[pd.Timestamp("2026-11-07 09:00"), "source"])
        assert (n_new, n_added) == (1, 1)


class TestCollectCandidatesContract:
    def test_candidate_contract_column_normalized(self, tdx_src: Path) -> None:
        """day 锚定路径也走 collect_candidates，contract 列同样必须小写。"""
        candidates = import_tdx.collect_candidates(tdx_src, "rb", "1m")

        assert set(candidates) == {"RBL8", "RB2701"}  # 内部候选键保留文件名形态
        for name, df in candidates.items():
            assert set(df["contract"]) == {name.lower()}


class TestNormalizeTdxTime:
    """F-91：TDX 交易日日期 → 自然时间。

    TDX 分钟戳是 END（先减 1 分钟）；21:00+ 夜盘移回前一交易日；凌晨
    （00:00~07:59）移回实际自然日——周一交易日的凌晨来自周五夜盘跨零点。
    """

    @staticmethod
    def _frame(rows: list[tuple[datetime, float]]) -> pd.DataFrame:
        return pd.DataFrame({"ts": [r[0] for r in rows], "close": [r[1] for r in rows]})

    def test_monday_dawn_moves_back_to_saturday(self) -> None:
        """11-09 00:30（TDX 交易日日期）→ 11-07 00:29（自然日）。"""
        df = self._frame(
            [
                (datetime(2026, 11, 6, 9, 1), 3000),
                (datetime(2026, 11, 9, 0, 30), 3100),
            ]
        )
        calendar = [date(2026, 11, 6), date(2026, 11, 9)]

        out = import_tdx.normalize_tdx_time(df, calendar)

        ts = list(pd.to_datetime(out["ts"]))
        assert pd.Timestamp("2026-11-06 09:00") in ts
        assert pd.Timestamp("2026-11-07 00:29") in ts
        assert pd.Timestamp("2026-11-09 00:29") not in ts

    def test_weekday_dawn_stays_on_same_day(self) -> None:
        """普通交易日的凌晨 bar 已是自然日（周二凌晨仍属周二）。"""
        df = self._frame(
            [
                (datetime(2026, 11, 9, 9, 1), 3000),  # 前一交易日日盘
                (datetime(2026, 11, 10, 1, 0), 3100),  # 交易日 11-10 的凌晨
            ]
        )
        calendar = [date(2026, 11, 9), date(2026, 11, 10)]

        out = import_tdx.normalize_tdx_time(df, calendar)

        ts = list(pd.to_datetime(out["ts"]))
        assert pd.Timestamp("2026-11-10 00:59") in ts

    def test_friday_night_still_moves_to_friday(self) -> None:
        """21:00+ 逻辑不受影响：周一文件的周五夜盘移回周五 21:00。"""
        df = self._frame([(datetime(2026, 11, 9, 21, 30), 3000)])
        calendar = [date(2026, 11, 6), date(2026, 11, 9)]

        out = import_tdx.normalize_tdx_time(df, calendar)

        assert list(pd.to_datetime(out["ts"])) == [pd.Timestamp("2026-11-06 21:29")]

    def test_weekday_night_without_previous_calendar_falls_back_to_previous_workday(
        self,
    ) -> None:
        """calendar 只有目标日时，夜盘按最近工作日兜底回前一自然日。"""
        df = self._frame([(datetime(2026, 11, 10, 21, 30), 3000)])

        out = import_tdx.normalize_tdx_time(df, [date(2026, 11, 10)])

        assert list(pd.to_datetime(out["ts"])) == [pd.Timestamp("2026-11-09 21:29")]

    def test_monday_night_without_previous_calendar_falls_back_to_friday(self) -> None:
        """周一单日序列的夜盘回落到周五 21:29（跨周末兜底）。"""
        df = self._frame([(datetime(2026, 11, 9, 21, 30), 3000)])

        out = import_tdx.normalize_tdx_time(df, [date(2026, 11, 9)])

        assert list(pd.to_datetime(out["ts"])) == [pd.Timestamp("2026-11-06 21:29")]

    def test_monday_dawn_without_previous_calendar_falls_back_to_saturday(self) -> None:
        """单日序列没有前一交易日可参照时，周一凌晨按 d-2（周六）兜底。"""
        df = self._frame([(datetime(2026, 11, 9, 0, 30), 3000)])

        out = import_tdx.normalize_tdx_time(df, [date(2026, 11, 9)])

        assert list(pd.to_datetime(out["ts"])) == [pd.Timestamp("2026-11-07 00:29")]

    def test_night_after_holiday_falls_back_to_last_trading_day(self) -> None:
        """节后首日单日序列：夜盘回退到节前最后交易日（10-08 → 09-30）。"""
        df = self._frame([(datetime(2026, 10, 8, 21, 30), 3000)])

        out = import_tdx.normalize_tdx_time(df, [date(2026, 10, 8)])

        assert list(pd.to_datetime(out["ts"])) == [pd.Timestamp("2026-09-30 21:29")]

    def test_midnight_bar_moves_to_previous_natural_day(self) -> None:
        """交易日 00:00 END → 前一自然日 23:59，不能多推一个交易日。

        2026-11 事故：旧实现先减 1 分钟再判 night，00:00 变成 23:59 后被当成
        夜盘再往前推一天，每天 00:00 bar 被写到前前一日 23:59，目标日保留旧脏行。
        """
        df = self._frame(
            [
                (datetime(2026, 11, 9, 9, 1), 3000),
                (datetime(2026, 11, 10, 0, 0), 3100),
            ]
        )
        calendar = [date(2026, 11, 9), date(2026, 11, 10)]

        out = import_tdx.normalize_tdx_time(df, calendar)

        assert list(pd.to_datetime(out["ts"])) == [
            pd.Timestamp("2026-11-09 09:00"),
            pd.Timestamp("2026-11-09 23:59"),
        ]


def _write_lc1_bars(path: Path, bars: list[tuple[datetime, float, int]]) -> None:
    """把多根 bar 写入同一个 .lc1（与通达信导出格式一致，按传入顺序存储）。"""
    arr = np.zeros(len(bars), dtype=import_tdx.LC1_DTYPE)
    for i, (moment, price, volume) in enumerate(bars):
        arr[i] = (
            (moment.year - 2004) * 2048 + moment.month * 100 + moment.day,
            moment.hour * 60 + moment.minute,
            price,
            price,
            price,
            price,
            0.0,
            volume,
            0,
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    arr.tofile(path)


def _day_frame(rows: list[tuple[date, float, str]]) -> pd.DataFrame:
    """日线锚定输入：(交易日, 收盘, contract)。"""
    return pd.DataFrame(
        {
            "ts": [pd.Timestamp(d) for d, _, _ in rows],
            "close": [c for _, c, _ in rows],
            "contract": [ct for _, _, ct in rows],
        }
    )


class TestBuildSymbolAnchoredTradingDay:
    """F-91 回归：day 锚定必须按归一化前交易日分组，夜盘/凌晨 bar 不能被漏掉。"""

    def test_monday_dawn_group_consumed_by_its_trading_day(self, tmp_path: Path) -> None:
        """周一交易日的凌晨 bar 归到自然日周六 00:29，仍被该交易日消费。"""
        _write_lc1_bars(
            tmp_path / "minline" / "30#RB2701.lc1",
            [
                (datetime(2026, 11, 6, 9, 1), 3000, 10),
                (datetime(2026, 11, 9, 0, 30), 3050, 20),  # 周一交易日 → 自然周六 00:29
                (datetime(2026, 11, 9, 9, 1), 3100, 30),
            ],
        )
        day_df = _day_frame(
            [
                (date(2026, 11, 6), 3000, "rb2701"),
                (date(2026, 11, 9), 3100, "rb2701"),
            ]
        )

        out, stats = import_tdx.build_symbol_anchored(tmp_path, "rb", "rb", day_df)

        assert out is not None
        assert stats["by_contract"] == 2
        ts = pd.to_datetime(out["ts"])
        assert list(ts) == [
            pd.Timestamp("2026-11-06 09:00"),
            pd.Timestamp("2026-11-07 00:29"),
            pd.Timestamp("2026-11-09 09:00"),
        ]
        dawn = out[ts == pd.Timestamp("2026-11-07 00:29")].iloc[0]
        assert dawn["contract"] == "rb2701"
        assert dawn["close"] == 3050
        assert set(out["source"]) == {"tdx"}
        # series 跟随逐行 contract（day 锚定按天选合约）
        assert list(out["series"]) == list(out["contract"])

    def test_night_and_dawn_bars_follow_trading_day_pick_on_roll(self, tmp_path: Path) -> None:
        """换月日：夜盘/凌晨 bar 的 contract 必须与当天锚定 pick 一致。"""
        _write_lc1_bars(
            tmp_path / "minline" / "30#RB2701.lc1",
            [
                (datetime(2026, 11, 6, 9, 1), 3000, 10),
                (datetime(2026, 11, 9, 0, 30), 3050, 20),  # 旧合约的凌晨 bar
            ],
        )
        _write_lc1_bars(
            tmp_path / "minline" / "30#RB2705.lc1",
            [
                (datetime(2026, 11, 6, 9, 1), 3200, 10),
                (datetime(2026, 11, 9, 0, 31), 3140, 20),  # 新合约的凌晨 bar
                (datetime(2026, 11, 9, 9, 1), 3150, 30),
            ],
        )
        day_df = _day_frame(
            [
                (date(2026, 11, 6), 3000, "rb2701"),
                (date(2026, 11, 9), 3150, "rb2705"),
            ]
        )

        out, stats = import_tdx.build_symbol_anchored(tmp_path, "rb", "rb", day_df)

        assert out is not None
        assert stats["by_contract"] == 2
        ts = pd.to_datetime(out["ts"])
        dawn = out[ts == pd.Timestamp("2026-11-07 00:30")].iloc[0]
        assert dawn["contract"] == "rb2705"
        assert dawn["close"] == 3140
        # 旧合约的凌晨 bar 不得混入（换月后归错合约）
        assert not (out["close"] == 3050).any()

    def test_fallback_to_l8_when_day_anchor_price_mismatches(self, tmp_path: Path) -> None:
        """day 锚定价格不匹配时走 fallback，bar 仍完整输出。"""
        _write_lc1_bars(
            tmp_path / "minline" / "30#RB2701.lc1",
            [(datetime(2026, 11, 6, 9, 1), 3000, 10)],
        )
        _write_lc1_bars(
            tmp_path / "minline" / "30#RBL8.lc1",
            [(datetime(2026, 11, 6, 9, 1), 3000, 10)],
        )
        day_df = _day_frame([(date(2026, 11, 6), 9999, "rb2701")])

        out, stats = import_tdx.build_symbol_anchored(tmp_path, "rb", "rb", day_df)

        assert out is not None
        assert stats["fallback"] == 1
        assert list(out["contract"]) == ["rbl8"]

    def test_no_day_anchor_keeps_dates_outside_day_layer(self, tmp_path: Path) -> None:
        """day 层未覆盖的交易日走 no_day_anchor 兜底，不能丢 bar。"""
        _write_lc1_bars(
            tmp_path / "minline" / "30#RBL8.lc1",
            [
                (datetime(2026, 11, 6, 9, 1), 3000, 10),
                (datetime(2026, 11, 10, 9, 1), 3200, 20),  # day 层暂无 11-10
            ],
        )
        day_df = _day_frame([(date(2026, 11, 6), 3000, "rbl8")])

        out, stats = import_tdx.build_symbol_anchored(tmp_path, "rb", "rb", day_df)

        assert out is not None
        assert stats["no_day_anchor"] == 1
        assert pd.Timestamp("2026-11-10 09:00") in set(pd.to_datetime(out["ts"]))
        assert set(out["contract"]) == {"rbl8"}


class TestBuildSymbolAnchoredSeriesSelection:
    """ec ECL7 事故回归：换月分歧日不得选中次主力连续 L7。

    背景：bars/1m/ec 在 2025-02-26、2025-05-13、2026-01-08、2026-03-26 等
    日期整段写成 ECL7（与 day 收盘差 27~36%），而 TDX L8 完整且与
    bars/day/ec 收盘一致。根因是旧选择逻辑允许 L7 凭“价格更接近”或
    “L8 缺该日”胜出。以下用例固定修复后的优先级：L8 > L9 > 真实合约 > L7。
    """

    def test_prefers_l8_over_l7_when_day_contract_points_at_l7(self, tmp_path: Path) -> None:
        """day contract 误写 ECL7 且 L7 价格精确匹配时，仍必须选 L8。"""
        _write_lc1_bars(
            tmp_path / "minline" / "30#ECL8.lc1",
            [(datetime(2026, 1, 8, 9, 1), 1001, 10)],
        )
        _write_lc1_bars(
            tmp_path / "minline" / "30#ECL7.lc1",
            [(datetime(2026, 1, 8, 9, 1), 1000, 20)],
        )
        # day 层 close 与 L7 完全一致（0%），L8 仅差 0.1%，仍在 0.2% 容差内
        day_df = _day_frame([(date(2026, 1, 8), 1000, "ECL7")])

        out, stats = import_tdx.build_symbol_anchored(tmp_path, "ec", "EC", day_df)

        assert out is not None
        assert list(out["contract"]) == ["ecl8"]
        assert set(out["source"]) == {"tdx"}
        assert stats["by_price"] == 1
        assert stats["by_contract"] == 0

    def test_does_not_use_l7_as_fallback_when_price_mismatches(self, tmp_path: Path) -> None:
        """L8 缺该日、L7 存在但收盘与 day 不符时，宁可该日无数据也不选 L7。"""
        _write_lc1_bars(
            tmp_path / "minline" / "30#ECL8.lc1",
            [(datetime(2026, 1, 7, 9, 1), 1000, 10)],
        )
        _write_lc1_bars(
            tmp_path / "minline" / "30#ECL7.lc1",
            [(datetime(2026, 1, 8, 9, 1), 1200, 20)],
        )
        day_df = _day_frame([(date(2026, 1, 8), 1000, "ECL8")])

        out, stats = import_tdx.build_symbol_anchored(tmp_path, "ec", "EC", day_df)

        # 01-07 是 day 层未覆盖日期，会走 no_day_anchor 保留 L8；关键是 01-08
        # 不得用 L7 填充
        assert out is not None
        assert pd.Timestamp("2026-01-08 09:00") not in set(pd.to_datetime(out["ts"]))
        assert stats["unmatched"] == 1
        assert stats["fallback"] == 0

    def test_l9_can_fill_when_l8_missing_and_price_matches(self, tmp_path: Path) -> None:
        """L8 缺该日时，L9 价格匹配可作为兜底（L9 不是次主力）。"""
        _write_lc1_bars(
            tmp_path / "minline" / "30#ECL8.lc1",
            [(datetime(2026, 1, 7, 9, 1), 1000, 10)],
        )
        _write_lc1_bars(
            tmp_path / "minline" / "30#ECL9.lc1",
            [(datetime(2026, 1, 8, 9, 1), 1001, 20)],
        )
        day_df = _day_frame([(date(2026, 1, 8), 1000, "ECL8")])

        out, stats = import_tdx.build_symbol_anchored(tmp_path, "ec", "EC", day_df)

        assert out is not None
        day8 = out[pd.to_datetime(out["ts"]) == pd.Timestamp("2026-01-08 09:00")]
        assert list(day8["contract"]) == ["ecl9"]
        assert stats["by_price"] == 1


class TestMergeFillOnlySourcePrecedence:
    """TDX 离线导入不得覆盖 TQ/CTP 同 ts 行，但可补缺/覆盖 legacy。"""

    def test_protects_tq_ctp_and_replaces_legacy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        existing = pd.DataFrame(
            {
                "ts": pd.to_datetime(["2026-11-09 09:00", "2026-11-10 09:00", "2026-11-11 09:00"]),
                "close": [1.0, 2.0, 3.0],
                "source": ["tq", "ctp", None],
            }
        )
        new = pd.DataFrame(
            {
                "ts": pd.to_datetime(["2026-11-09 09:00", "2026-11-10 09:00", "2026-11-11 09:00"]),
                "close": [9.0, 9.0, 9.0],
                "source": ["tdx", "tdx", "tdx"],
            }
        )
        monkeypatch.setattr(import_tdx, "load_bars_df", lambda *_args, **_kwargs: existing)

        combined, n_new, _n_added = import_tdx.merge_fill_only(new, "rb", "1m")

        by_ts = combined.set_index("ts")
        assert by_ts.loc[pd.Timestamp("2026-11-09 09:00"), "close"] == 1.0
        assert by_ts.loc[pd.Timestamp("2026-11-09 09:00"), "source"] == "tq"
        assert by_ts.loc[pd.Timestamp("2026-11-10 09:00"), "close"] == 2.0
        assert by_ts.loc[pd.Timestamp("2026-11-10 09:00"), "source"] == "ctp"
        assert by_ts.loc[pd.Timestamp("2026-11-11 09:00"), "close"] == 9.0
        assert by_ts.loc[pd.Timestamp("2026-11-11 09:00"), "source"] == "tdx"
        assert n_new == 3
