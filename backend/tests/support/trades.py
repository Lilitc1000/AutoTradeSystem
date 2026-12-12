"""交易账本测试共享构造：一条已成交订单 + 对应成交行。

只做数据装配，不提交事务；调用方在自己的 ``session`` 内使用，
可继续追加 ``DailyPnl`` 等关联行。订单/成交的 owner 维度（``account_id``）
同时写入两表，保持 P1 投影口径。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from futures_trading.trading.infrastructure.persistence import models


async def seed_filled_order(
    session: Any,
    *,
    account_id: int | None,
    instance_id: str,
    order_id: str,
    idempotency_key: str,
    trade_id: str | None = None,
    ts: datetime,
    quantity: str = "1",
    price: str = "3000",
    contract: str = "rb2701",
    symbol: str = "rb",
    direction: str = "LONG",
    offset: str = "OPEN",
) -> None:
    """落一条 FILLED 订单及其成交行（不 commit，由调用方事务统一提交）。"""
    order = models.Order(
        order_id=order_id,
        idempotency_key=idempotency_key,
        account_id=account_id,
        instance_id=instance_id,
        contract=contract,
        symbol=symbol,
        direction=direction,
        offset=offset,
        quantity=Decimal(quantity),
        price_type="LIMIT",
        limit_price=Decimal(price),
        status="FILLED",
        filled_quantity=Decimal(quantity),
        avg_fill_price=Decimal(price),
    )
    session.add(order)
    await session.flush()
    trade = models.Trade(
        order_pk=order.id,
        account_id=account_id,
        quantity=Decimal(quantity),
        price=Decimal(price),
        ts=ts,
    )
    if trade_id is not None:
        trade.trade_id = trade_id
    session.add(trade)
