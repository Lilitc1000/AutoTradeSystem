"""行情 API 测试（P1）：品种列表 / K 线重采样 / 快照回落。

bars/quote 的 Parquet 读写用 tmp_path 打补丁（不碰 repo/data）；
无 PG 依赖（market 路由不查库）。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pandas as pd
import pytest

from futures_trading.trading.infrastructure import parquet_store
from futures_trading.trading.router import market as market_module

pytestmark = pytest.mark.asyncio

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
    monkeypatch.setattr(market_module, "list_symbols", parquet_store.list_symbols)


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


class TestBars:
    async def test_day_bars_from_parquet(self, fake_store: None, tmp_path) -> None:
        parquet_store.save_bars(_day_df(), "rb", "day")
        result = await market_module.get_bars(symbol="rb", interval="day", limit=10)
        assert result["source"] == "parquet"
        assert len(result["bars"]) == 5
        assert result["bars"][-1]["close"] == 2950.0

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

    async def test_unknown_symbol_400(self, fake_store: None, tmp_path) -> None:
        from fastapi import HTTPException

        with pytest.raises(HTTPException, match="未知品种"):
            await market_module.get_bars(symbol="zz", interval="day", limit=10)


class TestInstruments:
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


class TestQuote:
    async def test_quote_fallback_to_day_bars(self, fake_store: None, tmp_path, monkeypatch) -> None:
        parquet_store.save_bars(_day_df(), "rb", "day")

        class _FakeBus:
            async def get_quote_snapshot(self, symbol: str):
                return None

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        result = await market_module.get_quote(symbol="rb")
        assert result["live"] is False
        assert result["last"] == 2950.0
        assert result["prev_close"] == 2940.0
        assert result["change_pct"] == round(10 / 2940 * 100, 2)
        assert result["bids"] == []

    async def test_quote_live_snapshot(self, fake_store: None, tmp_path, monkeypatch) -> None:
        snapshot = {
            "symbol": "rb",
            "ts": datetime(2026, 10, 21, 6, 0, tzinfo=UTC).isoformat(),
            "last": "3079",
            "prev_close": "3067",
            "bids": [["3078", "50"], ["3077", "30"]],
            "asks": [["3080", "20"]],
        }

        class _FakeBus:
            async def get_quote_snapshot(self, symbol: str):
                return snapshot

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        result = await market_module.get_quote(symbol="rb")
        assert result["live"] is True
        assert result["last"] == "3079"
        assert result["bids"] == [["3078", "50"], ["3077", "30"]]

    async def test_quote_no_data_404(self, fake_store: None, tmp_path, monkeypatch) -> None:
        from fastapi import HTTPException

        class _FakeBus:
            async def get_quote_snapshot(self, symbol: str):
                return None

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        with pytest.raises(HTTPException, match="暂无任何行情数据"):
            await market_module.get_quote(symbol="rb")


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

        from futures_trading.common.types import Price, Quantity
        from futures_trading.trading.application.dtos import Bar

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
