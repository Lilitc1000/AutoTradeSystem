"""行情 API 测试（P1）：品种列表 / K 线重采样 / 快照回落。

bars/quote 的 Parquet 读写用 tmp_path 打补丁（不碰 repo/data）；
无 PG 依赖（market 路由不查库）。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from datetime import time as dtime

import pandas as pd
import pytest

from futures_trading.trading.infrastructure.market_data import (
    parquet_store,
)
from futures_trading.trading.router import market as market_module

from ._market_router_support import (
    _5m_df,
    _day_df,
    _intraday_df,
    _liquidity_day_df,
)
from ._market_router_support import (
    fake_store as fake_store,
)
from ._market_router_support import (
    manual_view_env as manual_view_env,
)
from ._market_router_support import (
    monday_now as monday_now,
)

# 固定“盘中”时钟：行情质量依赖真实时间，非交易时段会被判成 closed，
# 使选源/回落用例随运行时刻漂移。统一把 payload ts 与 reader 的 now 钉在
# 2026-11-16（周一）10:00 的 rb 日盘时段。
_FIXED_QUOTE_NOW = datetime(2026, 11, 16, 10, 0)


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

    async def test_rest_returns_tick_source_and_provisional(self, fake_store: None, tmp_path) -> None:
        """1m 末根 tick 行 REST 可见（source=tick, provisional=true, final=true）。"""
        frame = _intraday_df([("2026-11-10 14:58", 3499.0), ("2026-11-10 14:59", 3500.0)])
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


class TestBarsPagination:
    """``before`` 向更早历史分页 + ``has_more``（day / 直接分钟 / 5m 重采样三路径）。"""

    async def test_without_before_keeps_tail_and_reports_has_more(self, fake_store: None, tmp_path) -> None:
        """不传 before：保持原有 tail 行为，仅新增 has_more。"""
        parquet_store.save_bars(_liquidity_day_df(days=20), "rb", "day")

        result = await market_module.get_bars(symbol="rb", interval="day", limit=10)

        assert result["source"] == "parquet"
        assert len(result["bars"]) == 10
        # 仍是“最新 10 根”，时间正序
        assert result["bars"][0]["ts"].startswith("2026-09-11")
        assert result["bars"][-1]["ts"].startswith("2026-09-20")
        assert result["has_more"] is True  # 更早还有 10 根

    async def test_day_before_pages_to_older_bars(self, fake_store: None, tmp_path) -> None:
        """day 路径：严格早于 before 的最后 limit 根，has_more 正确。"""
        parquet_store.save_bars(_liquidity_day_df(days=20), "rb", "day")

        first_page = await market_module.get_bars(
            symbol="rb", interval="day", limit=10, before=pd.Timestamp("2026-09-11T00:00:00")
        )
        assert first_page["source"] == "parquet"
        assert [bar["ts"][:10] for bar in first_page["bars"]] == [f"2026-09-{day:02d}" for day in range(1, 11)]
        assert first_page["has_more"] is False

        older_page = await market_module.get_bars(
            symbol="rb", interval="day", limit=10, before=pd.Timestamp("2026-09-16T00:00:00")
        )
        assert [bar["ts"][:10] for bar in older_page["bars"]] == [f"2026-09-{day:02d}" for day in range(6, 16)]
        assert older_page["has_more"] is True

        empty_page = await market_module.get_bars(
            symbol="rb", interval="day", limit=10, before=pd.Timestamp("2026-09-01T00:00:00")
        )
        assert empty_page["bars"] == []
        assert empty_page["has_more"] is False

    async def test_direct_minute_before_pages_to_older_bars(self, fake_store: None, tmp_path) -> None:
        """直接分钟 parquet：before 分页不改变字段契约。"""
        rows = [
            (stamp.strftime("%Y-%m-%d %H:%M:%S"), 3000.0 + index)
            for index, stamp in enumerate(pd.date_range("2026-10-20 09:30", periods=15, freq="1min"))
        ]
        parquet_store.save_bars(_intraday_df(rows), "rb", "1m")

        latest = await market_module.get_bars(symbol="rb", interval="1m", limit=10)
        assert latest["source"] == "parquet-1m"
        assert len(latest["bars"]) == 10
        assert latest["bars"][0]["ts"].startswith("2026-10-20T09:35")
        assert latest["bars"][-1]["ts"].startswith("2026-10-20T09:44")
        assert latest["has_more"] is True

        older = await market_module.get_bars(
            symbol="rb", interval="1m", limit=10, before=pd.Timestamp("2026-10-20T09:40:00")
        )
        assert [bar["ts"] for bar in older["bars"]] == [
            (pd.Timestamp("2026-10-20 09:30") + pd.Timedelta(minutes=offset)).isoformat() for offset in range(10)
        ]
        assert older["has_more"] is False

    async def test_5m_fallback_resample_before_pages_consistently(self, fake_store: None, tmp_path) -> None:
        """5m fallback：先全量重采样再分页，边界桶与最新页一致。"""
        rows = [
            (stamp.strftime("%Y-%m-%d %H:%M:%S"), 3000.0 + index)
            for index, stamp in enumerate(pd.date_range("2026-10-20 09:30", periods=60, freq="5min"))
        ]
        parquet_store.save_bars(_intraday_df(rows, interval_minutes=5), "rb", "5m")

        latest = await market_module.get_bars(symbol="rb", interval="15m", limit=10)
        assert latest["source"] == "parquet-5m-fallback"
        assert len(latest["bars"]) == 10
        assert latest["bars"][0]["ts"].startswith("2026-10-20T12:00")
        assert latest["bars"][-1]["ts"].startswith("2026-10-20T14:15")
        assert latest["has_more"] is True

        older = await market_module.get_bars(
            symbol="rb", interval="15m", limit=10, before=pd.Timestamp("2026-10-20T12:00:00")
        )
        assert [bar["ts"] for bar in older["bars"]] == [
            (pd.Timestamp("2026-10-20 09:30") + pd.Timedelta(minutes=15 * offset)).isoformat() for offset in range(10)
        ]
        assert older["has_more"] is False

    async def test_around_centers_target_and_keeps_after_bars(self, fake_store: None, tmp_path) -> None:
        """around 按 bar 序号居中：成交后仍有一半页 K 线，不靠时间偏移。"""
        parquet_store.save_bars(_liquidity_day_df(days=20), "rb", "day")

        result = await market_module.get_bars(
            symbol="rb",
            interval="day",
            limit=10,
            around=datetime(2026, 9, 10, 0, 0),
        )

        assert [bar["ts"][:10] for bar in result["bars"]] == [f"2026-09-{day:02d}" for day in range(5, 15)]
        assert result["has_more"] is True

    async def test_around_before_mutually_exclusive(self, fake_store: None, tmp_path) -> None:
        from fastapi import HTTPException

        parquet_store.save_bars(_day_df(), "rb", "day")
        with pytest.raises(HTTPException, match="不能同时使用"):
            await market_module.get_bars(
                symbol="rb",
                interval="day",
                limit=10,
                before=datetime(2026, 10, 3),
                around=datetime(2026, 10, 2),
            )

    async def test_before_with_timezone_is_rejected(self, fake_store: None, tmp_path) -> None:
        """before 必须 naive 本地时间；带时区拒绝 422，不做隐式转换。"""
        from fastapi import HTTPException

        parquet_store.save_bars(_day_df(), "rb", "day")

        with pytest.raises(HTTPException) as exc_info:
            await market_module.get_bars(
                symbol="rb",
                interval="day",
                limit=10,
                before=datetime(2026, 10, 3, tzinfo=UTC),
            )
        assert exc_info.value.status_code == 422
        assert "naive" in str(exc_info.value.detail)

        with pytest.raises(HTTPException) as around_exc:
            await market_module.get_bars(
                symbol="rb",
                interval="day",
                limit=10,
                around=datetime(2026, 10, 2, tzinfo=UTC),
            )
        assert around_exc.value.status_code == 422
        assert "around" in str(around_exc.value.detail)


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

    async def test_monday_forming_includes_friday_night(self, fake_store: None, tmp_path) -> None:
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

    async def test_monday_forming_includes_post_midnight_night(self, fake_store: None, tmp_path) -> None:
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

    async def test_forming_day_bar_starts_from_day_session_after_holiday(self, fake_store: None, tmp_path) -> None:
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

    async def test_no_night_symbol_forming_starts_at_cffex_open(self, fake_store: None, tmp_path) -> None:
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

    async def test_missing_window_first_bar_returns_partial_forming(self, fake_store: None, tmp_path) -> None:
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

    async def test_backfilled_day_row_is_final_and_not_replaced_by_forming(self, fake_store: None, tmp_path) -> None:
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
        parquet_store.save_bars(_intraday_df([("2026-11-16T09:00:00", 510.0)]), "rb", "1m")
        load_calls: list[tuple[str, str]] = []
        range_calls: list[tuple[str, str, datetime, datetime]] = []
        real_load = market_module.load_bars_df
        real_range = market_module.load_bars_range

        def _spy_load(symbol: str, interval: str) -> pd.DataFrame | None:
            load_calls.append((symbol, interval))
            return real_load(symbol, interval)

        def _spy_range(symbol: str, interval: str, start: datetime, end: datetime) -> pd.DataFrame | None:
            range_calls.append((symbol, interval, start, end))
            return real_range(symbol, interval, start, end)

        monkeypatch.setattr(market_module, "load_bars_df", _spy_load)
        monkeypatch.setattr(market_module, "load_bars_range", _spy_range)

        await market_module.list_instruments()

        assert all(interval != "1m" for _symbol, interval in load_calls)
        one_min_ranges = [call for call in range_calls if call[1] == "1m"]
        assert one_min_ranges
        # 只读交易日窗口（最长周五夜盘→周一 15:00 约 2.75 天），不再固定 15 天
        assert all(end - start <= timedelta(days=4) for _symbol, _interval, start, end in one_min_ranges)
        # 当日序列必须命中目标交易日窗口（而非 now-15d 的大窗口）
        target = market_module.trading_day_start(monday_now.to_pydatetime())
        today_window = market_module.day_window("rb", target)
        assert any((start, end) == today_window for symbol, _interval, start, end in one_min_ranges if symbol == "rb")

    async def test_today_series_reads_only_target_day_then_previous(
        self, fake_store: None, tmp_path, monday_now: pd.Timestamp, monkeypatch
    ) -> None:
        """目标窗口无数据时只回退上一交易日窗口，绝不读 15 天全窗口。"""
        parquet_store.save_bars(_intraday_df([("2026-11-13T09:00:00", 900.0)]), "rb", "1m")
        target = market_module.trading_day_start(monday_now.to_pydatetime())
        previous = market_module.previous_trading_day(target.date())
        target_window = market_module.day_window("rb", target)
        prev_window = market_module.day_window("rb", datetime.combine(previous, dtime.min))
        calls: list[tuple[datetime, datetime]] = []
        real_range = market_module.load_bars_range

        def _spy(symbol: str, interval: str, start: datetime, end: datetime) -> pd.DataFrame | None:
            if symbol == "rb" and interval == "1m":
                calls.append((start, end))
            return real_range(symbol, interval, start, end)

        monkeypatch.setattr(market_module, "load_bars_range", _spy)

        closes, _stamps, day_start, _has_night = market_module._today_series("rb", target)

        assert closes == [900.0]  # 目标窗口空 → 上一交易日日盘
        assert day_start == "2026-11-13"
        assert calls == [target_window, prev_window]

    async def test_today_series_excludes_pre_holiday_night(self, fake_store: None, tmp_path, monkeypatch) -> None:
        """长假前最后交易日晚无夜盘：节后首日窗口从 09:00 起，脏夜盘不得进入。"""
        monkeypatch.setattr(market_module, "_now", lambda: pd.Timestamp("2026-10-08 10:00:00"))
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
        monkeypatch.setattr(market_module, "_now", lambda: pd.Timestamp("2026-10-01 10:00:00"))
        parquet_store.save_bars(_intraday_df([("2026-09-30T09:00:00", 3300.0)]), "rb", "1m")

        result = await market_module.list_instruments()
        rb = next(item for item in result["instruments"] if item["symbol"] == "rb")

        assert rb["today_closes"] == [3300.0]
        assert rb["day_start"].startswith("2026-09-30")

    async def test_trading_day_boundary_2020_vs_2100(self, fake_store: None, tmp_path, monkeypatch) -> None:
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

        monkeypatch.setattr(market_module, "_now", lambda: pd.Timestamp("2026-11-16 20:30:00"))
        before = await market_module.list_instruments()
        rb_before = next(i for i in before["instruments"] if i["symbol"] == "rb")
        assert rb_before["today_closes"] == [100.0]
        assert rb_before["day_start"].startswith("2026-11-16")

        market_module._clear_today_series_cache()
        monkeypatch.setattr(market_module, "_now", lambda: pd.Timestamp("2026-11-16 21:00:00"))
        after = await market_module.list_instruments()
        rb_after = next(i for i in after["instruments"] if i["symbol"] == "rb")
        assert rb_after["today_closes"] == [200.0]
        assert rb_after["day_start"].startswith("2026-11-17")

    async def test_today_series_cache_hit_and_expiry(
        self, fake_store: None, tmp_path, monday_now: pd.Timestamp, monkeypatch
    ) -> None:
        """TTL 内重复请求只读一次 Parquet；过期后重新读取。"""
        parquet_store.save_bars(_intraday_df([("2026-11-16T09:00:00", 510.0)]), "rb", "1m")
        target = market_module.trading_day_start(monday_now.to_pydatetime())
        calls = {"n": 0}
        real_range = market_module.load_bars_range

        def _spy(symbol: str, interval: str, start: datetime, end: datetime) -> pd.DataFrame | None:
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

    async def test_today_series_cache_separates_symbol(self, fake_store: None, tmp_path) -> None:
        """缓存 key 含品种：不同品种同一交易日不得串数据。"""
        parquet_store.save_bars(_intraday_df([("2026-11-16T09:00:00", 100.0)], symbol="rb"), "rb", "1m")
        parquet_store.save_bars(_intraday_df([("2026-11-16T09:00:00", 500.0)], symbol="cu"), "cu", "1m")
        target = market_module.trading_day_start(pd.Timestamp("2026-11-16 10:00:00").to_pydatetime())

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

    async def test_instruments_expose_threshold_groups_and_retail_default(self, fake_store: None, tmp_path) -> None:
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

    async def test_instruments_without_score_are_unknown(self, fake_store: None, tmp_path) -> None:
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
