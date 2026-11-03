"""成交落库协程（P1）：trade.fill → PG orders/trades。

为什么需要：实盘链路此前只把成交应用到 strategy_core 内存组合，PG 的
orders/trades 表无人写——持仓表、成交明细、账户摘要全部无数据源。
本协程消费 trade.fill（单一交易出口广播），把成交投影落库；持仓/账户
一律从 trades 推导（projections.py），双写不一致无从发生。

已知边界（P1 接受，文档注明）：
- trade.fill 是 Redis pub/sub——api_dashboard 停机期间的成交会丢失
  （对账补齐走 CTP ReqQryOrder，属后续升级）；
- fill 的 ts 只有 "HH:MM:SS"（CTP TradeTime）——按当天日期补齐，
  夜盘 21:00 后的成交归当日 wall-clock，今夕划分由 projections
  的 21:00 交易日界处理。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import Order, Trade
from .protective_order_service import upsert_bracket_from_fill

logger = logging.getLogger(__name__)


def _dec(value: object) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return Decimal("0")


_BEIJING = ZoneInfo("Asia/Shanghai")


def _parse_fill_ts(value: object) -> datetime:
    """ "HH:MM:SS"（CTP 北京时间）→ 今天该时刻的 UTC aware datetime。

    注意：CTP TradeTime 是北京时间，不能直接 tzinfo=UTC（会整体偏 +8h，
    夜盘/日盘归属都错）。日期用**北京时间**取当天，避免 00:00-08:00
    （UTC 仍是前一天）时补错日期。解析失败 → now。
    """
    text = str(value or "")
    now = datetime.now(_BEIJING)
    try:
        parsed = datetime.strptime(text, "%H:%M:%S")
    except ValueError:
        return datetime.now(UTC)
    return parsed.replace(year=now.year, month=now.month, day=now.day, tzinfo=_BEIJING).astimezone(UTC)


class FillWriter:
    """消费 trade.fill → upsert orders + append trades。"""

    def __init__(self, bus: MessageBus | None = None) -> None:
        self._bus = bus or MessageBus()

    async def run(self) -> None:
        logger.info("成交落库协程启动（trade.fill → PG）")
        try:
            async for _channel, payload in self._bus.subscribe("trade.fill"):
                try:
                    await self.persist(payload)
                except Exception as exc:  # noqa: BLE001  # 单条失败不杀死协程
                    logger.warning("成交落库失败: %s payload=%s", exc, payload)
        finally:
            await self._bus.close()

    async def persist(self, fill: dict[str, object]) -> bool:
        """落一条成交；缺 order_id 的 payload 跳过（返回 False）。"""
        order_id = str(fill.get("order_id") or "")
        if not order_id:
            return False
        contract = str(fill.get("contract") or "")
        symbol = str(fill.get("symbol") or "".join(ch for ch in contract if not ch.isdigit()))
        direction = str(fill.get("direction") or "LONG")
        offset = str(fill.get("offset") or "OPEN")
        filled = _dec(fill.get("filled_quantity") or fill.get("quantity"))
        price = _dec(fill.get("price"))
        commission = _dec(fill.get("commission"))
        avg = _dec(fill.get("avg_fill_price")) or price
        status = str(fill.get("status") or "FILLED")
        instance_id = str(fill.get("instance_id") or "manual")
        raw_account_id = fill.get("account_id")
        account_id = int(str(raw_account_id)) if raw_account_id not in (None, "") else None
        raw_stop = fill.get("stop_loss_price")
        raw_take = fill.get("take_profit_price")
        stop_loss = Decimal(str(raw_stop)) if raw_stop not in (None, "") else None
        take_profit = Decimal(str(raw_take)) if raw_take not in (None, "") else None
        trailing_mode = str(fill.get("trailing_mode") or "NONE")
        raw_trail = fill.get("trail_distance")
        trail_distance = Decimal(str(raw_trail)) if raw_trail not in (None, "") else None

        async with database.session() as session:
            existing = (await session.execute(select(Order).where(Order.order_id == order_id))).scalars().one_or_none()
            if existing is None:
                existing = Order(
                    order_id=order_id,
                    idempotency_key=f"fill:{order_id}",
                    account_id=account_id,
                    instance_id=instance_id,
                    signal_id=(str(fill["signal_id"]) if fill.get("signal_id") else None),
                    contract=contract,
                    symbol=symbol,
                    direction=direction,
                    offset=offset,
                    quantity=filled,
                    price_type="LIMIT",
                    limit_price=price if price > 0 else None,
                    status=status,
                    filled_quantity=filled,
                    avg_fill_price=avg if avg > 0 else None,
                )
                session.add(existing)
                await session.flush()
            else:
                if account_id is not None:
                    existing.account_id = account_id
                existing.status = status
                existing.filled_quantity = filled
                existing.quantity = max(existing.quantity, filled)
                if avg > 0:
                    existing.avg_fill_price = avg
            session.add(
                Trade(
                    order_pk=existing.id,
                    quantity=filled,
                    price=price,
                    commission=commission,
                    ts=_parse_fill_ts(fill.get("ts")),
                )
            )
        if account_id is not None and offset == "OPEN":
            await upsert_bracket_from_fill(
                parent_order_id=order_id,
                account_id=account_id,
                instance_id=instance_id,
                contract=contract,
                symbol=symbol,
                direction=direction,
                quantity=filled,
                stop_loss_price=stop_loss,
                take_profit_price=take_profit,
                trailing_mode=trailing_mode,
                trail_distance=trail_distance,
            )
        return True


__all__ = ["FillWriter"]
