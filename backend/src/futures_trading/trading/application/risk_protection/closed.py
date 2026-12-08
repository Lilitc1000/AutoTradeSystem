"""保护单平仓投影（G-01-E3-C1）。

按执行器 ``signal_id=protective-<id>`` 精确归集本保护单已平量与父单剩余可
保护量，并提供残留订单查询。投影不完整时返回 ``None``/原因，调用方必须
fail-closed，不得用账户总持仓或其它批次成交代替。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import Order, Trade


async def _closed_quantity(session: Any, protective_id: str) -> Decimal:
    total = (
        await session.execute(
            select(func.coalesce(func.sum(Trade.quantity), 0))
            .select_from(Trade)
            .join(Order, Trade.order_pk == Order.id)
            .where(
                Order.signal_id == f"protective-{protective_id}",
                Order.offset.in_(("CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY")),
            )
        )
    ).scalar_one()
    return Decimal(str(total or 0))


async def _closed_projection_state(
    session: Any, protective_id: str
) -> tuple[Decimal, Decimal]:
    """本保护单平仓成交投影：(trades 汇总, 订单累计成交量汇总)。

    前者是账本权威；后者来自订单回报/快照。若前者小于后者，说明有成交
    未补拉（skipped/歧义），此时不能用“父单成交量 - 已平量”自动 rearm。
    """
    signal_id = f"protective-{protective_id}"
    closed_offsets = ("CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY")
    trade_total = await _closed_quantity(session, protective_id)
    order_total = (
        await session.execute(
            select(func.coalesce(func.sum(Order.filled_quantity), 0)).where(
                Order.signal_id == signal_id,
                Order.offset.in_(closed_offsets),
            )
        )
    ).scalar_one()
    return trade_total, Decimal(str(order_total or 0))


async def protective_closed_quantity(
    protective_id: str, *, db_session: AsyncSession | None = None
) -> Decimal:
    """该保护单触发后已平仓的成交量（按执行器 signal_id 精确归集）。

    同一账户/合约可能有多个批次同时持仓；只有 ``signal_id =
    protective-{protective_id}`` 的成交属于本保护单，不能用账户总持仓或
    其它批次的成交量代替。
    """
    if db_session is not None:
        return await _closed_quantity(db_session, protective_id)
    async with database.session() as session:
        return await _closed_quantity(session, protective_id)


async def protective_parent_remaining(
    protective_id: str,
    parent_order_id: str | None,
    *,
    db_session: AsyncSession | None = None,
) -> tuple[Decimal | None, str | None]:
    """本保护单剩余可保护量 = 父单累计成交量 - 本单已平量。

    返回 ``(remaining, reason)``；``remaining is None`` 表示无法可信计算
    （无父单、父单不存在、成交投影不完整等），调用方不得自动 rearm。
    """

    async def _resolve(session: Any) -> tuple[Decimal | None, str | None]:
        if not parent_order_id:
            return None, "保护单缺少父订单，无法确认本单剩余量"
        parent = (
            await session.execute(
                select(Order).where(Order.order_id == parent_order_id)
            )
        ).scalar_one_or_none()
        if parent is None:
            return None, f"父订单 {parent_order_id} 不存在"
        if parent.offset != "OPEN":
            return None, f"父订单 {parent_order_id} 不是开仓单"
        filled = Decimal(str(parent.filled_quantity or 0))
        if filled <= 0:
            return None, f"父订单 {parent_order_id} 累计成交量为 0"
        projected = (
            await session.execute(
                select(func.coalesce(func.sum(Trade.quantity), 0)).where(
                    Trade.order_pk == parent.id
                )
            )
        ).scalar_one()
        projected = Decimal(str(projected or 0))
        if projected < filled:
            return (
                None,
                f"父订单成交投影不完整（filled={filled} trades={projected}）",
            )
        closed, closed_reported = await _closed_projection_state(
            session, protective_id
        )
        if closed < closed_reported:
            return (
                None,
                f"本单平仓成交投影不完整（trades={closed} 订单累计={closed_reported}）",
            )
        if closed > filled:
            return (
                None,
                f"本单已平量 {closed} 超过父单累计成交量 {filled}",
            )
        return filled - closed, None

    if db_session is not None:
        return await _resolve(db_session)
    async with database.session() as session:
        return await _resolve(session)


async def list_residual_protective_orders(
    protective_id: str, *, db_session: AsyncSession | None = None
) -> list[Order]:
    """本保护单仍处于活动状态的残留订单（PENDING/SUBMITTED/PARTIAL）。"""

    async def _resolve(session: Any) -> list[Order]:
        return list(
            (
                await session.execute(
                    select(Order)
                    .where(
                        Order.signal_id == f"protective-{protective_id}",
                        Order.status.in_(("PENDING", "SUBMITTED", "PARTIAL")),
                    )
                    .order_by(Order.id)
                )
            )
            .scalars()
            .all()
        )

    if db_session is not None:
        return await _resolve(db_session)
    async with database.session() as session:
        return await _resolve(session)
