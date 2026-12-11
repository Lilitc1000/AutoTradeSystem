"""行情 API 测试（P1）：品种列表 / K 线重采样 / 快照回落。

bars/quote 的 Parquet 读写用 tmp_path 打补丁（不碰 repo/data）；
无 PG 依赖（market 路由不查库）。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest
from fastapi import HTTPException

from futures_trading.trading.infrastructure.market_data import (
    QuoteQuality,
    QuoteSnapshot,
    parquet_store,
    quote_reader,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.router import market as market_module

# 固定“盘中”时钟：行情质量依赖真实时间，非交易时段会被判成 closed，
# 使选源/回落用例随运行时刻漂移。统一把 payload ts 与 reader 的 now 钉在
# 2026-11-16（周一）10:00 的 rb 日盘时段。
_FIXED_QUOTE_NOW = datetime(2026, 11, 16, 10, 0)


class _FrozenDatetime(datetime):
    """datetime 替身：now() 恒为 _FIXED_QUOTE_NOW，其余行为与 datetime 一致。"""

    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        del tz  # 保持 datetime.now 的签名，固定返回盘中时间
        return _FIXED_QUOTE_NOW

BARS = [
    # 09:30-09:34 五分钟序列（分钟）
    ("2026-10-20T09:30:00", 3000, 3010, 2995, 3005, 100),
    ("2026-10-20T09:31:00", 3005, 3008, 3000, 3002, 110),
    ("2026-10-20T09:32:00", 3002, 3006, 2998, 3004, 90),
    ("2026-10-20T09:33:00", 3004, 3012, 3003, 3010, 130),
    ("2026-10-20T09:34:00", 3010, 3015, 3008, 3013, 120),
    ("2026-10-20T09:35:00", 3013, 3016, 3011, 3012, 80),
]


def _min1_df(symbol: str = "rb") -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "symbol": symbol,
                "interval_minutes": 1,
                "ts": pd.Timestamp(ts),
                "open": float(o),
                "high": float(h),
                "low": float(low),
                "close": float(c),
                "volume": float(v),
                "open_interest": 1000.0,
            }
            for ts, o, h, low, c, v in BARS
        ]
    )


def _day_df(symbol: str = "rb") -> pd.DataFrame:
    rows = []
    price = 2900.0
    for day in range(1, 6):
        price += 10
        rows.append(
            {
                "symbol": symbol,
                "interval_minutes": 1440,
                "ts": pd.Timestamp(f"2026-10-{day:02d}"),
                "open": price - 5,
                "high": price + 8,
                "low": price - 9,
                "close": price,
                "volume": 1000.0 * day,
                "open_interest": 5000.0,
            }
        )
    return pd.DataFrame(rows)


@pytest.fixture
def fake_store(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """parquet_store 的 load/save 重定向到 tmp_path。"""
    data_root = tmp_path / "bars"
    data_root.mkdir()
    monkeypatch.setattr(parquet_store, "DATA_ROOT", data_root)
    monkeypatch.setattr(market_module, "load_bars_df", parquet_store.load_bars_df)
    monkeypatch.setattr(market_module, "load_bars_range", parquet_store.load_bars_range)
    monkeypatch.setattr(market_module, "list_symbols", parquet_store.list_symbols)


def _liquidity_day_df(
    symbol: str = "rb", close: float = 3000.0, volume: float = 1000.0, days: int = 20
) -> pd.DataFrame:
    """构造足够 20 个交易日的日线，供散户组评分排名使用。"""
    return pd.DataFrame(
        {
            "symbol": [symbol] * days,
            "interval_minutes": [1440] * days,
            "ts": pd.date_range("2026-09-01", periods=days, freq="D"),
            "open": [close - 5] * days,
            "high": [close + 8] * days,
            "low": [close - 9] * days,
            "close": [close] * days,
            "volume": [volume] * days,
            "open_interest": [5000.0] * days,
        }
    )


def _5m_df():
    """6 根 5m bar（09:30~09:55）。"""
    import pandas as pd

    return pd.DataFrame(
        {
            "symbol": ["rb"] * 6,
            "interval_minutes": [5] * 6,
            "ts": pd.to_datetime(
                [
                    "2026-10-20 09:30:00",
                    "2026-10-20 09:35:00",
                    "2026-10-20 09:40:00",
                    "2026-10-20 09:45:00",
                    "2026-10-20 09:50:00",
                    "2026-10-20 09:55:00",
                ]
            ),
            "open": [3000.0, 3010.0, 3020.0, 3030.0, 3040.0, 3050.0],
            "high": [3005.0, 3015.0, 3025.0, 3035.0, 3045.0, 3055.0],
            "low": [2995.0, 3005.0, 3015.0, 3025.0, 3035.0, 3045.0],
            "close": [3010.0, 3020.0, 3030.0, 3040.0, 3050.0, 3060.0],
            "volume": [100.0, 110.0, 120.0, 130.0, 140.0, 150.0],
            "open_interest": [1000.0] * 6,
            "contract": ["rb2610"] * 6,
        }
    )


def _intraday_df(
    rows: list[tuple[str, float]],
    *,
    interval_minutes: int = 1,
    symbol: str = "rb",
) -> pd.DataFrame:
    """[(ts, close)] → 分钟 DataFrame（OHLC 用 close 近似；NaN 原样保留）。"""
    return pd.DataFrame(
        [
            {
                "symbol": symbol,
                "interval_minutes": interval_minutes,
                "ts": pd.Timestamp(ts),
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": 1.0,
                "open_interest": 1000.0,
            }
            for ts, close in rows
        ]
    )


@pytest.fixture
def monday_now(monkeypatch: pytest.MonkeyPatch) -> pd.Timestamp:
    """固定列表页“现在”为 2026-11-16（周一）盘中，便于断言交易日归属。"""
    now = pd.Timestamp("2026-11-16 10:00:00")
    monkeypatch.setattr(market_module, "_now", lambda: now)
    return now


class TestBars:
    async def test_day_bars_from_parquet(self, fake_store: None, tmp_path) -> None:
        parquet_store.save_bars(_day_df(), "rb", "day")
        result = await market_module.get_bars(symbol="rb", interval="day", limit=10)
        assert result["source"] == "parquet"
        assert len(result["bars"]) == 5
        assert result["bars"][-1]["close"] == 2950.0
        # 纯 day 历史：全部定稿且非 partial
        assert all(bar["final"] is True and bar["partial"] is False for bar in result["bars"])

    async def test_5m_history_resample_15m(self, fake_store: None, tmp_path) -> None:
        """分钟周期统一从 5m 长历史重采样（真实数据；不掺 SimNow 实时）。"""
        parquet_store.save_bars(_5m_df(), "rb", "5m")
        result = await market_module.get_bars(symbol="rb", interval="15m", limit=10)
        assert result["source"] == "parquet-5m-fallback"
        bars = result["bars"]
        # 6 根（09:30~09:55，间隔 5m）→ 按 15m 桶聚合为 2 根（09:30 / 09:45）
        assert len(bars) == 2
        assert bars[0]["ts"].startswith("2026-10-20T09:30")
        assert bars[0]["open"] == 3000.0

    async def test_5m_history_passthrough(self, fake_store: None, tmp_path) -> None:
        """5m 周期直接读 5m 历史（不重采样）。"""
        parquet_store.save_bars(_5m_df(), "rb", "5m")
        result = await market_module.get_bars(symbol="rb", interval="5m", limit=10)
        assert result["source"] == "parquet-5m"
        assert len(result["bars"]) == 6

    async def test_minute_missing_returns_hint(self, fake_store: None, tmp_path) -> None:
        result = await market_module.get_bars(symbol="rb", interval="15m", limit=10)
        assert result["bars"] == []
        assert result["source"] == "none"
        assert "hint" in result

    async def test_rest_returns_tick_source_and_provisional(
        self, fake_store: None, tmp_path
    ) -> None:
        """1m 末根 tick 行 REST 可见（source=tick, provisional=true, final=true）。"""
        frame = _intraday_df(
            [("2026-11-10 14:58", 3499.0), ("2026-11-10 14:59", 3500.0)]
        )
        frame["source"] = ["tq", "tick"]
        parquet_store.save_bars(frame, "rb", "1m")

        result = await market_module.get_bars(symbol="rb", interval="1m", limit=10)
        bars = result["bars"]
        assert [bar["source"] for bar in bars] == ["tq", "tick"]
        assert [bar["provisional"] for bar in bars] == [False, True]
        assert bars[-1]["final"] is True

    async def test_unknown_symbol_400(self, fake_store: None, tmp_path) -> None:
        from fastapi import HTTPException

        with pytest.raises(HTTPException, match="未知品种"):
            await market_module.get_bars(symbol="zz", interval="day", limit=10)


class TestFormingDayBar:
    """REST 形成中日 K：交易日归属与 day_window 同源，禁止 21 点/周末近似。"""

    @staticmethod
    def _intraday_1m(
        rows: list[tuple[str, float, float, float, float, float]],
        symbol: str = "rb",
    ) -> pd.DataFrame:
        """[(ts, open, high, low, close, volume)] → 1m DataFrame。"""
        return pd.DataFrame(
            [
                {
                    "symbol": symbol,
                    "interval_minutes": 1,
                    "ts": pd.Timestamp(ts),
                    "open": o,
                    "high": h,
                    "low": low,
                    "close": c,
                    "volume": v,
                    "open_interest": 1000.0,
                    "contract": f"{symbol}2701",
                }
                for ts, o, h, low, c, v in rows
            ]
        )

    async def test_monday_forming_includes_friday_night(
        self, fake_store: None, tmp_path
    ) -> None:
        """周一 forming 日 K 的 ts=周一且 open/high/low 来自周五 21:00 夜盘。"""
        parquet_store.save_bars(_day_df(), "rb", "day")  # day 层只到 2026-10-05
        parquet_store.save_bars(
            self._intraday_1m(
                [
                    ("2026-11-13T21:00:00", 3500, 3510, 3495, 3505, 10),
                    ("2026-11-13T21:01:00", 3505, 3520, 3500, 3515, 20),
                    ("2026-11-16T09:00:00", 3515, 3518, 3508, 3512, 30),
                    ("2026-11-16T09:01:00", 3512, 3516, 3509, 3514, 40),
                ]
            ),
            "rb",
            "1m",
        )

        result = await market_module.get_bars(symbol="rb", interval="day", limit=10)

        last = result["bars"][-1]
        assert last["ts"].startswith("2026-11-16T00:00")
        assert last["open"] == 3500.0  # 周五 21:00 首根
        assert last["high"] == 3520.0  # 夜盘高点
        assert last["low"] == 3495.0
        assert last["close"] == 3514.0
        assert last["volume"] == 100.0
        # forming 盘中会随 1m 更新：必须显式 final=false，前端不得登记定稿
        assert last["final"] is False
        # 首根完整（周五 21:00 已到）→ 不是 partial
        assert last["partial"] is False

    async def test_monday_forming_includes_post_midnight_night(
        self, fake_store: None, tmp_path
    ) -> None:
        """au 夜盘到次日 02:30：周六凌晨的 1m 仍属周一交易日，不能丢。"""
        parquet_store.save_bars(_day_df("au"), "au", "day")
        parquet_store.save_bars(
            self._intraday_1m(
                [
                    ("2026-11-13T21:00:00", 500, 501, 499, 500, 5),
                    ("2026-11-14T01:00:00", 500, 510, 498, 505, 7),  # 周六凌晨
                    ("2026-11-16T09:00:00", 505, 508, 503, 507, 9),
                ],
                symbol="au",
            ),
            "au",
            "1m",
        )

        result = await market_module.get_bars(symbol="au", interval="day", limit=10)

        last = result["bars"][-1]
        assert last["ts"].startswith("2026-11-16T00:00")
        assert last["open"] == 500.0
        assert last["high"] == 510.0  # 跨零点夜盘高点
        assert last["volume"] == 21.0

    async def test_forming_day_bar_starts_from_day_session_after_holiday(
        self, fake_store: None, tmp_path
    ) -> None:
        """节后首日：长假前最后交易日晚无夜盘，脏 21:00 数据不得进入日 K。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        parquet_store.save_bars(
            self._intraday_1m(
                [
                    ("2026-09-30T21:00:00", 9999, 9999, 9999, 9999, 1),
                    ("2026-10-08T09:00:00", 3600, 3605, 3595, 3600, 10),
                    ("2026-10-08T09:01:00", 3600, 3610, 3598, 3608, 20),
                ]
            ),
            "rb",
            "1m",
        )

        result = await market_module.get_bars(symbol="rb", interval="day", limit=10)

        last = result["bars"][-1]
        assert last["ts"].startswith("2026-10-08T00:00")
        assert last["open"] == 3600.0  # 10-08 09:00 首根
        assert last["high"] == 3610.0
        assert last["volume"] == 30.0

    async def test_no_night_symbol_forming_starts_at_cffex_open(
        self, fake_store: None, tmp_path
    ) -> None:
        """无夜盘品种（IF）：窗口起点是 09:30，不能按 21:00 近似。"""
        parquet_store.save_bars(_day_df("IF"), "IF", "day")
        parquet_store.save_bars(
            self._intraday_1m(
                [
                    ("2026-11-10T09:30:00", 4000, 4005, 3995, 4000, 10),
                    ("2026-11-10T09:31:00", 4000, 4010, 3998, 4008, 20),
                ],
                symbol="IF",
            ),
            "IF",
            "1m",
        )

        result = await market_module.get_bars(symbol="IF", interval="day", limit=10)

        last = result["bars"][-1]
        assert last["ts"].startswith("2026-11-10T00:00")
        assert last["open"] == 4000.0
        assert last["volume"] == 30.0

    async def test_missing_window_first_bar_returns_partial_forming(
        self, fake_store: None, tmp_path
    ) -> None:
        """缺窗口首根（启动晚于夜盘首根）仍返回 partial 日 K，不能返回无日线。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        parquet_store.save_bars(
            self._intraday_1m(
                [
                    ("2026-11-13T21:05:00", 3500, 3510, 3495, 3505, 10),
                    ("2026-11-16T09:00:00", 3515, 3518, 3508, 3512, 30),
                ]
            ),
            "rb",
            "1m",
        )

        result = await market_module.get_bars(symbol="rb", interval="day", limit=10)

        # day 层 5 行 + 当前交易日 partial forming 1 行（不因首根缺失而缺席）
        assert len(result["bars"]) == len(_day_df()) + 1
        last = result["bars"][-1]
        assert last["ts"].startswith("2026-11-16T00:00")
        assert last["final"] is False
        assert last["partial"] is True  # open 可能失真，显式标记 partial
        assert last["open"] == 3500.0  # 首根可用 1m（21:05）
        assert last["high"] == 3518.0
        assert last["volume"] == 40.0
        # 历史 day 行不受影响：仍为定稿、非 partial
        assert result["bars"][0]["final"] is True
        assert result["bars"][0]["partial"] is False

    async def test_backfilled_day_row_is_final_and_not_replaced_by_forming(
        self, fake_store: None, tmp_path
    ) -> None:
        """官方 day 已落盘该交易日：不追加 forming，REST 行保持 final=true。"""
        day = pd.concat(
            [
                _day_df(),
                pd.DataFrame(
                    [
                        {
                            "symbol": "rb",
                            "interval_minutes": 1440,
                            "ts": pd.Timestamp("2026-11-16"),
                            "open": 3500.0,
                            "high": 3530.0,
                            "low": 3490.0,
                            "close": 3520.0,
                            "volume": 9000.0,
                            "open_interest": 6000.0,
                        }
                    ]
                ),
            ],
            ignore_index=True,
        )
        parquet_store.save_bars(day, "rb", "day")
        parquet_store.save_bars(
            self._intraday_1m(
                [
                    ("2026-11-16T09:00:00", 3500, 3510, 3495, 3505, 10),
                    ("2026-11-16T09:01:00", 3505, 3520, 3500, 3515, 20),
                ]
            ),
            "rb",
            "1m",
        )

        result = await market_module.get_bars(symbol="rb", interval="day", limit=10)

        last = result["bars"][-1]
        assert last["ts"].startswith("2026-11-16T00:00")
        assert last["close"] == 3520.0  # 官方 day 行，不是 1m forming 的 3515
        assert last["final"] is True


class TestInstruments:
    @pytest.fixture(autouse=True)
    def _reset_today_series_cache(self) -> Iterator[None]:
        """当日序列有模块级短期缓存：每个用例前后隔离，避免跨用例串数据。"""
        market_module._clear_today_series_cache()
        yield
        market_module._clear_today_series_cache()

    async def test_list_with_change_pct(self, fake_store: None, tmp_path) -> None:
        parquet_store.save_bars(_day_df(), "rb", "day")
        result = await market_module.list_instruments()
        items = {item["symbol"]: item for item in result["instruments"]}
        assert "rb" in items and "au" in items
        rb = items["rb"]
        assert rb["name"] == "螺纹钢"
        assert rb["exchange"] == "SHFE"
        assert rb["last_close"] == 2950.0
        assert rb["prev_close"] == 2940.0
        assert rb["change_pct"] == round(10 / 2940 * 100, 2)
        assert rb["has_minute"] is False

    async def test_today_series_uses_1m_when_both_1m_and_5m_exist(
        self, fake_store: None, tmp_path, monday_now: pd.Timestamp
    ) -> None:
        """1m/5m 同时存在：列表当日序列必须来自 1m（与详情分时同源）。"""
        parquet_store.save_bars(
            _intraday_df(
                [
                    ("2026-11-13T21:00:00", 111.0),
                    ("2026-11-13T21:01:00", 112.0),
                    ("2026-11-16T09:00:00", 121.0),
                    ("2026-11-16T09:01:00", 122.0),
                ]
            ),
            "rb",
            "1m",
        )
        parquet_store.save_bars(
            _intraday_df(
                [
                    ("2026-11-13T21:00:00", 911.0),
                    ("2026-11-16T09:00:00", 921.0),
                ],
                interval_minutes=5,
            ),
            "rb",
            "5m",
        )

        result = await market_module.list_instruments()
        rb = next(item for item in result["instruments"] if item["symbol"] == "rb")

        assert rb["today_closes"] == [111.0, 112.0, 121.0, 122.0]
        assert len(rb["today_ts"]) == len(rb["today_closes"])
        assert rb["today_ts"][0].startswith("2026-11-13 21:00")
        assert rb["today_ts"][-1].startswith("2026-11-16 09:01")
        assert rb["day_start"].startswith("2026-11-16")
        assert rb["has_night"] is True

    async def test_today_series_falls_back_to_5m_without_1m(
        self, fake_store: None, tmp_path, monday_now: pd.Timestamp
    ) -> None:
        """1m 缺失/不可读：回退 5m，字段契约不变。"""
        parquet_store.save_bars(
            _intraday_df(
                [
                    ("2026-11-13T21:00:00", 500.0),
                    ("2026-11-16T09:00:00", 510.0),
                ],
                interval_minutes=5,
            ),
            "rb",
            "5m",
        )

        result = await market_module.list_instruments()
        rb = next(item for item in result["instruments"] if item["symbol"] == "rb")

        assert rb["today_closes"] == [500.0, 510.0]
        assert rb["today_ts"][0].startswith("2026-11-13 21:00")
        assert rb["day_start"].startswith("2026-11-16")
        assert rb["has_night"] is True

    async def test_today_series_includes_post_midnight_night(
        self, fake_store: None, tmp_path, monday_now: pd.Timestamp
    ) -> None:
        """夜盘跨零点（周六凌晨）的 1m 仍属周一交易日，列表序列不得丢。"""
        parquet_store.save_bars(
            _intraday_df(
                [
                    ("2026-11-13T21:00:00", 500.0),
                    ("2026-11-14T01:30:00", 505.0),  # 周六凌晨 = 周一交易日
                    ("2026-11-16T09:00:00", 510.0),
                ]
            ),
            "rb",
            "1m",
        )

        result = await market_module.list_instruments()
        rb = next(item for item in result["instruments"] if item["symbol"] == "rb")

        assert rb["today_closes"] == [500.0, 505.0, 510.0]
        assert len(rb["today_ts"]) == len(rb["today_closes"])
        assert rb["today_ts"][1].startswith("2026-11-14 01:30")
        assert rb["today_ts"] == sorted(rb["today_ts"])

    async def test_today_series_drops_nan_close_with_its_timestamp(
        self, fake_store: None, tmp_path, monday_now: pd.Timestamp
    ) -> None:
        """NaN close 必须连同时间戳一起过滤，closes 与 ts 严格一一对应。"""
        parquet_store.save_bars(
            _intraday_df(
                [
                    ("2026-11-13T21:00:00", 500.0),
                    ("2026-11-13T21:01:00", float("nan")),
                    ("2026-11-16T09:00:00", 510.0),
                ]
            ),
            "rb",
            "1m",
        )

        result = await market_module.list_instruments()
        rb = next(item for item in result["instruments"] if item["symbol"] == "rb")

        assert rb["today_closes"] == [500.0, 510.0]
        assert len(rb["today_ts"]) == 2
        assert all("21:01" not in stamp for stamp in rb["today_ts"])

    async def test_instruments_never_full_reads_1m_main_history(
        self, fake_store: None, tmp_path, monday_now: pd.Timestamp, monkeypatch
    ) -> None:
        """性能约束：列表只按窗口读 1m，禁止整份 load_bars_df("1m") 主历史。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        parquet_store.save_bars(
            _intraday_df([("2026-11-16T09:00:00", 510.0)]), "rb", "1m"
        )
        load_calls: list[tuple[str, str]] = []
        range_calls: list[tuple[str, str, datetime, datetime]] = []
        real_load = market_module.load_bars_df
        real_range = market_module.load_bars_range

        def _spy_load(symbol: str, interval: str) -> pd.DataFrame | None:
            load_calls.append((symbol, interval))
            return real_load(symbol, interval)

        def _spy_range(
            symbol: str, interval: str, start: datetime, end: datetime
        ) -> pd.DataFrame | None:
            range_calls.append((symbol, interval, start, end))
            return real_range(symbol, interval, start, end)

        monkeypatch.setattr(market_module, "load_bars_df", _spy_load)
        monkeypatch.setattr(market_module, "load_bars_range", _spy_range)

        await market_module.list_instruments()

        assert all(interval != "1m" for _symbol, interval in load_calls)
        one_min_ranges = [call for call in range_calls if call[1] == "1m"]
        assert one_min_ranges
        # 只读交易日窗口（最长周五夜盘→周一 15:00 约 2.75 天），不再固定 15 天
        assert all(
            end - start <= timedelta(days=4)
            for _symbol, _interval, start, end in one_min_ranges
        )
        # 当日序列必须命中目标交易日窗口（而非 now-15d 的大窗口）
        target = market_module.trading_day_start(monday_now.to_pydatetime())
        today_window = market_module.day_window("rb", target)
        assert any(
            (start, end) == today_window
            for symbol, _interval, start, end in one_min_ranges
            if symbol == "rb"
        )

    async def test_today_series_reads_only_target_day_then_previous(
        self, fake_store: None, tmp_path, monday_now: pd.Timestamp, monkeypatch
    ) -> None:
        """目标窗口无数据时只回退上一交易日窗口，绝不读 15 天全窗口。"""
        parquet_store.save_bars(
            _intraday_df([("2026-11-13T09:00:00", 900.0)]), "rb", "1m"
        )
        target = market_module.trading_day_start(monday_now.to_pydatetime())
        previous = market_module.previous_trading_day(target.date())
        target_window = market_module.day_window("rb", target)
        prev_window = market_module.day_window(
            "rb", datetime.combine(previous, dtime.min)
        )
        calls: list[tuple[datetime, datetime]] = []
        real_range = market_module.load_bars_range

        def _spy(
            symbol: str, interval: str, start: datetime, end: datetime
        ) -> pd.DataFrame | None:
            if symbol == "rb" and interval == "1m":
                calls.append((start, end))
            return real_range(symbol, interval, start, end)

        monkeypatch.setattr(market_module, "load_bars_range", _spy)

        closes, _stamps, day_start, _has_night = market_module._today_series(
            "rb", target
        )

        assert closes == [900.0]  # 目标窗口空 → 上一交易日日盘
        assert day_start == "2026-11-13"
        assert calls == [target_window, prev_window]

    async def test_today_series_excludes_pre_holiday_night(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """长假前最后交易日晚无夜盘：节后首日窗口从 09:00 起，脏夜盘不得进入。"""
        monkeypatch.setattr(
            market_module, "_now", lambda: pd.Timestamp("2026-10-08 10:00:00")
        )
        parquet_store.save_bars(
            _intraday_df(
                [
                    ("2026-09-30T21:00:00", 9999.0),  # 长假前脏夜盘
                    ("2026-10-08T09:00:00", 3600.0),
                    ("2026-10-08T09:01:00", 3608.0),
                ]
            ),
            "rb",
            "1m",
        )

        result = await market_module.list_instruments()
        rb = next(item for item in result["instruments"] if item["symbol"] == "rb")

        assert rb["today_closes"] == [3600.0, 3608.0]
        assert rb["today_ts"][0].startswith("2026-10-08 09:00")
        assert rb["day_start"].startswith("2026-10-08")

    async def test_today_series_on_holiday_falls_back_to_last_trading_day(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """节假日无交易：目标交易日（下一交易日）窗口为空 → 回退上一交易日。"""
        monkeypatch.setattr(
            market_module, "_now", lambda: pd.Timestamp("2026-10-01 10:00:00")
        )
        parquet_store.save_bars(
            _intraday_df([("2026-09-30T09:00:00", 3300.0)]), "rb", "1m"
        )

        result = await market_module.list_instruments()
        rb = next(item for item in result["instruments"] if item["symbol"] == "rb")

        assert rb["today_closes"] == [3300.0]
        assert rb["day_start"].startswith("2026-09-30")

    async def test_trading_day_boundary_2020_vs_2100(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """20:00–20:59 仍是当前交易日；21:00 夜盘起切下一交易日。"""
        parquet_store.save_bars(
            _intraday_df(
                [
                    ("2026-11-16T09:00:00", 100.0),
                    ("2026-11-16T21:00:00", 200.0),  # 属周二（11-17）交易日
                ]
            ),
            "rb",
            "1m",
        )

        monkeypatch.setattr(
            market_module, "_now", lambda: pd.Timestamp("2026-11-16 20:30:00")
        )
        before = await market_module.list_instruments()
        rb_before = next(i for i in before["instruments"] if i["symbol"] == "rb")
        assert rb_before["today_closes"] == [100.0]
        assert rb_before["day_start"].startswith("2026-11-16")

        market_module._clear_today_series_cache()
        monkeypatch.setattr(
            market_module, "_now", lambda: pd.Timestamp("2026-11-16 21:00:00")
        )
        after = await market_module.list_instruments()
        rb_after = next(i for i in after["instruments"] if i["symbol"] == "rb")
        assert rb_after["today_closes"] == [200.0]
        assert rb_after["day_start"].startswith("2026-11-17")

    async def test_today_series_cache_hit_and_expiry(
        self, fake_store: None, tmp_path, monday_now: pd.Timestamp, monkeypatch
    ) -> None:
        """TTL 内重复请求只读一次 Parquet；过期后重新读取。"""
        parquet_store.save_bars(
            _intraday_df([("2026-11-16T09:00:00", 510.0)]), "rb", "1m"
        )
        target = market_module.trading_day_start(monday_now.to_pydatetime())
        calls = {"n": 0}
        real_range = market_module.load_bars_range

        def _spy(
            symbol: str, interval: str, start: datetime, end: datetime
        ) -> pd.DataFrame | None:
            if symbol == "rb" and interval == "1m":
                calls["n"] += 1
            return real_range(symbol, interval, start, end)

        monkeypatch.setattr(market_module, "load_bars_range", _spy)

        first = market_module._today_series("rb", target)
        second = market_module._today_series("rb", target)
        assert first == second
        assert calls["n"] == 1  # 命中缓存

        # 把缓存条目改为已过期（不依赖真实计时），再次读取必须重新读 Parquet
        key = ("rb", target.date().isoformat())
        _expires_at, payload = market_module._TODAY_SERIES_CACHE[key]
        market_module._TODAY_SERIES_CACHE[key] = (0.0, payload)
        market_module._today_series("rb", target)
        assert calls["n"] == 2  # 过期自动失效后重读

    async def test_today_series_cache_separates_symbol(
        self, fake_store: None, tmp_path
    ) -> None:
        """缓存 key 含品种：不同品种同一交易日不得串数据。"""
        parquet_store.save_bars(
            _intraday_df([("2026-11-16T09:00:00", 100.0)], symbol="rb"), "rb", "1m"
        )
        parquet_store.save_bars(
            _intraday_df([("2026-11-16T09:00:00", 500.0)], symbol="cu"), "cu", "1m"
        )
        target = market_module.trading_day_start(
            pd.Timestamp("2026-11-16 10:00:00").to_pydatetime()
        )

        rb = market_module._today_series("rb", target)
        cu = market_module._today_series("cu", target)

        assert rb[0] == [100.0]
        assert cu[0] == [500.0]
        assert ("rb", "2026-11-16") in market_module._TODAY_SERIES_CACHE
        assert ("cu", "2026-11-16") in market_module._TODAY_SERIES_CACHE

    def test_static_has_night_covers_no_night_products(self) -> None:
        """has_night 走静态 session：CJ/广期所无夜盘不再被宽表误判。"""
        assert market_module._static_symbol_has_night("rb") is True
        assert market_module._static_symbol_has_night("au") is True
        assert market_module._static_symbol_has_night("IF") is False
        assert market_module._static_symbol_has_night("CJ") is False
        assert market_module._static_symbol_has_night("si") is False

    async def test_instruments_expose_threshold_groups_and_retail_default(
        self, fake_store: None, tmp_path
    ) -> None:
        """R-20/R-21：三组对外值 + 散户组默认选择。"""
        parquet_store.save_bars(_liquidity_day_df("rb"), "rb", "day")
        result = await market_module.list_instruments()
        items = {item["symbol"]: item for item in result["instruments"]}

        rb = items["rb"]
        assert rb["liquidity_group"] == "RETAIL"
        assert rb["liquidity_group_label"] == "散户可做"
        assert rb["retail_rank"] == 1
        assert rb["retail_grade"] == "HIGH"
        assert rb["retail_grade_label"] == "高"
        assert rb["retail_reason"] == "TOP20"
        assert rb["retail_score"] == 30_000_000.0
        assert rb["default_selected"] is True
        assert "liquidity_tier" not in rb

        # 50 万门槛组不参与排名、不默认。
        gate = items["IF"]
        assert gate["liquidity_group"] == "GATE_500K"
        assert gate["liquidity_group_label"] == "50 万门槛"
        assert gate["retail_rank"] is None
        assert gate["retail_grade"] is None
        assert gate["retail_reason"] == "NOT_ELIGIBLE"
        assert gate["default_selected"] is False
        assert "liquidity_tier" not in gate

        # 10 万门槛组同理。
        gate_100 = items["i"]
        assert gate_100["liquidity_group"] == "GATE_100K"
        assert gate_100["default_selected"] is False
        assert "liquidity_tier" not in gate_100

        meta = result["liquidity_meta"]
        assert meta["score_basis"] == "avg_turnover_20d"
        assert meta["score_window_days"] == 20
        assert meta["rank_scope"] == "RETAIL"
        assert meta["high_max_rank"] == 20
        assert meta["medium_max_rank"] == 40
        assert meta["default_symbols"] == ["rb"]
        for row in meta["mapping"]:
            assert row["source_url"].startswith(("http://", "https://"))
            assert row["effective_date"] and row["last_verified"]

        # 对外响应不得出现内部枚举 NO_GATE（R-20 INV-B7-L01）。
        assert "NO_GATE" not in json.dumps(result, ensure_ascii=False)

    async def test_instruments_without_score_are_unknown(
        self, fake_store: None, tmp_path
    ) -> None:
        """数据不足：retail_grade=UNKNOWN、不默认，且响应不再带 liquidity_tier。"""
        parquet_store.save_bars(_day_df("rb"), "rb", "day")  # 仅 5 日 → 无评分
        result = await market_module.list_instruments()
        for item in result["instruments"]:
            assert "liquidity_tier" not in item
        rb = next(item for item in result["instruments"] if item["symbol"] == "rb")
        assert rb["liquidity_group"] == "RETAIL"
        assert rb["retail_grade"] == "UNKNOWN"
        assert rb["retail_reason"] == "NO_SCORE"
        assert rb["default_selected"] is False
        assert result["liquidity_meta"]["default_symbols"] == []


class TestQuote:
    async def test_quote_fallback_to_day_bars(self, fake_store: None, tmp_path, monkeypatch) -> None:
        parquet_store.save_bars(_day_df(), "rb", "day")

        class _FakeBus:
            client = None  # 不注入 capability；reader 走默认原因

            async def get_quote_snapshot(self, symbol: str):
                return None

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        result = await market_module.get_quote(user=None, symbol="rb")
        assert result["live"] is False
        assert result["last"] == 2950.0
        assert result["prev_close"] == 2940.0
        # INV-80-7：日线只有收盘价，无同源昨结算 → 不得产生涨跌幅。
        assert result["change"] is None
        assert result["change_pct"] is None
        assert result["change_base_source"] is None
        assert result["change_unavailable_reason"] == "PRE_SETTLEMENT_MISSING"
        assert result["source"] == "parquet-day"
        assert result["quality"] == "stale"
        assert result["bids"] == []

    async def test_quote_no_active_account_returns_tq_research(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """无 active 账号：TQ 快照只作 research_only 展示，涨跌幅只用 pre_settlement。"""
        monkeypatch.setattr(quote_reader, "datetime", _FrozenDatetime)
        # 主连随时间漂移；固定到 payload 的 rb2701，避免合约不匹配导致 404。
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _symbol: "rb2701")
        snapshot = {
            "symbol": "rb",
            "contract": "SHFE.rb2701",
            "source": "tq",
            "ts": _FIXED_QUOTE_NOW.isoformat(),
            "last": "3079",
            "pre_settlement": "3067",
            "pre_close": "3000",
            "bids": [["3078", "50"], ["3077", "30"]],
            "asks": [["3080", "20"]],
        }

        class _FakeBus:
            client = None  # 不注入 capability；reader 走默认原因

            async def get_quote_snapshot(self, symbol: str):
                return snapshot

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        result = await market_module.get_quote(user=None, symbol="rb")
        assert result["source"] == "tq"
        assert result["quality"] == "research_only"
        assert result["live"] is False
        assert result["last"] == "3079"
        assert result["change_base_source"] == "tq"
        assert result["change_pct"] == round((3079 - 3067) / 3067 * 100, 2)

    async def test_quote_no_data_404(self, fake_store: None, tmp_path, monkeypatch) -> None:
        from fastapi import HTTPException

        class _FakeBus:
            client = None  # 不注入 capability；reader 走默认原因

            async def get_quote_snapshot(self, symbol: str):
                return None

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        with pytest.raises(HTTPException, match="暂无任何行情数据"):
            await market_module.get_quote(user=None, symbol="rb")

    @staticmethod
    def _closed_snapshot(*, pre_settlement: str | None = "2900") -> QuoteSnapshot:
        """收盘后 reader 返回的最后 TQ 快照（14:59 收盘，15:30 读取）。"""
        return QuoteSnapshot(
            account_id=None,
            environment="SIM",
            symbol="rb",
            contract="rb2701",
            ts=datetime(2026, 11, 13, 14, 59, 0),
            last=Decimal("3000"),
            pre_settlement=Decimal(pre_settlement) if pre_settlement is not None else None,
            source="tq",
            quality=QuoteQuality.CLOSED,
            age_seconds=1860.0,
        )

    @staticmethod
    def _patch_closed_reader(monkeypatch, snapshot: QuoteSnapshot) -> None:
        class _FakeBus:
            client = None

            async def close(self) -> None:
                return None

        async def _read(_reader, **_kwargs):
            return snapshot

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        monkeypatch.setattr(
            market_module.QuoteSnapshotReader, "read_async", _read
        )

    async def test_quote_closed_does_not_fall_back_to_day_bars(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """收盘后：/api/market/quote 返回 closed 快照，不回落无昨结算的日线。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        self._patch_closed_reader(monkeypatch, self._closed_snapshot())

        result = await market_module.get_quote(user=None, symbol="rb")

        assert result["quality"] == "closed"
        assert result["source"] == "tq"
        assert result["last"] == "3000"
        assert result["available"] is True
        assert result["executable"] is False
        assert result["change_base_source"] == "tq"
        assert result["change_pct"] == round((3000 - 2900) / 2900 * 100, 2)
        assert result["source"] != "parquet-day"

    async def test_batch_and_single_closed_semantics_are_identical(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """/api/market/quotes 与 /api/market/quote 对 closed 快照同语义。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        self._patch_closed_reader(monkeypatch, self._closed_snapshot())

        single = await market_module.get_quote(user=None, symbol="rb")
        batch = await market_module.batch_quotes(
            user=None, symbols="rb", contract=None, account_id=None
        )

        assert batch["quotes"]["rb"] == single
        assert single["quality"] == "closed"
        assert single["change_pct"] is not None

    async def test_closed_without_pre_settlement_does_not_use_day_fallback(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """closed 缺昨结算：涨跌幅置空并带原因，也不回落日线 prev_close。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        self._patch_closed_reader(
            monkeypatch, self._closed_snapshot(pre_settlement=None)
        )

        result = await market_module.get_quote(user=None, symbol="rb")

        assert result["quality"] == "closed"
        assert result["source"] == "tq"
        assert result["change"] is None
        assert result["change_pct"] is None
        assert result["change_base_source"] is None
        assert result["change_unavailable_reason"] == "PRE_SETTLEMENT_MISSING"
        assert result["source"] != "parquet-day"

    async def test_no_night_symbols_closed_with_dynamic_contract(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """无夜盘品种夜盘时段：动态主力合约匹配 TQ 快照 → closed 保留价格/涨跌幅。

        2026-11-16 夜盘验收 FAIL 的直接回归：main_contracts 只有 5 个品种时
        CJ/AP/jd/lh 兜底 9999 → CONTRACT_MISMATCH → 日线 stale。本用例让
        ``resolve_main_contract`` 返回 TQ 快照里的真实合约（动态解析结果），
        验证 batch/single 都能拿到 closed 快照与同源昨结算。
        """
        quotes = {
            "CJ": ("CZCE.CJ701", "CJ701", "6175", "6455"),
            "AP": ("CZCE.AP701", "AP701", "6179", "6240"),
            "jd": ("DCE.jd2612", "jd2612", "3589", "3636"),
            "lh": ("DCE.lh2701", "lh2701", "9930", "9865"),
        }
        closed_ts = "2026-11-16T14:59:59.997000"

        class _FakeBus:
            client = None

            async def get_quote_snapshot(self, symbol: str):
                raw_contract, contract, last, pre_settlement = quotes[symbol]
                return {
                    "symbol": symbol,
                    "contract": raw_contract,
                    "source": "tq",
                    "ts": closed_ts,
                    "last": last,
                    "pre_settlement": pre_settlement,
                    "bids": [[last, "1"]],
                    "asks": [[last, "1"]],
                }

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        # 动态解析结果 = TQ 快照 contract（去交易所前缀）
        monkeypatch.setattr(
            market_module, "resolve_main_contract", lambda symbol: quotes[symbol][1]
        )
        # 固定“读取时刻”为夜盘（无夜盘品种此时只需最近已结束日盘快照即 closed）
        real_read = market_module.QuoteSnapshotReader.read_async

        async def _read_at_2200(reader_self, **kwargs):
            kwargs["now"] = datetime(2026, 11, 16, 22, 0)
            return await real_read(reader_self, **kwargs)

        monkeypatch.setattr(
            market_module.QuoteSnapshotReader, "read_async", _read_at_2200
        )

        batch = await market_module.batch_quotes(
            user=None, symbols="CJ,AP,jd,lh", contract=None, account_id=None
        )
        for symbol, (_raw_contract, contract, last, pre_settlement) in quotes.items():
            item = batch["quotes"][symbol]
            assert item["quality"] == "closed", symbol
            assert item["source"] == "tq"
            assert item["available"] is True
            assert item["executable"] is False
            assert item["contract"] == contract
            assert item["last"] == last
            assert item["pre_settlement"] == pre_settlement
            assert item["change_base_source"] == "tq"
            expected = round(
                (float(last) - float(pre_settlement)) / float(pre_settlement) * 100, 2
            )
            assert item["change_pct"] == expected

        single = await market_module.get_quote(user=None, symbol="CJ")
        assert single == batch["quotes"]["CJ"]



class TestQuoteSourceSelection:
    """LIVE 只读 CTP、不回落 TQ；SIM 读 TQ（整体选源，不拼接字段）。"""

    @pytest.fixture(autouse=True)
    def _frozen_quote_now(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """固定盘中时钟与主连，避免真实时间/合约漂移改变行情选源结果。"""
        monkeypatch.setattr(quote_reader, "datetime", _FrozenDatetime)
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _symbol: "rb2701")

    @staticmethod
    def _tq_payload(*, last: str = "3000", contract: str = "SHFE.rb2701") -> dict:
        return {
            "symbol": "rb",
            "contract": contract,
            "source": "tq",
            "ts": _FIXED_QUOTE_NOW.isoformat(),
            "last": last,
            "pre_settlement": "2900",
            "bids": [["2999", "1"], ["2998", "2"], ["2997", "3"], ["2996", "4"], ["2995", "5"]],
            "asks": [["3001", "1"], ["3002", "2"], ["3003", "3"], ["3004", "4"], ["3005", "5"]],
        }

    @staticmethod
    def _ctp_payload(*, last: str = "4000") -> dict:
        return {
            "symbol": "rb",
            "contract": "rb2701",
            "account_id": 331,
            "source": "ctp",
            "ts": _FIXED_QUOTE_NOW.isoformat(),
            "last": last,
            "pre_settlement": "3900",
            "bids": [["3999", "7"]],
            "asks": [["4001", "8"]],
        }

    class _Bus:
        def __init__(self, tq: dict | None, ctp: dict | None) -> None:
            self.tq = tq
            self.ctp = ctp
            self.client = None  # 不注入 capability（选源断言）

        async def get_quote_snapshot(self, _symbol: str):
            return self.tq

        async def get_ctp_quote_snapshot(self, _account_id: int, _contract: str):
            return self.ctp

        async def close(self) -> None:
            return None

    async def test_live_prefers_ctp_and_ignores_tq(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        async def _ctx(_user, _account_id):
            return 331, "LIVE"

        monkeypatch.setattr(market_module, "_resolve_quote_context", _ctx)
        monkeypatch.setattr(
            market_module, "MessageBus", lambda: self._Bus(self._tq_payload(), self._ctp_payload())
        )
        result = await market_module.get_quote(user=None, symbol="rb")
        assert result["source"] == "ctp"
        assert result["environment"] == "LIVE"
        assert result["account_id"] == 331
        assert result["last"] == "4000"
        assert result["pre_settlement"] == "3900"
        assert result["depth_levels"] == 1
        assert result["bids"] == [["3999", "7"]]
        assert result["change_base_source"] == "ctp"

    async def test_live_without_ctp_is_unavailable_without_tq_fallback(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        async def _ctx(_user, _account_id):
            return 331, "LIVE"

        monkeypatch.setattr(market_module, "_resolve_quote_context", _ctx)
        monkeypatch.setattr(
            market_module, "MessageBus", lambda: self._Bus(self._tq_payload(), None)
        )
        result = await market_module.get_quote(user=None, symbol="rb")
        assert result["quality"] == "unavailable"
        assert result["last"] is None
        assert result["quote_unavailable_reason"] == "CTP_NO_TICK"
        assert result["change_pct"] is None

    async def test_sim_reads_tq(self, fake_store: None, tmp_path, monkeypatch) -> None:
        async def _ctx(_user, _account_id):
            return 331, "SIM"

        monkeypatch.setattr(market_module, "_resolve_quote_context", _ctx)
        monkeypatch.setattr(
            market_module, "MessageBus", lambda: self._Bus(self._tq_payload(), None)
        )
        result = await market_module.get_quote(user=None, symbol="rb")
        assert result["source"] == "tq"
        assert result["environment"] == "SIM"
        assert result["last"] == "3000"
        assert result["depth_levels"] == 5

    @staticmethod
    def _stale_tq_payload(*, contract: str = "SHFE.rb2701") -> dict:
        payload = TestQuoteSourceSelection._tq_payload(contract=contract)
        payload["ts"] = (_FIXED_QUOTE_NOW - timedelta(minutes=15)).isoformat()
        return payload

    @staticmethod
    def _direct_ctx(environment: str):
        """固定 _resolve_quote_context 返回 (331, environment) 的替身。"""

        async def _ctx(_user, _account_id):
            return 331, environment

        return _ctx

    async def test_sim_tq_stale_batch_falls_back_to_day(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """SIM 且 TQ 快照过期：batch 逐品种回落日线静态快照（与 single 同源）。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        monkeypatch.setattr(
            market_module, "_resolve_quote_context", self._direct_ctx("SIM")
        )
        monkeypatch.setattr(
            market_module,
            "MessageBus",
            lambda: self._Bus(self._stale_tq_payload(), None),
        )

        result = await market_module.batch_quotes(
            user=None, symbols="rb", contract="rb2701", account_id=None
        )

        item = result["quotes"]["rb"]
        assert item["symbol"] == "rb"
        assert item["source"] == "parquet-day"
        assert item["quality"] == "stale"
        assert item["live"] is False
        assert item["last"] == 2950.0
        assert item["prev_close"] == 2940.0
        assert item["change_pct"] is None

    async def test_sim_contract_mismatch_batch_falls_back_to_day(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """TQ 快照合约不匹配（CONTRACT_MISMATCH）：batch 同样回落日线。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        monkeypatch.setattr(
            market_module, "_resolve_quote_context", self._direct_ctx("SIM")
        )
        monkeypatch.setattr(
            market_module,
            "MessageBus",
            lambda: self._Bus(self._tq_payload(contract="SHFE.rb2701"), None),
        )

        result = await market_module.batch_quotes(
            user=None, symbols="rb", contract="rb2705", account_id=None
        )

        item = result["quotes"]["rb"]
        assert item["source"] == "parquet-day"
        assert item["quality"] == "stale"
        assert item["last"] == 2950.0

    async def test_live_with_active_account_never_falls_back_to_day(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """LIVE 有 active 账号时即使有日线也不回落：保持 unavailable。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        monkeypatch.setattr(
            market_module, "_resolve_quote_context", self._direct_ctx("LIVE")
        )
        monkeypatch.setattr(
            market_module, "MessageBus", lambda: self._Bus(self._tq_payload(), None)
        )

        result = await market_module.batch_quotes(
            user=None, symbols="rb", contract="rb2701", account_id=None
        )

        item = result["quotes"]["rb"]
        assert item["source"] == "ctp"
        assert item["quality"] == "unavailable"
        assert item["available"] is False
        assert item["quote_unavailable_reason"] == "CTP_NO_TICK"
        assert item["last"] is None

    async def test_batch_and_single_day_fallback_are_identical(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """同一不可用快照下，batch 项与 single 响应逐字段完全一致。"""
        parquet_store.save_bars(_day_df(), "rb", "day")
        monkeypatch.setattr(
            market_module, "_resolve_quote_context", self._direct_ctx("SIM")
        )
        monkeypatch.setattr(
            market_module,
            "MessageBus",
            lambda: self._Bus(self._stale_tq_payload(), None),
        )

        batch = await market_module.batch_quotes(
            user=None, symbols="rb", contract="rb2701", account_id=None
        )
        single = await market_module.get_quote(
            user=None, symbol="rb", contract="rb2701"
        )

        assert batch["quotes"]["rb"] == single

    async def test_batch_without_day_data_keeps_unavailable_item(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """无日线可回落：batch 保留原 unavailable 项（不丢品种、不 500）。"""
        monkeypatch.setattr(
            market_module, "_resolve_quote_context", self._direct_ctx("SIM")
        )
        monkeypatch.setattr(
            market_module,
            "MessageBus",
            lambda: self._Bus(self._stale_tq_payload(), None),
        )

        result = await market_module.batch_quotes(
            user=None, symbols="rb", contract="rb2701", account_id=None
        )

        item = result["quotes"]["rb"]
        assert item["symbol"] == "rb"
        assert item["quality"] == "unavailable"
        assert item["available"] is False
        assert item["quote_unavailable_reason"] == "TQ_STALE"

    async def test_batch_quotes_keeps_unavailable_items_with_source_quality(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """§9.1：批量接口每项独立 source/quality，不可用也不能静默丢项。"""

        class _BatchBus:
            client = None

            async def get_quote_snapshot(self, _symbol: str):
                return None

            async def get_ctp_quote_snapshot(self, _account_id: int, _contract: str):
                return None

            async def close(self) -> None:
                return None

        async def _ctx(_user, _account_id):
            return 331, "LIVE"

        monkeypatch.setattr(market_module, "_resolve_quote_context", _ctx)
        monkeypatch.setattr(market_module, "MessageBus", _BatchBus)

        result = await market_module.batch_quotes(
            user=None, symbols="rb,cu", contract="rb2701", account_id=None
        )

        assert set(result["quotes"]) == {"rb", "cu"}
        for symbol, item in result["quotes"].items():
            assert item["symbol"] == symbol
            assert item["source"] == "ctp"
            assert item["quality"] == "unavailable"
            assert item["available"] is False
            assert item["last"] is None
            assert item["quote_unavailable_reason"] == "CTP_NO_TICK"
            assert item["change_pct"] is None


class TestResample:
    def test_resample_ohlcv_aggregation(self) -> None:
        resampled = parquet_store.resample_bars(_min1_df(), 5)
        assert len(resampled) == 2
        first = resampled.iloc[0]
        assert first["open"] == 3000.0
        assert first["high"] == 3015.0
        assert first["low"] == 2995.0
        assert first["close"] == 3013.0
        assert first["volume"] == 550.0
        assert first["interval_minutes"] == 5

    def test_append_dedupes_by_ts(self, tmp_path, monkeypatch) -> None:
        from datetime import datetime
        from decimal import Decimal

        from futures_trading.common.market_data_dto import Bar
        from futures_trading.common.types import Price, Quantity

        bars_root = tmp_path / "bars"
        bars_root.mkdir()
        monkeypatch.setattr(parquet_store, "DATA_ROOT", bars_root)

        def _bar(ts: str, close: float) -> Bar:
            return Bar(
                symbol="rb",
                interval_minutes=1,
                ts=datetime.fromisoformat(ts),
                open=Price(Decimal(str(close))),
                high=Price(Decimal(str(close + 2))),
                low=Price(Decimal(str(close - 2))),
                close=Price(Decimal(str(close))),
                volume=Quantity(Decimal("100")),
            )

        added = parquet_store.append_bars([_bar("2026-10-21T01:30:00", 3000)], "rb", "min1")
        assert added == 1
        added = parquet_store.append_bars([_bar("2026-10-21T01:30:00", 3005)], "rb", "min1")
        assert added == 0  # 同 ts 去重
        df = parquet_store.load_bars_df("rb", "min1")
        assert len(df) == 1
        assert df.iloc[0]["close"] == 3005.0  # 后到值覆盖
        added = parquet_store.append_bars([_bar("2026-10-21T01:31:00", 3010)], "rb", "min1")
        assert added == 1
        assert len(parquet_store.load_bars_df("rb", "min1")) == 2


class TestPrevSettlement:
    """F-92：昨结算 VWAP 必须按交易日窗口（含前一自然日夜盘）。"""

    @pytest.fixture(autouse=True)
    def _clear_cache(self) -> Iterator[None]:
        market_module._SETTLE_CACHE.clear()
        yield
        market_module._SETTLE_CACHE.clear()

    @staticmethod
    def _df(rows: list[tuple[str, float, float]]) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "ts": pd.to_datetime([r[0] for r in rows]),
                "close": [r[1] for r in rows],
                "volume": [r[2] for r in rows],
            }
        )

    def test_vwap_includes_previous_night_session(self, monkeypatch: pytest.MonkeyPatch) -> None:
        df = self._df(
            [
                ("2026-10-21 09:00", 1000.0, 1000.0),  # 前一自然日日盘——应排除
                ("2026-10-21 21:00", 4000.0, 100.0),  # 夜盘——应计入
                ("2026-10-21 22:59", 4000.0, 100.0),
                ("2026-10-22 09:00", 3000.0, 100.0),
                ("2026-10-22 14:59", 3000.0, 100.0),
            ]
        )
        monkeypatch.setattr(market_module, "load_bars_range", lambda *_a, **_k: df)

        # (4000*200 + 3000*200) / 400 = 3500；只算日盘会得到 3000
        assert market_module._prev_settlement("rb", "2026-10-22") == 3500.0

    def test_no_night_falls_back_to_day_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        df = self._df(
            [
                ("2026-10-22 09:00", 3000.0, 100.0),
                ("2026-10-22 14:59", 3000.0, 100.0),
            ]
        )
        monkeypatch.setattr(market_module, "load_bars_range", lambda *_a, **_k: df)

        assert market_module._prev_settlement("rb", "2026-10-22") == 3000.0

    def test_vwap_includes_bond_1515_close(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """国债 15:00–15:15 连续交易：窗口末端必须是 15:15，不能截在 15:00。"""
        df = self._df(
            [
                ("2026-10-22 09:00", 3000.0, 100.0),
                ("2026-10-22 15:00", 4000.0, 100.0),
                ("2026-10-22 15:14", 4000.0, 200.0),  # 15:00 后的国债尾盘
            ]
        )
        monkeypatch.setattr(market_module, "load_bars_range", lambda *_a, **_k: df)

        # (3000*100 + 4000*100 + 4000*200) / 400 = 3750；截在 15:00 会得到 3500
        assert market_module._prev_settlement("T", "2026-10-22") == 3750.0

    def test_cache_key_remains_prev_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
        df = self._df([("2026-10-22 09:00", 3000.0, 100.0)])
        calls = {"n": 0}

        def fake_load(*_a, **_k) -> pd.DataFrame:
            calls["n"] += 1
            return df

        monkeypatch.setattr(market_module, "load_bars_range", fake_load)

        assert market_module._prev_settlement("rb", "2026-10-22") == 3000.0
        assert market_module._prev_settlement("rb", "2026-10-22") == 3000.0
        assert calls["n"] == 1
        assert market_module._SETTLE_CACHE["rb"][0] == "2026-10-22"

        assert market_module._prev_settlement("rb", "2026-10-23") is None
        assert calls["n"] == 2


class TestLiquidityScore:
    """R-21：20 日成交额均值只作散户组评分，不再用来推导门槛六档。"""

    def _df(self, close: float, volume: float, days: int = 20) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "symbol": ["rb"] * days,
                "interval_minutes": [1440] * days,
                "ts": pd.to_datetime(
                    [f"2026-10-{day:02d}" for day in range(1, days + 1)]
                ),
                "close": [close] * days,
                "volume": [volume] * days,
            }
        )

    def test_average_turnover_uses_close_volume_multiplier(self) -> None:
        # 5000 × 100000 × 10 = 5e9，20 日均值不变。
        assert market_module._avg_turnover_20d(
            self._df(5000, 100000), Decimal("10")
        ) == Decimal("5000000000")

    def test_insufficient_or_missing_data_returns_none(self) -> None:
        assert market_module._avg_turnover_20d(None, Decimal("10")) is None
        assert market_module._avg_turnover_20d(self._df(5000, 100000, days=19), Decimal("10")) is None
        empty = pd.DataFrame({"ts": [], "close": [], "volume": []})
        assert market_module._avg_turnover_20d(empty, Decimal("10")) is None
        assert market_module._avg_turnover_20d(self._df(5000, 100000), Decimal("0")) is None

    def test_invalid_rows_do_not_break_list(self) -> None:
        df = self._df(5000, 100000)
        df.loc[0, "close"] = float("nan")
        # 19 个有效日 → None（不因 NaN 抛 500）。
        assert market_module._avg_turnover_20d(df, Decimal("10")) is None


# ---------------------------------------------------------------- CTP 手动查看


class _ManualViewRedis:
    """want hash 与控制消息的最小 Redis 替身。"""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.fail = False

    async def hgetall(self, key: str) -> dict[str, str]:
        if self.fail:
            raise RuntimeError("redis down")
        return dict(self.hashes.get(key, {}))

    async def hset(
        self,
        key: str,
        field: str | None = None,
        value: str | None = None,
        mapping: dict[str, str] | None = None,
    ) -> None:
        if self.fail:
            raise RuntimeError("redis down")
        target = self.hashes.setdefault(key, {})
        if mapping:
            target.update(mapping)
        if field is not None and value is not None:
            target[field] = value

    async def delete(self, key: str) -> None:
        self.hashes.pop(key, None)

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


class _ManualViewBus:
    def __init__(self, redis: _ManualViewRedis) -> None:
        self.client = redis
        self.redis = redis

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        await self.redis.publish(f"autotrade:{channel}", payload)

    async def close(self) -> None:
        return None


class _ManualViewSession:
    def __init__(self, accounts: dict[int, models.TradeAccount]) -> None:
        self._accounts = accounts

    async def get(self, model: Any, pk: Any) -> Any:
        assert model is models.TradeAccount
        return self._accounts.get(int(pk))


class _ManualViewDatabase:
    def __init__(self, accounts: dict[int, models.TradeAccount]) -> None:
        self._accounts = accounts

    @asynccontextmanager
    async def session(self) -> AsyncIterator[_ManualViewSession]:
        yield _ManualViewSession(self._accounts)


class _ManualViewAccounts:
    """AccountService 替身：只提供 active account 查询。"""

    def __init__(self, active: models.TradeAccount | None) -> None:
        self._active = active

    async def get_active_account(self, *, owner_id: int | None = None) -> Any:
        if self._active is None:
            return None
        if owner_id is not None and int(self._active.owner_id or 0) != int(owner_id):
            return None
        return self._active


def _manual_view_account_row(account_id: int, owner_id: int) -> models.TradeAccount:
    return models.TradeAccount(
        id=account_id,
        owner_id=owner_id,
        name=f"acct-{account_id}",
        broker_id="9999",
        environment="SIM",
        user_id=f"ctp-{account_id}",
        encrypted_password="x",
        app_id="",
        encrypted_auth_code="",
        md_front="tcp://md",
        trade_front="tcp://td",
    )


@pytest.fixture
def manual_view_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    redis = _ManualViewRedis()
    bus = _ManualViewBus(redis)
    accounts = {
        1: _manual_view_account_row(1, owner_id=1),
        7: _manual_view_account_row(7, owner_id=2),
    }
    monkeypatch.setattr(market_module, "MessageBus", lambda *_a, **_k: bus)
    monkeypatch.setattr(market_module, "database", _ManualViewDatabase(accounts))
    monkeypatch.setattr(
        market_module,
        "AccountService",
        lambda *_a, **_k: _ManualViewAccounts(accounts[1]),
    )
    return SimpleNamespace(redis=redis, bus=bus, accounts=accounts)


def _manual_view_user(*, user_id: int = 1, role: str = "user") -> SimpleNamespace:
    return SimpleNamespace(id=user_id, role=role, username=f"u{user_id}")


class TestCtpManualView:
    async def test_symbol_resolves_main_contract_and_publishes_subscribe(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu2701")

        result = await market_module.request_ctp_manual_view(
            market_module.ManualViewIn(symbol="cu"), _manual_view_user()
        )

        assert result["ok"] is True
        assert result["account_id"] == 1
        assert result["contract"] == "cu2701"
        assert result["source"] == "MANUAL_VIEW"
        assert result["ttl_seconds"] == 60
        assert result["to_subscribe"] == ["cu2701"]
        assert result["wanted"] == ["cu2701"]

        want = manual_view_env.redis.hashes["autotrade:md:ctp:want:1"]
        record = json.loads(want["cu2701"])
        assert record["sources"] == ["MANUAL_VIEW"]
        assert record["manual_view_until"] is not None
        assert manual_view_env.redis.published == [
            (
                "autotrade:md.ctp.subscribe",
                {"account_id": 1, "contracts": ["cu2701"], "reason": "MANUAL_VIEW"},
            )
        ]

    async def test_repeat_request_renews_without_duplicate_subscribe(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu2701")

        first = await market_module.request_ctp_manual_view(
            market_module.ManualViewIn(symbol="cu", ttl=30), _manual_view_user()
        )
        second = await market_module.request_ctp_manual_view(
            market_module.ManualViewIn(symbol="cu", ttl=30), _manual_view_user()
        )

        assert first["to_subscribe"] == ["cu2701"]
        assert second["to_subscribe"] == []
        assert second["ttl_seconds"] == 30
        assert second["expires_at"] >= first["expires_at"]
        assert len(manual_view_env.redis.published) == 1
        record = json.loads(
            manual_view_env.redis.hashes["autotrade:md:ctp:want:1"]["cu2701"]
        )
        assert record["sources"] == ["MANUAL_VIEW"]

    async def test_explicit_contract_normalizes_exchange_prefix(
        self, manual_view_env: SimpleNamespace
    ) -> None:
        result = await market_module.request_ctp_manual_view(
            market_module.ManualViewIn(contract="SHFE.cu2701"),
            _manual_view_user(),
        )

        assert result["symbol"] == "cu"
        assert result["contract"] == "cu2701"

    async def test_other_users_account_is_403(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu2701")

        with pytest.raises(HTTPException) as exc:
            await market_module.request_ctp_manual_view(
                market_module.ManualViewIn(symbol="cu", account_id=7),
                _manual_view_user(),
            )

        assert exc.value.status_code == 403

    async def test_admin_can_target_other_users_account(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu2701")

        result = await market_module.request_ctp_manual_view(
            market_module.ManualViewIn(symbol="cu", account_id=7),
            _manual_view_user(role="admin"),
        )

        assert result["account_id"] == 7
        assert "autotrade:md:ctp:want:7" in manual_view_env.redis.hashes

    async def test_missing_active_account_is_409(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            market_module, "AccountService", lambda *_a, **_k: _ManualViewAccounts(None)
        )

        with pytest.raises(HTTPException) as exc:
            await market_module.request_ctp_manual_view(
                market_module.ManualViewIn(symbol="cu"), _manual_view_user()
            )

        assert exc.value.status_code == 409

    async def test_unresolved_main_contract_is_409(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu9999")

        with pytest.raises(HTTPException) as exc:
            await market_module.request_ctp_manual_view(
                market_module.ManualViewIn(symbol="cu"), _manual_view_user()
            )

        assert exc.value.status_code == 409

    async def test_redis_failure_is_503(
        self, manual_view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(market_module, "resolve_main_contract", lambda _s: "cu2701")
        manual_view_env.redis.fail = True

        with pytest.raises(HTTPException) as exc:
            await market_module.request_ctp_manual_view(
                market_module.ManualViewIn(symbol="cu"), _manual_view_user()
            )

        assert exc.value.status_code == 503


class TestRollEvents:
    """B-5：换月事件查询（只读，RollBook + validated 文件，大小写兜底）。"""

    def _write(self, tmp_path, payload: dict, name: str = "roll_events_validated.json"):
        path = tmp_path / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _event(self) -> dict[str, object]:
        return {
            "ts": "2026-01-05T09:00:00+08:00",
            "old_contract": "rb2510",
            "new_contract": "rb2605",
            "old_price": "3500",
            "new_price": "3600",
            "source": "tq_daily",
            "verified": True,
        }

    @pytest.mark.asyncio
    async def test_returns_validated_events(self, tmp_path, monkeypatch) -> None:
        self._write(tmp_path, {"rb": [self._event()]})
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(
            _manual_view_user(), symbol="rb"
        )

        assert result["symbol"] == "rb"
        assert result["source"] == "roll_events_validated.json"
        assert result["available"] is True
        assert result["status"] == "OK"
        assert result["events"] == [
            {
                "ts": "2026-01-05T09:00:00+08:00",
                "old_contract": "rb2510",
                "new_contract": "rb2605",
                "old_price": 3500.0,
                "new_price": 3600.0,
                "source": "tq_daily",
                "verified": True,
            }
        ]

    @pytest.mark.asyncio
    async def test_uppercase_event_key_matches_lowercase_symbol(
        self, tmp_path, monkeypatch
    ) -> None:
        self._write(tmp_path, {"RB": [self._event()]})
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(
            _manual_view_user(), symbol="rb"
        )

        assert result["status"] == "OK"
        assert len(result["events"]) == 1
        assert result["events"][0]["old_contract"] == "rb2510"

    @pytest.mark.asyncio
    async def test_symbol_without_events_is_explicit_empty(
        self, tmp_path, monkeypatch
    ) -> None:
        self._write(tmp_path, {"hc": [self._event()]})
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(
            _manual_view_user(), symbol="rb"
        )

        assert result["available"] is True
        assert result["status"] == "NO_EVENT_DATA"
        assert result["events"] == []

    @pytest.mark.asyncio
    async def test_key_with_empty_events_is_not_ok(
        self, tmp_path, monkeypatch
    ) -> None:
        """有 symbol key 但 0 条事件：必须 NO_EVENT_IN_RANGE，不得称为 OK。"""
        self._write(tmp_path, {"rb": []})
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(
            _manual_view_user(), symbol="rb"
        )

        assert result["available"] is True
        assert result["status"] == "NO_EVENT_IN_RANGE"
        assert result["events"] == []

    @pytest.mark.asyncio
    async def test_invalid_file_returns_roll_data_invalid(
        self, tmp_path, monkeypatch
    ) -> None:
        path = tmp_path / "roll_events_validated.json"
        path.write_text("{not valid json", encoding="utf-8")
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(
            _manual_view_user(), symbol="rb"
        )

        assert result["source"] == "roll_events_validated.json"
        assert result["available"] is False
        assert result["status"] == "ROLL_DATA_INVALID"
        assert result["events"] == []
        assert result["message"]

    @pytest.mark.asyncio
    async def test_invalid_validated_does_not_fallback_to_raw(
        self, tmp_path, monkeypatch
    ) -> None:
        """validated 存在但损坏时 fail-closed，不能静默改用原始事件文件。"""
        (tmp_path / "roll_events_validated.json").write_text(
            "{not valid json", encoding="utf-8"
        )
        self._write(tmp_path, {"rb": [self._event()]}, name="roll_events.json")
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(
            _manual_view_user(), symbol="rb"
        )

        assert result["source"] == "roll_events_validated.json"
        assert result["status"] == "ROLL_DATA_INVALID"
        assert result["events"] == []

    @pytest.mark.asyncio
    async def test_missing_file_returns_no_roll_data(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)

        result = await market_module.list_roll_events(
            _manual_view_user(), symbol="rb"
        )

        assert result["source"] is None
        assert result["available"] is False
        assert result["status"] == "NO_ROLL_DATA"
        assert result["events"] == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("symbol", ["", "   ", "x" * 33])
    async def test_invalid_symbol_is_422(self, symbol: str, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(market_module, "DATA_ROOT", tmp_path)
        with pytest.raises(HTTPException) as exc:
            await market_module.list_roll_events(_manual_view_user(), symbol=symbol)
        assert exc.value.status_code == 422
