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
            "ts": pd.to_datetime(
                [datetime.combine(day, datetime.min.time()).replace(hour=14, minute=55)]
            ),
            "open": [3500.0],
            "high": [3506.0],
            "low": [3498.0],
            "close": [close],
            "volume": [volume],
        }
    )


def loader_for(
    one: pd.DataFrame, derived: pd.DataFrame
) -> Callable[[str, str], pd.DataFrame | None]:
    """只提供 1m/5m 的 loader（其它周期返回 None）。"""

    def load(_symbol: str, interval: str) -> pd.DataFrame | None:
        if interval == "1m":
            return one
        if interval == "5m":
            return derived
        return None

    return load
