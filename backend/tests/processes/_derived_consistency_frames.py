"""一致性测试共享 frame/loader 构造器（避免各测试重复拼 OHLCV 样本）。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta

import pandas as pd

TRADING_DAY = date(2026, 11, 6)


def one_minute_frame(
    *,
    day: date = TRADING_DAY,
    close: float = 3505.0,
    volume: float = 10.0,
    count: int = 5,
) -> pd.DataFrame:
    """构造 14:55 起的 N 根 1m 样本（最后一根 close/volume 可调）。"""
    start = datetime.combine(day, datetime.min.time()).replace(hour=14, minute=55)
    return pd.DataFrame(
        {
            "ts": pd.to_datetime([start + timedelta(minutes=i) for i in range(count)]),
            "open": [3500.0 + i for i in range(count)],
            "high": [3502.0 + i for i in range(count)],
            "low": [3498.0 + i for i in range(count)],
            "close": [close if i == count - 1 else 3501.0 + i for i in range(count)],
            "volume": [volume for _ in range(count)],
        }
    )


def derived_frame(
    *,
    day: date = TRADING_DAY,
    close: float = 3505.0,
    volume: float = 50.0,
) -> pd.DataFrame:
    """构造单根 5m 派生样本（14:55 桶）。"""
    return pd.DataFrame(
        {
            "ts": pd.to_datetime([datetime.combine(day, datetime.min.time()).replace(hour=14, minute=55)]),
            "open": [3500.0],
            "high": [3506.0],
            "low": [3498.0],
            "close": [close],
            "volume": [volume],
        }
    )


def loader_for(one: pd.DataFrame, derived: pd.DataFrame) -> Callable[[str, str], pd.DataFrame | None]:
    """只提供 1m/5m 的 loader（其它周期返回 None）。"""

    def load(_symbol: str, interval: str) -> pd.DataFrame | None:
        if interval == "1m":
            return one
        if interval == "5m":
            return derived
        return None

    return load


def bucket_one_minute_frame() -> pd.DataFrame:
    """09:00–11:30（剔除 10:15–10:29 小节休息）+ 14:55–14:59 的 1m 样本。"""
    stamps: list[datetime] = []
    for start, end in (
        (datetime(2026, 11, 6, 9, 0), datetime(2026, 11, 6, 10, 15)),
        (datetime(2026, 11, 6, 10, 30), datetime(2026, 11, 6, 11, 30)),
        (datetime(2026, 11, 6, 14, 55), datetime(2026, 11, 6, 15, 0)),
    ):
        cursor = start
        while cursor < end:
            stamps.append(cursor)
            cursor += timedelta(minutes=1)
    return pd.DataFrame(
        {
            "ts": pd.to_datetime(stamps),
            "open": [3500.0 + index * 0.1 for index in range(len(stamps))],
            "high": [3501.0 + index * 0.1 for index in range(len(stamps))],
            "low": [3499.0 + index * 0.1 for index in range(len(stamps))],
            "close": [3500.5 + index * 0.1 for index in range(len(stamps))],
            "volume": [10.0] * len(stamps),
        }
    )


def bucket_derived_frame(one: pd.DataFrame) -> pd.DataFrame:
    """按 1m 完整桶生成全部派生周期行（与 build 的 OHLCV 口径一致）。"""
    from futures_trading.processes.derived_consistency import DERIVED_INTERVALS
    from futures_trading.trading.infrastructure.market_data.bar_aggregation import (
        bucket_start,
        expected_minutes,
    )

    rows: list[dict[str, object]] = []
    ts_values = pd.to_datetime(one["ts"])
    for interval, minutes in DERIVED_INTERVALS.items():
        buckets = ts_values.map(lambda value, size=minutes: bucket_start(value.to_pydatetime(), size))
        for bucket in sorted(set(buckets)):
            group = one.loc[buckets == bucket]
            expected = expected_minutes("rb", bucket, bucket + timedelta(minutes=minutes))
            actual = set(pd.to_datetime(group["ts"]).dt.to_pydatetime())
            if not expected or expected - actual:
                continue
            rows.append(
                {
                    "interval": interval,
                    "ts": bucket,
                    "open": float(group.iloc[0]["open"]),
                    "high": float(group["high"].max()),
                    "low": float(group["low"].min()),
                    "close": float(group.iloc[-1]["close"]),
                    "volume": float(group["volume"].sum()),
                    # 正常定稿派生行来源：非 tick 才允许清 dirty（P0）。
                    "source": "tq",
                }
            )
    return pd.DataFrame(rows)


def bucket_loaders(one: pd.DataFrame, derived: pd.DataFrame):
    """1m/派生 loader：派生按 interval 拆分，1m 按区间下推。"""

    def loader(_symbol: str, interval: str) -> pd.DataFrame | None:
        if interval == "1m":
            return one
        subset = derived[derived["interval"] == interval]
        return None if subset.empty else subset.drop(columns=["interval"])

    def range_loader(_symbol: str, interval: str, start: datetime, end: datetime) -> pd.DataFrame | None:
        assert interval == "1m"
        stamps = pd.to_datetime(one["ts"])
        return one[(stamps >= start) & (stamps < end)]

    return loader, range_loader
