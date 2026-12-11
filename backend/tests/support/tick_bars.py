"""tick / 1m bar 测试构造器（tq_stream tick final 测试共用）。

放在 tests/support 而非各测试文件内，避免同一 helper 在多个测试模块重复定义
（ratchet test-helpers 只减不增）。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from futures_trading.common.market_data_dto import Bar, Tick
from futures_trading.common.types import Price, Quantity


def make_tick(
    ts: datetime, price: str = "3500", volume: int = 1000, oi: int = 500
) -> Tick:
    """构造一笔 rb tick（价格/量/持仓均为 Decimal）。"""
    return Tick(
        symbol="rb",
        ts=ts,
        last_price=Price(Decimal(price)),
        volume=Quantity(Decimal(volume)),
        open_interest=Quantity(Decimal(oi)),
    )


def make_minute_bar(
    ts: datetime,
    close: int = 3500,
    *,
    volume: int = 10,
    oi: int = 500,
    symbol: str = "rb",
    final: bool = True,
) -> Bar:
    """构造一根 1m final（测试用；OHLC 与 close 保持简单单调关系）。"""
    return Bar(
        symbol=symbol,
        interval_minutes=1,
        ts=ts,
        open=Price(Decimal(str(close - 1))),
        high=Price(Decimal(str(close + 1))),
        low=Price(Decimal(str(close - 2))),
        close=Price(Decimal(str(close))),
        volume=Quantity(Decimal(volume)),
        open_interest=Quantity(Decimal(oi)),
        contract=f"{symbol}2701",
        final=final,
    )


__all__ = ["make_minute_bar", "make_tick"]
