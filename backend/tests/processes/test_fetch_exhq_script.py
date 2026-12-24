"""fetch_exhq 脚本测试（F-90/F-91）：目标交易日过滤、凌晨归一、未来日期守卫。

不连 ExHq：分页取数用 fixture 替代；只验证 normalize 后的目标日窗口与写入守卫。
"""

from __future__ import annotations

import json
from datetime import date, datetime

import pandas as pd
import pytest

from futures_trading.common.instrument import is_contract_of
from futures_trading.processes import derived_consistency
from futures_trading.trading.infrastructure.market_data import parquet_store
from scripts.data import fetch_exhq

from ._derived_dirty_redis import FakeDirtyRedis as _DirtyRedis


def _bar(day: int, hour: int, minute: int, price: float) -> dict:
    """ExHq 原始 bar（分钟戳为 END 时刻，夜盘日期按 TDX 交易日归属）。"""
    return _bar_ymd(2026, 10, day, hour, minute, price)


def _bar_ymd(year: int, month: int, day: int, hour: int, minute: int, price: float) -> dict:
    return {
        "year": year,
        "month": month,
        "day": day,
        "hour": hour,
        "minute": minute,
        "open": price,
        "high": price + 2,
        "low": price - 2,
        "close": price,
        "trade": 100,
        "position": 1000,
    }


