"""行情 API 测试（P1）：品种列表 / K 线重采样 / 快照回落。

bars/quote 的 Parquet 读写用 tmp_path 打补丁（不碰 repo/data）；
无 PG 依赖（market 路由不查库）。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal

import pandas as pd
import pytest

from futures_trading.trading.infrastructure import parquet_store
from futures_trading.trading.router import market as market_module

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

    async def test_instruments_expose_threshold_groups_and_retail_default(
        self, fake_store: None, tmp_path
    ) -> None:
        """R-20/R-21：三组对外值 + 旧六档兼容 + 散户组默认选择。"""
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
        assert rb["liquidity_tier"] == "HIGH"

        # 50 万门槛组不参与排名、不默认，旧字段映射 TIER_500K。
        gate = items["IF"]
        assert gate["liquidity_group"] == "GATE_500K"
        assert gate["liquidity_group_label"] == "50 万门槛"
        assert gate["retail_rank"] is None
        assert gate["retail_grade"] is None
        assert gate["retail_reason"] == "NOT_ELIGIBLE"
        assert gate["default_selected"] is False
        assert gate["liquidity_tier"] == "TIER_500K"

        # 10 万门槛组同理，旧字段映射 TIER_100K。
        gate_100 = items["i"]
        assert gate_100["liquidity_group"] == "GATE_100K"
        assert gate_100["liquidity_tier"] == "TIER_100K"
        assert gate_100["default_selected"] is False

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

    async def test_instruments_legacy_tier_still_six_values(
        self, fake_store: None, tmp_path
    ) -> None:
        """旧前端兼容：liquidity_tier 仍是六档之一；数据不足为 UNKNOWN。"""
        parquet_store.save_bars(_day_df("rb"), "rb", "day")  # 仅 5 日 → 无评分
        result = await market_module.list_instruments()
        allowed = {"HIGH", "MEDIUM", "TIER_100K", "TIER_500K", "LOW", "UNKNOWN"}
        for item in result["instruments"]:
            assert item["liquidity_tier"] in allowed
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
            client = None  # 不注入 capability；reader 走默认 F80-B 原因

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
        snapshot = {
            "symbol": "rb",
            "contract": "SHFE.rb2701",
            "source": "tq",
            "ts": datetime.now().isoformat(),
            "last": "3079",
            "pre_settlement": "3067",
            "pre_close": "3000",
            "bids": [["3078", "50"], ["3077", "30"]],
            "asks": [["3080", "20"]],
        }

        class _FakeBus:
            client = None  # 不注入 capability；reader 走默认 F80-B 原因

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
            client = None  # 不注入 capability；reader 走默认 F80-B 原因

            async def get_quote_snapshot(self, symbol: str):
                return None

            async def close(self) -> None:
                return None

        monkeypatch.setattr(market_module, "MessageBus", _FakeBus)
        with pytest.raises(HTTPException, match="暂无任何行情数据"):
            await market_module.get_quote(user=None, symbol="rb")


class TestQuoteSourceSelection:
    """F80-B：LIVE 只读 CTP、不回落 TQ；SIM 读 TQ（整体选源，不拼接字段）。"""

    @staticmethod
    def _tq_payload(*, last: str = "3000", contract: str = "SHFE.rb2701") -> dict:
        return {
            "symbol": "rb",
            "contract": contract,
            "source": "tq",
            "ts": datetime.now().isoformat(),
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
            "ts": datetime.now().isoformat(),
            "last": last,
            "pre_settlement": "3900",
            "bids": [["3999", "7"]],
            "asks": [["4001", "8"]],
        }

    class _Bus:
        def __init__(self, tq: dict | None, ctp: dict | None) -> None:
            self.tq = tq
            self.ctp = ctp
            self.client = None  # 不注入 capability（F80-B 选源断言）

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

    async def test_batch_quotes_keeps_unavailable_items_with_source_quality(
        self, fake_store: None, tmp_path, monkeypatch
    ) -> None:
        """F80 §9.1：批量接口每项独立 source/quality，不可用也不能静默丢项。"""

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
        monkeypatch.setattr(market_module, "load_bars_df", lambda *_a, **_k: df)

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
        monkeypatch.setattr(market_module, "load_bars_df", lambda *_a, **_k: df)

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
        monkeypatch.setattr(market_module, "load_bars_df", lambda *_a, **_k: df)

        # (3000*100 + 4000*100 + 4000*200) / 400 = 3750；截在 15:00 会得到 3500
        assert market_module._prev_settlement("T", "2026-10-22") == 3750.0

    def test_cache_key_remains_prev_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
        df = self._df([("2026-10-22 09:00", 3000.0, 100.0)])
        calls = {"n": 0}

        def fake_load(*_a, **_k) -> pd.DataFrame:
            calls["n"] += 1
            return df

        monkeypatch.setattr(market_module, "load_bars_df", fake_load)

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
