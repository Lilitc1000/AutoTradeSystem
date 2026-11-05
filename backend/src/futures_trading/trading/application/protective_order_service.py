"""平台级保护单服务（M4-G-1：表/状态机/API）。

保护单只减仓；止损与止盈共用同一状态机。执行触发由 trade_gateway 后续接入，
本模块先保证归属、触发价、数量、移动止损参数和状态合法。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.errors import ValidationError
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    Order,
    ProtectiveOrder,
    StrategyInstance,
    Trade,
    TradeAccount,
)

KINDS = ("STOP_LOSS", "TAKE_PROFIT")
STATUSES = ("ARMED", "TRIGGERED", "EXECUTING", "FILLED", "CANCELLED", "REJECTED")
TRAILING_MODES = ("NONE", "TICKS", "PERCENT", "ATR")
ACTIVE_STATUSES = ("ARMED", "TRIGGERED", "EXECUTING")


def _fmt(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _view(row: ProtectiveOrder) -> dict[str, Any]:
    return {
        "id": row.id,
        "protective_id": row.protective_id,
        "owner_id": row.owner_id,
        "account_id": row.account_id,
        "instance_id": row.instance_id,
        "parent_order_id": row.parent_order_id,
        "contract": row.contract,
        "symbol": row.symbol,
        "position_direction": row.position_direction,
        "kind": row.kind,
        "trigger_price": _fmt(row.trigger_price),
        "trigger_when": row.trigger_when,
        "quantity": _fmt(row.quantity),
        "trailing_mode": row.trailing_mode,
        "trail_distance": _fmt(row.trail_distance),
        "trail_reference": _fmt(row.trail_reference),
        "oco_group": row.oco_group,
        "status": row.status,
        "created_by": row.created_by,
        "triggered_at": row.triggered_at.isoformat() if row.triggered_at else None,
        "executed_order_id": row.executed_order_id,
        "error": row.error,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _trigger_when(position_direction: str, kind: str) -> str:
    if position_direction == "LONG":
        return "LTE" if kind == "STOP_LOSS" else "GTE"
    return "GTE" if kind == "STOP_LOSS" else "LTE"


def _validate(
    *,
    position_direction: str,
    kind: str,
    trigger_price: Decimal,
    quantity: Decimal,
    trailing_mode: str,
    trail_distance: Decimal | None,
) -> None:
    if position_direction not in {"LONG", "SHORT"}:
        raise ValidationError("position_direction 必须是 LONG/SHORT")
    if kind not in KINDS:
        raise ValidationError(f"kind 必须是 {KINDS}")
    if trigger_price <= 0:
        raise ValidationError("trigger_price 必须为正")
    if quantity <= 0:
        raise ValidationError("quantity 必须为正")
    if trailing_mode not in TRAILING_MODES:
        raise ValidationError(f"trailing_mode 必须是 {TRAILING_MODES}")
    if trailing_mode != "NONE" and kind != "STOP_LOSS":
        raise ValidationError("移动止损只能用于 STOP_LOSS")
    if trailing_mode == "ATR":
        raise ValidationError("ATR 移动止损暂未实现，请使用 TICKS/PERCENT")
    if trailing_mode != "NONE" and (trail_distance is None or trail_distance <= 0):
        raise ValidationError("启用移动止损时 trail_distance 必须为正")


async def _account(session: Any, account_id: int, owner_id: int, is_admin: bool) -> TradeAccount:
    account = cast(TradeAccount | None, await session.get(TradeAccount, account_id))
    if account is None:
        raise KeyError(f"交易账号 {account_id} 不存在")
    if not is_admin and account.owner_id != owner_id:
        raise KeyError(f"交易账号 {account_id} 不存在")
    return account


async def create_protective_order(
    *,
    account_id: int,
    contract: str,
    symbol: str,
    position_direction: str,
    kind: str,
    trigger_price: Decimal,
    quantity: Decimal,
    owner_id: int,
    is_admin: bool = False,
    instance_id: str | None = None,
    parent_order_id: str | None = None,
    trailing_mode: str = "NONE",
    trail_distance: Decimal | None = None,
    oco_group: str | None = None,
    created_by: str = "system",
) -> dict[str, Any]:
    contract = str(contract).strip()
    symbol = str(symbol).strip() or "".join(ch for ch in contract if not ch.isdigit())
    if not contract:
        raise ValidationError("合约不能为空")
    _validate(
        position_direction=position_direction,
        kind=kind,
        trigger_price=trigger_price,
        quantity=quantity,
        trailing_mode=trailing_mode,
        trail_distance=trail_distance,
    )
    async with database.session() as session:
        account = await _account(session, account_id, owner_id, is_admin)
        if instance_id:
            instance = (
                await session.execute(
                    select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
                )
            ).scalar_one_or_none()
            if instance is None or (not is_admin and instance.owner_id != owner_id):
                raise ValidationError(f"策略实例 {instance_id} 不属于当前用户")
        row = ProtectiveOrder(
            protective_id=f"po-{uuid4().hex[:12]}",
            owner_id=int(account.owner_id or owner_id),
            account_id=account_id,
            instance_id=instance_id,
            parent_order_id=parent_order_id,
            contract=contract,
            symbol=symbol,
            position_direction=position_direction,
            kind=kind,
            trigger_price=trigger_price,
            trigger_when=_trigger_when(position_direction, kind),
            quantity=quantity,
            trailing_mode=trailing_mode,
            trail_distance=trail_distance,
            oco_group=oco_group,
            status="ARMED",
            created_by=created_by,
        )
        session.add(row)
        await session.flush()
        session.add(
            AuditLog(
                action="protective.create",
                actor=created_by,
                detail={"protective_id": row.protective_id, "account_id": account_id, "kind": kind},
            )
        )
        return _view(row)


async def list_protective_orders(
    *,
    owner_id: int,
    is_admin: bool = False,
    account_id: int | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    async with database.session() as session:
        stmt = select(ProtectiveOrder).order_by(ProtectiveOrder.id.desc())
        if not is_admin:
            stmt = stmt.where(ProtectiveOrder.owner_id == owner_id)
        if account_id is not None:
            if not is_admin:
                await _account(session, account_id, owner_id, False)
            stmt = stmt.where(ProtectiveOrder.account_id == account_id)
        if status:
            stmt = stmt.where(ProtectiveOrder.status == status.upper())
        rows = (await session.execute(stmt)).scalars().all()
        return [_view(row) for row in rows]


async def _get(session: Any, protective_id: int, owner_id: int, is_admin: bool) -> ProtectiveOrder:
    row = cast(ProtectiveOrder | None, await session.get(ProtectiveOrder, protective_id))
    if row is None or (not is_admin and row.owner_id != owner_id):
        raise KeyError(f"保护单 {protective_id} 不存在")
    return row


async def cancel_protective_order(
    protective_id: int, *, owner_id: int, is_admin: bool = False, actor: str = "system"
) -> dict[str, Any]:
    async with database.session() as session:
        row = await _get(session, protective_id, owner_id, is_admin)
        if row.status != "ARMED":
            raise ValidationError(f"保护单状态 {row.status} 不能撤销")
        row.status = "CANCELLED"
        row.updated_at = datetime.now(UTC)
        session.add(
            AuditLog(
                action="protective.cancel",
                actor=actor,
                detail={"protective_id": row.protective_id, "account_id": row.account_id},
            )
        )
        await session.flush()
        return _view(row)


async def update_protective_order(
    protective_id: int,
    *,
    owner_id: int,
    is_admin: bool = False,
    trigger_price: Decimal | None = None,
    quantity: Decimal | None = None,
    trailing_mode: str | None = None,
    trail_distance: Decimal | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    async with database.session() as session:
        row = await _get(session, protective_id, owner_id, is_admin)
        if row.status != "ARMED":
            raise ValidationError(f"保护单状态 {row.status} 不能修改")
        next_price = row.trigger_price if trigger_price is None else trigger_price
        next_qty = row.quantity if quantity is None else quantity
        next_mode = row.trailing_mode if trailing_mode is None else trailing_mode
        next_distance = row.trail_distance if trail_distance is None else trail_distance
        _validate(
            position_direction=row.position_direction,
            kind=row.kind,
            trigger_price=next_price,
            quantity=next_qty,
            trailing_mode=next_mode,
            trail_distance=next_distance,
        )
        if row.trailing_mode != "NONE":
            if row.position_direction == "LONG" and next_price < row.trigger_price:
                raise ValidationError("多头移动止损只能上移")
            if row.position_direction == "SHORT" and next_price > row.trigger_price:
                raise ValidationError("空头移动止损只能下移")
        row.trigger_price = next_price
        row.quantity = next_qty
        row.trailing_mode = next_mode
        row.trail_distance = next_distance
        row.trigger_when = _trigger_when(row.position_direction, row.kind)
        row.updated_at = datetime.now(UTC)
        session.add(
            AuditLog(
                action="protective.update",
                actor=actor,
                detail={"protective_id": row.protective_id, "account_id": row.account_id},
            )
        )
        await session.flush()
        return _view(row)


async def _upsert_bracket(
    session: AsyncSession,
    *,
    parent_order_id: str,
    account_id: int,
    instance_id: str | None,
    contract: str,
    symbol: str,
    direction: str,
    quantity: Decimal,
    stop_loss_price: Decimal | None,
    take_profit_price: Decimal | None,
    trailing_mode: str,
    trail_distance: Decimal | None,
    quantity_by_kind: Mapping[str, Decimal] | None = None,
) -> None:
    account = cast(TradeAccount | None, await session.get(TradeAccount, account_id))
    if account is None or account.owner_id is None:
        return
    if trailing_mode not in TRAILING_MODES:
        trailing_mode = "NONE"
    if trailing_mode != "NONE" and stop_loss_price is None:
        trailing_mode = "NONE"
    oco_group = parent_order_id if stop_loss_price is not None and take_profit_price is not None else None
    for kind, price in (("STOP_LOSS", stop_loss_price), ("TAKE_PROFIT", take_profit_price)):
        if price is None:
            continue
        # P1-2：保护单数量语义 = 剩余保护量。resync 重建时可传入按
        # “父单累计成交量 - 该保护单已平量”算出的分 kind 数量，避免把
        # 部分平仓重武装后的剩余量又覆盖回父单累计成交量。
        kind_quantity = quantity
        if quantity_by_kind is not None:
            kind_quantity = quantity_by_kind.get(kind, quantity)
        if kind_quantity <= 0:
            continue
        existing = (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.parent_order_id == parent_order_id,
                    ProtectiveOrder.kind == kind,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.status == "ARMED":
                existing.quantity = kind_quantity
                existing.updated_at = datetime.now(UTC)
            continue
        session.add(
            ProtectiveOrder(
                protective_id=f"po-{uuid4().hex[:12]}",
                owner_id=int(account.owner_id or 0),
                account_id=account_id,
                instance_id=instance_id if instance_id and instance_id != "manual" else None,
                parent_order_id=parent_order_id,
                contract=contract,
                symbol=symbol,
                position_direction=direction,
                kind=kind,
                trigger_price=price,
                trigger_when=_trigger_when(direction, kind),
                quantity=kind_quantity,
                trailing_mode=trailing_mode if kind == "STOP_LOSS" else "NONE",
                trail_distance=trail_distance if kind == "STOP_LOSS" else None,
                oco_group=oco_group,
                status="ARMED",
                created_by="system",
            )
        )


async def upsert_bracket_from_fill(
    *,
    parent_order_id: str,
    account_id: int,
    instance_id: str | None,
    contract: str,
    symbol: str,
    direction: str,
    quantity: Decimal,
    stop_loss_price: Decimal | None,
    take_profit_price: Decimal | None,
    trailing_mode: str = "NONE",
    trail_distance: Decimal | None = None,
    db_session: AsyncSession | None = None,
    quantity_by_kind: Mapping[str, Decimal] | None = None,
) -> None:
    """成交后按父订单创建/更新止损、止盈保护单。

    保护单数量语义是**剩余保护量**：FillWriter 传父单累计成交量（尚无
    保护单/无平仓时等价）；resync 重建时传“父单累计成交量 - 已平量”，
    可通过 ``quantity_by_kind`` 按 kind 分别指定，避免把部分平仓量加回。

    ``db_session`` 传入时复用调用方事务：FillWriter 让成交落库与保护单创建
    原子提交，避免“成交成功但保护单静默丢失”（P1-10）。不传则保持旧行为，
    自开事务（API/其它调用方兼容）。
    """
    if quantity <= 0 or (stop_loss_price is None and take_profit_price is None):
        return
    values = {
        "parent_order_id": parent_order_id,
        "account_id": account_id,
        "instance_id": instance_id,
        "contract": contract,
        "symbol": symbol,
        "direction": direction,
        "quantity": quantity,
        "stop_loss_price": stop_loss_price,
        "take_profit_price": take_profit_price,
        "trailing_mode": trailing_mode,
        "trail_distance": trail_distance,
        "quantity_by_kind": quantity_by_kind,
    }
    if db_session is not None:
        await _upsert_bracket(db_session, **values)
        return
    async with database.session() as session:
        await _upsert_bracket(session, **values)


async def advance_trailing_stop(
    protective_id: int, *, last_price: Decimal, tick_size: Decimal
) -> dict[str, Any] | None:
    """按最新价推进移动止损；只允许止损朝有利方向移动。"""
    async with database.session() as session:
        row = cast(ProtectiveOrder | None, await session.get(ProtectiveOrder, protective_id))
        if row is None or row.status != "ARMED" or row.trailing_mode == "NONE":
            return None
        if row.trail_distance is None or row.trail_distance <= 0 or tick_size <= 0:
            return _view(row)
        reference = Decimal(str(row.trail_reference)) if row.trail_reference is not None else last_price
        changed = False
        if row.position_direction == "LONG":
            next_reference = max(reference, last_price)
            distance = (
                row.trail_distance * tick_size
                if row.trailing_mode == "TICKS"
                else next_reference * row.trail_distance / Decimal("100")
            )
            next_stop = next_reference - distance
            if next_stop > row.trigger_price:
                row.trigger_price = next_stop
                changed = True
            if row.trail_reference is None or next_reference != reference:
                row.trail_reference = next_reference
                changed = True
        else:
            next_reference = min(reference, last_price)
            distance = (
                row.trail_distance * tick_size
                if row.trailing_mode == "TICKS"
                else next_reference * row.trail_distance / Decimal("100")
            )
            next_stop = next_reference + distance
            if next_stop < row.trigger_price:
                row.trigger_price = next_stop
                changed = True
            if row.trail_reference is None or next_reference != reference:
                row.trail_reference = next_reference
                changed = True
        if changed:
            row.updated_at = datetime.now(UTC)
            await session.flush()
        return _view(row)


async def list_armed_protective_orders() -> list[ProtectiveOrder]:
    async with database.session() as session:
        return list(
            (
                await session.execute(
                    select(ProtectiveOrder)
                    .where(ProtectiveOrder.status == "ARMED")
                    .order_by(ProtectiveOrder.id)
                )
            ).scalars().all()
        )


async def list_stuck_protective_orders(account_id: int | None = None) -> list[ProtectiveOrder]:
    """列出崩溃后停在 TRIGGERED/EXECUTING 的保护单（P1-4 恢复扫描）。

    进程在抢占 ARMED→TRIGGERED 或置 EXECUTING 后崩溃时，这些单不会被
    ``list_armed_protective_orders`` 选中，必须由 resync 完成/启动时按持仓
    对账恢复，否则保护单永久卡住、剩余仓位裸奔。
    """
    async with database.session() as session:
        stmt = select(ProtectiveOrder).where(
            ProtectiveOrder.status.in_(("TRIGGERED", "EXECUTING"))
        )
        if account_id is not None:
            stmt = stmt.where(ProtectiveOrder.account_id == account_id)
        return list(
            (await session.execute(stmt.order_by(ProtectiveOrder.id))).scalars().all()
        )


async def claim_triggered(protective_id: int) -> bool:
    """原子抢占 ARMED→TRIGGERED；返回是否由当前 worker 抢到。"""
    async with database.session() as session:
        row = await _get(session, protective_id, 0, True)
        if row.status != "ARMED":
            return False
        row.status = "TRIGGERED"
        row.triggered_at = datetime.now(UTC)
        row.updated_at = datetime.now(UTC)
        if row.oco_group:
            siblings = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.oco_group == row.oco_group,
                        ProtectiveOrder.id != row.id,
                        ProtectiveOrder.status == "ARMED",
                    )
                )
            ).scalars().all()
            for sibling in siblings:
                sibling.status = "CANCELLED"
                sibling.updated_at = datetime.now(UTC)
        await session.flush()
        return True


async def rearm_protective(
    protective_id: int, *, quantity: Decimal, error: str | None = None
) -> None:
    """部分成交后把剩余量重新武装（保留剩余仓位保护）。

    只在保护单仍处于触发执行链路（TRIGGERED/EXECUTING）时生效；若已被
    其它 worker 置为终态则不覆盖。数量必须为正（调用方保证）。
    """
    if quantity <= 0:
        return
    async with database.session() as session:
        row = await _get(session, protective_id, 0, True)
        if row.status not in {"TRIGGERED", "EXECUTING"}:
            return
        row.status = "ARMED"
        row.quantity = quantity
        row.error = error
        row.updated_at = datetime.now(UTC)
        await session.flush()


async def mark_triggered_result(
    protective_id: int, *, status: str, order_id: str | None = None, error: str | None = None
) -> None:
    if status not in {"EXECUTING", "FILLED", "REJECTED", "CANCELLED"}:
        raise ValidationError(f"非法保护单结果状态：{status}")
    async with database.session() as session:
        row = await _get(session, protective_id, 0, True)
        row.status = status
        row.executed_order_id = order_id or row.executed_order_id
        row.error = error
        row.updated_at = datetime.now(UTC)
        await session.flush()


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


async def protective_order_statuses(
    order_ids: list[str], *, db_session: AsyncSession | None = None
) -> dict[str, str]:
    """批量读取订单投影状态（撤单确认的 DB 回退来源）。"""
    if not order_ids:
        return {}

    async def _resolve(session: Any) -> dict[str, str]:
        rows = (
            await session.execute(
                select(Order.order_id, Order.status).where(
                    Order.order_id.in_(order_ids)
                )
            )
        ).all()
        return {str(order_id): str(status) for order_id, status in rows}

    if db_session is not None:
        return await _resolve(db_session)
    async with database.session() as session:
        return await _resolve(session)



__all__ = [
    "ACTIVE_STATUSES",
    "KINDS",
    "STATUSES",
    "TRAILING_MODES",
    "cancel_protective_order",
    "create_protective_order",
    "advance_trailing_stop",
    "claim_triggered",
    "list_armed_protective_orders",
    "list_protective_orders",
    "list_residual_protective_orders",
    "list_stuck_protective_orders",
    "mark_triggered_result",
    "protective_closed_quantity",
    "protective_order_statuses",
    "protective_parent_remaining",
    "rearm_protective",
    "update_protective_order",
    "upsert_bracket_from_fill",
]
