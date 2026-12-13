"""行情 API 测试共享固定时钟、Parquet 桩与手动查看替身。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

from futures_trading.trading.infrastructure.market_data import (
    parquet_store,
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


BARS = [
    # 09:30-09:34 五分钟序列（分钟）
    ("2026-10-20T09:30:00", 3000, 3010, 2995, 3005, 100),
    ("2026-10-20T09:31:00", 3005, 3008, 3000, 3002, 110),
    ("2026-10-20T09:32:00", 3002, 3006, 2998, 3004, 90),
    ("2026-10-20T09:33:00", 3004, 3012, 3003, 3010, 130),
    ("2026-10-20T09:34:00", 3010, 3015, 3008, 3013, 120),
    ("2026-10-20T09:35:00", 3013, 3016, 3011, 3012, 80),
]
