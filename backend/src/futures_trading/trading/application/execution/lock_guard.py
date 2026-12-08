"""应用层禁止锁仓（决策 B / Wave 1-A W1-10）。

规则：已有反向持仓时拒绝开反向仓（继续锁定敞口），必须先平；平仓不受限。
- 手动单入口：manual_order.py 在投递前调用，转 409；
- 策略单入口：trade_gateway 的 _AccountRouter 在执行前调用；
- 持仓判断优先柜台快照（trade_gateway 写 Redis），缺失时回退本地 trades 投影。

不做柜台双向持仓模型改造（NG-05）；这里只做应用层报单前拦截。
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select

from ....common.settings import settings
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import Order as OrderRow
from ...infrastructure.persistence.models import Trade
from .projections import DerivedPosition, project_account_trades

logger = logging.getLogger(__name__)

# 柜台持仓快照状态（P1-8）：ok=可信；missing=完全没有快照；unreliable=快照
# 存在但 ok=false/损坏（对账失败、写入不完整），不能当权威。
SNAPSHOT_OK = "ok"
SNAPSHOT_MISSING = "missing"
SNAPSHOT_UNRELIABLE = "unreliable"


class LockedPositionError(RuntimeError):
    """应用层拒绝锁仓（反向开仓）。"""


def _dec(value: object) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return Decimal("0")


def _direction(value: object) -> str:
    text = str(value or "0").upper()
    return "SHORT" if text in {"1", "3", "SHORT", "SELL", "S"} else "LONG"


def _opposite(direction: str) -> str:
    return "SHORT" if str(direction).upper() == "LONG" else "LONG"


async def broker_positions(account_id: int) -> tuple[list[dict[str, Any]], str]:
    """读取柜台持仓快照（Redis，trade_gateway 写）。

    返回 ``(positions, state)``：
    - ``ok``：快照存在且 ``payload["ok"] == true``，可作权威；
    - ``missing``：没有快照/Redis 不可用，调用方可回退本地投影（须标记来源不可靠）；
    - ``unreliable``：快照存在但 ``ok=false`` 或格式损坏——不得回退或当权威，
      锁仓检查必须 fail-closed（P1-8）。
    """
    import redis.asyncio as redis  # noqa: PLC0415 - 仅本函数需要

    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        raw = await client.get(f"{settings.redis_key_prefix}:trade:broker_positions:{account_id}")
        if not raw:
            return [], SNAPSHOT_MISSING
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("柜台持仓快照损坏（account=%s），视为不可靠", account_id)
            return [], SNAPSHOT_UNRELIABLE
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            logger.warning(
                "柜台持仓快照不可信（account=%s ok=%s），锁仓检查将 fail-closed",
                account_id,
                payload.get("ok") if isinstance(payload, dict) else "invalid",
            )
            return list(payload.get("positions") or []) if isinstance(payload, dict) else [], SNAPSHOT_UNRELIABLE
        return list(payload.get("positions") or []), SNAPSHOT_OK
    except Exception:  # noqa: BLE001 - Redis 不可用 → 没有快照（回退本地）
        return [], SNAPSHOT_MISSING
    finally:
        await client.aclose()


async def local_positions(account_id: int) -> list[DerivedPosition]:
    """从本地 trades 投影账户级净持仓（跨策略实例）。

    账号归属与 ``trading._load_trade_dicts`` 同口径：``coalesce(Trade.account_id,
    Order.account_id)``；成交行账号缺失/不一致时按订单账号归属。
    """
    async with database.session() as session:
        stmt = (
            select(Trade, OrderRow)
            .join(OrderRow, Trade.order_pk == OrderRow.id)
            .where(func.coalesce(Trade.account_id, OrderRow.account_id) == account_id)
            .order_by(Trade.ts)
        )
        rows = (await session.execute(stmt)).all()
    trades: list[dict[str, object]] = [
        {
            "instance_id": order.instance_id,
            "account_id": (
                trade.account_id if trade.account_id is not None else order.account_id
            ),
            "contract": order.contract,
            "symbol": order.symbol,
            "direction": order.direction,
            "offset": order.offset,
            "quantity": str(trade.quantity),
            "price": str(trade.price),
            "ts": trade.ts.isoformat(),
        }
        for trade, order in rows
    ]
    return list(project_account_trades(trades).positions)


async def ensure_no_locked_position(
    *,
    account_id: int | None,
    contract: str,
    direction: object,
    offset: object,
) -> None:
    """反向开仓检查；offset 非 OPEN 或 account_id 缺失时直接放行。"""
    if account_id is None or str(offset).upper() != "OPEN":
        return
    target = str(direction).upper()
    opposite = _opposite(target)
    broker_rows, state = await broker_positions(int(account_id))
    if state == SNAPSHOT_UNRELIABLE:
        # 快照存在但不可信（对账失败/写入不完整）：无法判断真实反向持仓，
        # 反向开仓必须 fail-closed，不得拿不可靠快照当权威（P1-8）。
        raise LockedPositionError(
            f"柜台持仓快照不可靠（对账未通过或数据不完整），无法校验锁仓，"
            f"已拒绝 {contract} 开仓；请等待对账恢复后重试"
        )
    quantity = Decimal("0")
    if state == SNAPSHOT_OK:
        for row in broker_rows:
            if str(row.get("InstrumentID", "")) != contract:
                continue
            if _direction(row.get("PosiDirection") or row.get("Direction")) != opposite:
                continue
            quantity += _dec(row.get("Position"))
    else:
        # 完全缺失才回退本地投影；记录来源不可靠，便于排查外部终端持仓盲区。
        logger.warning(
            "柜台持仓快照缺失（account=%s），锁仓检查回退本地 trades 投影，"
            "外部终端持仓可能不可见（来源不可靠）",
            account_id,
        )
        for position in await local_positions(int(account_id)):
            if position.contract != contract or position.direction != opposite:
                continue
            quantity += position.quantity
    if quantity > 0:
        source = "柜台" if state == SNAPSHOT_OK else "本地（来源不可靠）"
        raise LockedPositionError(
            f"禁止锁仓：{contract} 已有反向持仓 {format(quantity.normalize(), 'f')} 手"
            f"（{opposite}，{source}），需先平"
        )


__all__ = [
    "LockedPositionError",
    "SNAPSHOT_MISSING",
    "SNAPSHOT_OK",
    "SNAPSHOT_UNRELIABLE",
    "broker_positions",
    "ensure_no_locked_position",
    "local_positions",
]
