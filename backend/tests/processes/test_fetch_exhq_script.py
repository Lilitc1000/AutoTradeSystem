"""fetch_exhq 脚本测试（F-91）：--only-today 分钟线按交易日窗口过滤。

不连 ExHq：分页取数用 fixture 替代；只验证 normalize 后的过滤窗口。
"""

from __future__ import annotations

import pandas as pd
import pytest

from futures_trading.trading.domain.model.instrument import is_contract_of
from scripts.data import fetch_exhq


def _bar(day: int, hour: int, minute: int, price: float) -> dict:
    """ExHq 原始 bar（分钟戳为 END 时刻，夜盘日期按 TDX 交易日归属）。"""
    return {
        "year": 2026,
        "month": 10,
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


class TestOnlyTodayTradingDayWindow:
    def test_minute_keeps_previous_night_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """10-22 交易日：保留 10-21 21:00 起夜盘，排除 10-21 日盘。"""
        bars = [
            _bar(21, 9, 1, 3000),  # 10-21 日盘 —— 应排除
            _bar(22, 21, 1, 3100),  # 10-21 夜盘（TDX 归属 10-22）—— 应保留
            _bar(22, 9, 1, 3200),  # 10-22 日盘 —— 应保留
        ]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(None, "rb", "1m", only_today=True, max_bars=100)

        assert df is not None
        ts = list(pd.to_datetime(df["ts"]))
        assert pd.Timestamp("2026-10-21 21:00") in ts
        assert pd.Timestamp("2026-10-22 09:00") in ts
        assert pd.Timestamp("2026-10-21 09:00") not in ts

    def test_day_still_uses_natural_day_normalize(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """日线保持既有 normalize 行为：只留最新自然日。"""
        bars = [_bar(21, 15, 0, 3000), _bar(22, 15, 0, 3100)]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(None, "rb", "day", only_today=True, max_bars=100)

        assert df is not None
        assert list(pd.to_datetime(df["ts"])) == [pd.Timestamp("2026-10-22 00:00")]

    def test_window_skips_weekend_for_friday_night(self) -> None:
        """周五夜盘归属下周一：窗口起点必须是周五 21:00，而非周日 21:00。"""
        start = fetch_exhq._latest_trading_day_start(
            pd.Series([pd.Timestamp("2026-10-23 22:00")])
        )
        assert start == pd.Timestamp("2026-10-23 21:00")


class TestContractNormalization:
    """F-105：ExHq 落盘 contract 统一小写，L7/L8 保留 L 标识。"""

    def test_l8_contract_lowercase(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bars = [_bar(22, 9, 1, 3200)]
        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", lambda *_a, **_k: bars)

        df = fetch_exhq.fetch_one(None, "rb", "1m", only_today=False, max_bars=100)

        assert df is not None
        assert set(df["contract"]) == {"rbl8"}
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


class TestOnlyTodayMaxBarsFloor:
    def test_minute_backfill_with_400_bars_keeps_night_open(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """backfill 传 400 根也不能截掉 21:00 首根夜盘（F-91：单日可 >400 根）。"""
        bars = _full_trading_day_bars()
        assert len(bars) > 400

        def fake_paged(_api, _category, _market, _code, max_bars: int) -> list[dict]:
            # 模拟服务器只返回最新 max_bars 根（升序序列的尾部）
            return bars[-max_bars:] if len(bars) > max_bars else list(bars)

        monkeypatch.setattr(fetch_exhq, "_fetch_bars_paged", fake_paged)

        df = fetch_exhq.fetch_one(None, "rb", "1m", only_today=True, max_bars=400)

        assert df is not None
        ts = list(pd.to_datetime(df["ts"]))
        assert pd.Timestamp("2026-10-21 21:00") in ts  # 最早夜盘未被 tail 截掉
        assert pd.Timestamp("2026-10-22 14:59") in ts
        assert len(df) > 400
        assert pd.Timestamp("2026-10-21 09:00") not in ts  # 前一日日盘仍被过滤
