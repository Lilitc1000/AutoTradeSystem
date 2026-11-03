"""沙箱 worker 协议：Bar 与成交回报的 JSON 转换（父子进程共用）。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from .common.types import Price, Quantity
from .trading.application.dtos import Bar
from .trading.domain.model.order import Direction, Offset


def bar_to_payload(bar: Bar) -> dict[str, Any]:
    return {
        "symbol": bar.symbol,
        "interval_minutes": bar.interval_minutes,
        "ts": bar.ts.isoformat(),
        "open": str(bar.open),
        "high": str(bar.high),
        "low": str(bar.low),
        "close": str(bar.close),
        "volume": str(bar.volume),
        "open_interest": str(bar.open_interest),
        "contract": bar.contract,
    }


def bar_from_payload(payload: dict[str, Any]) -> Bar:
    return Bar(
        symbol=str(payload["symbol"]),
        interval_minutes=int(payload["interval_minutes"]),
        ts=datetime.fromisoformat(str(payload["ts"])),
        open=Price(Decimal(str(payload["open"]))),
        high=Price(Decimal(str(payload["high"]))),
        low=Price(Decimal(str(payload["low"]))),
        close=Price(Decimal(str(payload["close"]))),
        volume=Quantity(Decimal(str(payload["volume"]))),
        open_interest=Quantity(Decimal(str(payload.get("open_interest", 0)))),
        contract=str(payload.get("contract", "")),
    )


class FillOrder:
    """成交回报还原的轻量订单（只保留持仓投影需要的字段）。"""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.contract = str(payload.get("contract", ""))
        self.symbol = "".join(ch for ch in self.contract if not ch.isdigit())
        self.direction = Direction(str(payload.get("direction", "LONG")))
        self.offset = Offset(str(payload.get("offset", "OPEN")))
        self.filled_quantity = int(
            Decimal(str(payload.get("filled_quantity", payload.get("quantity", "0"))))
        )
        avg = payload.get("avg_fill_price")
        self.avg_fill_price = Decimal(str(avg)) if avg else None
        self.status = str(payload.get("status", ""))


__all__ = ["FillOrder", "bar_from_payload", "bar_to_payload"]
