"""沙箱 worker 协议：Bar 与成交回报的 JSON 转换（父子进程共用）。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from futures_trading.common.order_contract import Direction, Offset

from ..common.market_data_dto import Bar
from ..common.types import Price, Quantity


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
        # F-82：三态透传；None 表示实时 payload 缺失字段（非终态）。
        "final": bar.final,
        # tick 兜底的暂定终态：策略运行时必须忽略（等 TQ final）
        "provisional": bar.provisional,
        # day 缺首根的 partial forming：只展示，不得落盘/驱动策略
        "partial": bar.partial,
    }


def bar_from_payload(payload: dict[str, Any]) -> Bar:
    final = payload.get("final")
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
        # 缺字段 → None（fail-closed 非终态）；只有 JSON true/false 才是显式状态。
        final=final if isinstance(final, bool) else None,
        provisional=bool(payload.get("provisional", False)),
        partial=bool(payload.get("partial", False)),
    )


class FillOrder:
    """成交回报还原的轻量订单（只保留持仓投影需要的字段）。

    M1：``filled_quantity`` 字段语义在这里是**本笔**成交量（用 payload
    ``quantity``），``avg_fill_price`` 是**本笔**成交价（用 payload
    ``price``）——持仓增减必须按本笔，不能用订单累计量重复加仓。
    """

    def __init__(self, payload: dict[str, Any]) -> None:
        self.contract = str(payload.get("contract", ""))
        self.symbol = "".join(ch for ch in self.contract if not ch.isdigit())
        self.direction = Direction(str(payload.get("direction", "LONG")))
        self.offset = Offset(str(payload.get("offset", "OPEN")))
        self.filled_quantity = int(
            Decimal(str(payload.get("quantity") or payload.get("filled_quantity", "0")))
        )
        price = payload.get("price") or payload.get("avg_fill_price")
        self.avg_fill_price = Decimal(str(price)) if price else None
        self.status = str(payload.get("status", ""))
        # 柜台成交唯一号，用于策略 runtime 去重（重连重发/重复回报）。
        self.trade_id = str(payload.get("trade_id") or "").strip() or None


__all__ = ["FillOrder", "bar_from_payload", "bar_to_payload"]