class TestTargetDay:
    def test_minute_keeps_previous_night_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """目标日 10-22：保留 10-21 21:00 起夜盘，排除 10-21 日盘。"""
        bars = [
            _bar(21, 9, 1, 3000),  # 10-21 日盘 —— 应排除
            _bar(22, 21, 1, 3100),  # 10-21 夜盘（TDX 归属 10-22）—— 应保留
            _bar(22, 9, 1, 3200),  # 10-22 日盘 —— 应保留
        ]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(None, "rb", "1m", only_today=True, max_bars=100, target_day="2026-10-22")

        assert df is not None
        ts = list(pd.to_datetime(df["ts"]))
        assert pd.Timestamp("2026-10-21 21:00") in ts
        assert pd.Timestamp("2026-10-22 09:00") in ts
        assert pd.Timestamp("2026-10-21 09:00") not in ts

    def test_day_only_writes_target_day_not_source_max(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """F-90：源含 11-06 与 11-09 占位，目标 11-06 时只写 11-06。"""
        bars = [
            _bar_ymd(2026, 11, 6, 15, 0, 3000),
            _bar_ymd(2026, 11, 9, 15, 0, 3100),  # 周一未开盘的占位日
        ]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(
            None,
            "rb",
            "day",
            only_today=True,
            max_bars=3,
            target_day="2026-11-06",
            today="2026-11-08",
        )

        assert df is not None
        assert list(pd.to_datetime(df["ts"])) == [pd.Timestamp("2026-11-06 00:00")]
        assert set(df["source"]) == {"tdx"}

    def test_day_target_day_missing_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """源只有 11-09 占位而没有目标日 11-06：不得把占位日当目标写入。"""
        bars = [_bar_ymd(2026, 11, 9, 15, 0, 3100)]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(
            None,
            "rb",
            "day",
            only_today=True,
            max_bars=3,
            target_day="2026-11-06",
            today="2026-11-08",
        )

        assert df is None

    def test_minute_excludes_next_trading_day_night(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """目标日 10-22 的窗口不含 10-22 21:00 后夜盘（属 10-23 交易日）。"""
        bars = [
            _bar(21, 21, 1, 3000),  # 交易日 10-21 的夜盘（10-20 晚）—— 应排除
            _bar(22, 21, 1, 3050),  # 交易日 10-22 的夜盘（10-21 晚）—— 应保留
            _bar(22, 9, 1, 3100),  # 10-22 日盘
            _bar(22, 15, 0, 3150),  # 10-22 收盘
            _bar(23, 21, 1, 3200),  # 10-22 夜盘（TDX 归属 10-23）→ 应排除
        ]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(None, "rb", "1m", only_today=True, max_bars=100, target_day="2026-10-22")

        assert df is not None
        ts = list(pd.to_datetime(df["ts"]))
        assert pd.Timestamp("2026-10-20 21:00") not in ts  # 截断首日夜盘不得误归目标日
        assert pd.Timestamp("2026-10-21 21:00") in ts
        assert pd.Timestamp("2026-10-22 14:59") in ts
        assert pd.Timestamp("2026-10-22 21:00") not in ts

    def test_minute_night_with_single_day_calendar(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """源只有目标日数据（calendar 不含前一交易日）：夜盘仍归前一自然日。"""
        bars = [
            _bar(22, 21, 1, 3100),  # 交易日 10-22 的夜盘（10-21 晚）
            _bar(22, 15, 0, 3150),  # 10-22 收盘
        ]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(None, "rb", "1m", only_today=True, max_bars=100, target_day="2026-10-22")

        assert df is not None
        ts = list(pd.to_datetime(df["ts"]))
        assert pd.Timestamp("2026-10-21 21:00") in ts
        assert pd.Timestamp("2026-10-22 14:59") in ts

    def test_future_bars_dropped_before_write(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ts.date() > today 的未来日期 bar 必须过滤（fail-closed 前防线）。"""
        bars = [
            _bar_ymd(2026, 11, 6, 15, 0, 3000),
            _bar_ymd(2026, 11, 9, 15, 0, 3100),
        ]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(
            None,
            "rb",
            "day",
            only_today=True,
            max_bars=3,
            target_day="2026-11-06",
            today="2026-11-08",
        )

        assert df is not None
        assert pd.to_datetime(df["ts"]).max() == pd.Timestamp("2026-11-06")


class TestTradingDayAttribution:
    def test_friday_night_belongs_to_next_monday(self) -> None:
        assert fetch_exhq._trading_day_of(pd.Timestamp("2026-11-06 21:00")) == pd.Timestamp("2026-11-09")

    def test_saturday_dawn_belongs_to_next_monday(self) -> None:
        """F-91：11-09 00:xx 归一为 11-07 后，归属周一交易日。"""
        assert fetch_exhq._trading_day_of(pd.Timestamp("2026-11-07 00:30")) == pd.Timestamp("2026-11-09")

    def test_weekday_dawn_belongs_to_same_day(self) -> None:
        assert fetch_exhq._trading_day_of(pd.Timestamp("2026-11-10 00:30")) == pd.Timestamp("2026-11-10")

    def test_holiday_belongs_to_next_trading_day(self) -> None:
        """节假日不可能有独立交易日：归下一交易日（10-01 → 10-08）。"""
        assert fetch_exhq._trading_day_of(pd.Timestamp("2026-10-01 10:00")) == pd.Timestamp("2026-10-08")


class TestResolveTargetDay:
    def test_after_close_returns_today(self) -> None:
        assert fetch_exhq._resolve_target_day(datetime(2026, 11, 6, 16, 30)) == pd.Timestamp("2026-11-06")

    def test_holiday_returns_last_trading_day(self) -> None:
        assert fetch_exhq._resolve_target_day(datetime(2026, 10, 1, 17, 0)) == pd.Timestamp("2026-09-30")

    def test_weekend_returns_friday(self) -> None:
        assert fetch_exhq._resolve_target_day(datetime(2026, 11, 8, 12, 0)) == pd.Timestamp("2026-11-06")


class TestWriteGuard:
    def test_merge_save_rejects_future_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(fetch_exhq, "_today", lambda *_a, **_k: pd.Timestamp("2026-11-08"))
        df = pd.DataFrame(
            {
                "ts": pd.to_datetime(["2026-11-06", "2026-11-09"]),
                "open": [1.0, 1.0],
                "high": [1.0, 1.0],
                "low": [1.0, 1.0],
                "close": [1.0, 1.0],
                "volume": [1, 1],
                "open_interest": [1, 1],
                "contract": ["rbl8", "rbl8"],
                "symbol": ["rb", "rb"],
                "interval_minutes": [1440, 1440],
            }
        )
        with pytest.raises(ValueError, match="未来日期"):
            fetch_exhq.merge_save(df, "rb", "day", replace=False)


class TestSourceMerge:
    """ExHq 新行显式 source=tdx；合并已有行不得清空既有 source（含 legacy 空值）。"""

    def test_merge_save_preserves_existing_source_and_marks_new_rows_tdx(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(fetch_exhq, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
        monkeypatch.setattr(fetch_exhq, "_today", lambda *_a, **_k: pd.Timestamp("2026-11-08"))
        path = tmp_path / "bars" / "day" / "rb.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(
            {
                "symbol": ["rb", "rb"],
                "interval_minutes": [1440, 1440],
                "ts": pd.to_datetime(["2026-11-04", "2026-11-05"]),
                "open": [3000.0, 3001.0],
                "high": [3010.0, 3011.0],
                "low": [2990.0, 2991.0],
                "close": [3005.0, 3006.0],
                "volume": [10.0, 11.0],
                "open_interest": [100.0, 101.0],
                "series": ["rbl8", "rbl8"],
                "contract": ["rbl8", "rbl8"],
                "source": [None, "tq"],
            }
        ).to_parquet(path, index=False)
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: [_bar_ymd(2026, 11, 6, 15, 0, 3100)])

        df = fetch_exhq.fetch_one(
            None, "rb", "day", only_today=True, max_bars=3, target_day="2026-11-06", today="2026-11-08"
        )
        assert df is not None
        fetch_exhq.merge_save(df, "rb", "day", replace=False)

        out = pd.read_parquet(path).set_index(pd.to_datetime(pd.read_parquet(path)["ts"]))
        assert out.loc[pd.Timestamp("2026-11-05"), "source"] == "tq"
        assert pd.isna(out.loc[pd.Timestamp("2026-11-04"), "source"])
        assert out.loc[pd.Timestamp("2026-11-06"), "source"] == "tdx"


class TestContractNormalization:
    """F-105：ExHq 落盘 contract 统一小写，L7/L8 保留 L 标识。"""

    def test_l8_contract_lowercase(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bars = [_bar(22, 9, 1, 3200)]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(None, "rb", "1m", only_today=False, max_bars=100)

        assert df is not None
        assert set(df["contract"]) == {"rbl8"}
        assert set(df["series"]) == {"rbl8"}
        assert set(df["source"]) == {"tdx"}
        assert df["symbol"].iloc[0] == "rb"

    def test_czce_l8_contract_lowercase(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bars = [_bar(22, 9, 1, 4900)]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(None, "TA", "day", only_today=False, max_bars=100)

        assert df is not None
        assert set(df["contract"]) == {"tal8"}
        assert is_contract_of("TA", df["contract"].iloc[0]) is False

    def test_secondary_l7_contract_lowercase(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bars = [_bar(22, 9, 1, 3200)]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(None, "rb", "day", only_today=False, max_bars=100, suffix="L7")

        assert df is not None
        assert set(df["contract"]) == {"rbl7"}
        assert set(df["series"]) == {"rbl7"}


def _minutes(start: str, end: str) -> list[tuple[int, int]]:
    t = pd.Timestamp(start)
    stop = pd.Timestamp(end)
    out: list[tuple[int, int]] = []
    while t <= stop:
        out.append((t.hour, t.minute))
        t += pd.Timedelta(minutes=1)
    return out


def _full_trading_day_bars() -> list[dict]:
    """构造一个 >400 根的完整交易日（金银/原油夜盘 + 日盘，首根 21:00）。

    TDX 原始序列是交易日序（凌晨→日盘→夜盘），这里按自然时间升序排列，
    以对齐 `_fetch_bars_paged` 的"升序、取最新 max_bars 根"契约。
    """
    bars = [_bar(21, 9, 1, 3000)]  # 前一日日盘：让日历含 10-21，夜盘才会移回前一自然日
    for hour, minute in _minutes("2026-10-21 21:01", "2026-10-21 23:59"):
        bars.append(_bar(22, hour, minute, 3100))  # TDX 夜盘归属交易日 10-22
    for hour, minute in _minutes("2026-10-22 00:01", "2026-10-22 02:30"):
        bars.append(_bar(22, hour, minute, 3100))  # 跨零点夜盘
    for hour, minute in _minutes("2026-10-22 09:01", "2026-10-22 11:30"):
        bars.append(_bar(22, hour, minute, 3200))
    for hour, minute in _minutes("2026-10-22 13:31", "2026-10-22 15:00"):
        bars.append(_bar(22, hour, minute, 3200))
    return bars


class TestTargetDayMaxBarsFloor:
    def test_minute_backfill_with_400_bars_keeps_night_open(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """backfill 传 400 根也不能截掉 21:00 首根夜盘（F-91：单日可 >400 根）。"""
        bars = _full_trading_day_bars()
        assert len(bars) > 400

        def fake_paged(_api, _category, _market, _code, max_bars: int) -> list[dict]:
            # 模拟服务器只返回最新 max_bars 根（升序序列的尾部）
            return bars[-max_bars:] if len(bars) > max_bars else list(bars)

        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", fake_paged)

        df = fetch_exhq.fetch_one(None, "rb", "1m", only_today=True, max_bars=400, target_day="2026-10-22")

        assert df is not None
        ts = list(pd.to_datetime(df["ts"]))
        assert pd.Timestamp("2026-10-21 21:00") in ts  # 最早夜盘未被 tail 截掉
        assert pd.Timestamp("2026-10-22 14:59") in ts
        assert len(df) > 400
        assert pd.Timestamp("2026-10-21 09:00") not in ts  # 前一日日盘仍被过滤


class TestBackfillDirty:
    """1m 补写后必须写 dirty；Redis 不可用不能静默成功。"""

    def test_1m_write_marks_dirty_with_reason(self) -> None:
        client = _DirtyRedis()
        df = pd.DataFrame(
            {
                "ts": pd.to_datetime(["2026-12-10 14:58", "2026-12-10 14:59"]),
                "open": [1.0, 1.0],
                "high": [1.0, 1.0],
                "low": [1.0, 1.0],
                "close": [1.0, 1.0],
                "volume": [1.0, 1.0],
            }
        )

        assert fetch_exhq.mark_backfill_dirty(client, "ap", df) is True

        key = next(iter(client.values))
        assert key.endswith("md:derived_dirty:ap")
        entry = json.loads(client.values[key])[0]
        assert entry["late_interval"] == "1m"
        # 同一交易日取最早写入 ts，使 replace-start 从该交易日窗口起点开始。
        assert entry["late_ts"] == "2026-12-10T14:58:00"
        assert entry["reason"] == "backfill_1m"

    def test_night_session_entry_covers_previous_night_bucket(self) -> None:
        """整交易日写入含前夜 21:00 时，dirty 下界必须回退到夜盘起点。"""
        client = _DirtyRedis()
        df = pd.DataFrame(
            {
                "ts": pd.to_datetime(["2026-12-09 21:00", "2026-12-09 23:00", "2026-12-10 14:59"]),
                "open": [1.0, 1.0, 1.0],
                "high": [1.0, 1.0, 1.0],
                "low": [1.0, 1.0, 1.0],
                "close": [1.0, 1.0, 1.0],
                "volume": [1.0, 1.0, 1.0],
            }
        )

        assert fetch_exhq.mark_backfill_dirty(client, "ap", df) is True

        key = next(iter(client.values))
        entries = json.loads(client.values[key])
        assert [entry["late_ts"] for entry in entries] == ["2026-12-09T21:00:00"]
        # 夜盘 12-09 21:00 归属 12-10 交易日；下界必须覆盖 12-09 的夜盘桶。
        assert derived_consistency.dirty_start_days(entries)["ap"] == date(2026, 12, 9)

    def test_cross_trading_day_write_emits_one_entry_per_day(self) -> None:
        client = _DirtyRedis()
        df = pd.DataFrame(
            {
                "ts": pd.to_datetime(
                    [
                        "2026-12-08 21:00",
                        "2026-12-09 14:59",
                        "2026-12-09 21:00",
                        "2026-12-10 14:59",
                    ]
                )
            }
        )

        assert fetch_exhq.mark_backfill_dirty(client, "ap", df) is True

        key = next(iter(client.values))
        entries = json.loads(client.values[key])
        assert [entry["late_ts"] for entry in entries] == [
            "2026-12-08T21:00:00",
            "2026-12-09T21:00:00",
        ]
        assert derived_consistency.dirty_start_days(entries)["ap"] == date(2026, 12, 8)

    def test_missing_client_is_failure_not_silent(self) -> None:
        df = pd.DataFrame({"ts": pd.to_datetime(["2026-12-10 14:59"])})
        assert fetch_exhq.mark_backfill_dirty(None, "ap", df) is False

def test_merge_save_does_not_overwrite_tq_or_ctp_same_ts(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """来源优先级 ctp > tq > tdx > legacy：ExHq 同 ts 只覆盖 legacy/tdx，不覆盖 tq/ctp。"""
    monkeypatch.setattr(fetch_exhq, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(fetch_exhq, "_today", lambda *_a, **_k: pd.Timestamp("2026-11-08"))
    path = tmp_path / "bars" / "day" / "rb.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    # 11-04 tq / 11-05 ctp / 11-06 tdx / 11-07 legacy(None) 各有旧行。
    old = pd.DataFrame(
        {
            "symbol": ["rb"] * 4,
            "interval_minutes": [1440] * 4,
            "ts": pd.to_datetime(["2026-11-04", "2026-11-05", "2026-11-06", "2026-11-07"]),
            "open": [3000.0, 3001.0, 3002.0, 3003.0],
            "high": [3010.0, 3011.0, 3012.0, 3013.0],
            "low": [2990.0, 2991.0, 2992.0, 2993.0],
            "close": [3005.0, 3006.0, 3007.0, 3008.0],
            "volume": [10.0, 11.0, 12.0, 13.0],
            "open_interest": [100.0, 101.0, 102.0, 103.0],
            "series": ["kq.m@shfe.rb"] * 4,
            "contract": ["rb2601"] * 4,
            "source": ["tq", "ctp", "tdx", None],
        }
    )
    old.to_parquet(path, index=False)
    new = pd.DataFrame(
        {
            "symbol": ["rb"] * 4,
            "interval_minutes": [1440] * 4,
            "ts": pd.to_datetime(["2026-11-04", "2026-11-05", "2026-11-06", "2026-11-07"]),
            "open": [3100.0, 3101.0, 3102.0, 3103.0],
            "high": [3110.0, 3111.0, 3112.0, 3113.0],
            "low": [3090.0, 3091.0, 3092.0, 3093.0],
            "close": [3105.0, 3106.0, 3107.0, 3108.0],
            "volume": [20.0, 21.0, 22.0, 23.0],
            "open_interest": [200.0, 201.0, 202.0, 203.0],
            "series": ["rbl8"] * 4,
            "contract": ["rbl8"] * 4,
            "source": ["tdx"] * 4,
        }
    )
    fetch_exhq.merge_save(new, "rb", "day", replace=False)
    out = pd.read_parquet(path).set_index(pd.to_datetime(pd.read_parquet(path)["ts"]))
    # TQ/CTP 行保持原值/来源。
    assert out.loc[pd.Timestamp("2026-11-04"), "close"] == 3005.0
    assert out.loc[pd.Timestamp("2026-11-04"), "source"] == "tq"
    assert out.loc[pd.Timestamp("2026-11-05"), "close"] == 3006.0
    assert out.loc[pd.Timestamp("2026-11-05"), "source"] == "ctp"
    # legacy/tdx 旧行可由 ExHq 覆盖并标 tdx。
    assert out.loc[pd.Timestamp("2026-11-06"), "close"] == 3107.0
    assert out.loc[pd.Timestamp("2026-11-06"), "source"] == "tdx"
    assert out.loc[pd.Timestamp("2026-11-07"), "close"] == 3108.0
    assert out.loc[pd.Timestamp("2026-11-07"), "source"] == "tdx"
