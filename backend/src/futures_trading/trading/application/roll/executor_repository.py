"""实盘换月执行器的数据访问与纯函数 helper。

从 ``executor`` 原样搬出：DB helper 显式接收 ``Database``（由调用方传
``self._db()`` / ``_database()``，保证测试 monkeypatch 主模块 ``database``
仍生效）；纯函数 helper 不接触 IO。mixin 与主模块只从这里导入，不再各自
实现同一查询。
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import or_, select

from futures_trading.common.order_contract import Direction, Offset
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.types import ZERO, Price, Quantity

from ...domain.roll_policy import ROLL_LEG_GROUP_STRATEGY, ROLL_LEG_TYPE_CLOSE_OLD
from ...infrastructure.persistence.database import Database
from ...infrastructure.persistence.models import (
    Order,
    RollLeg,
    RollPlan,
    TradeAccount,
)
from ..execution import BrokerPositionSnapshot, ExecutionResult
from .executor_types import TERMINAL_STATUSES, RollAccountState


async def _active_plan_ids(db: Database) -> list[str]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(RollPlan.plan_id).where(RollPlan.status.not_in(TERMINAL_STATUSES)).order_by(RollPlan.id)
            )
        ).scalars()
        return [str(row) for row in rows]


async def _load_plan(db: Database, plan_id: str) -> tuple[RollPlan | None, list[RollLeg]]:
    async with db.session() as session:
        plan = (await session.execute(select(RollPlan).where(RollPlan.plan_id == plan_id))).scalar_one_or_none()
        legs = (
            list(
                (
                    await session.execute(
                        select(RollLeg)
                        .where(RollLeg.plan_id == int(plan.id))
                        .order_by(RollLeg.leg_group.desc(), RollLeg.seq)
                    )
                ).scalars()
            )
            if plan is not None
            else []
        )
        return plan, legs


async def _load_legs(db: Database, plan_id: str) -> list[RollLeg]:
    _, legs = await _load_plan(db, plan_id)
    return legs


async def _find_order_by_command(db: Database, command: OrderCommand) -> Order | None:
    """按幂等键派生 order_id 查订单投影（submit 异常后防重复下单）。"""
    async with db.session() as session:
        return (
            await session.execute(select(Order).where(Order.order_id == _order_id_of(command)))
        ).scalar_one_or_none()


def _result_from_order(order: Order) -> ExecutionResult:
    requested = Decimal(order.quantity)
    filled = Decimal(order.filled_quantity)
    remaining = max(requested - filled, ZERO)
    order_id = str(order.order_id)
    return ExecutionResult(
        requested=Quantity(requested),
        filled=Quantity(filled),
        remaining=Quantity(remaining),
        attempts=1,
        avg_price=(Price(Decimal(order.avg_fill_price)) if order.avg_fill_price is not None else None),
        completed=str(order.status) == "FILLED",
        rejected=str(order.status) == "REJECTED",
        order_ids=(order_id,),
        filled_order_ids=(order_id,) if filled > ZERO else (),
    )


async def _load_orders_by_signal(db: Database, account_id: int, prefixes: Sequence[str]) -> list[Order]:
    """按 signal 前缀聚合同一腿的所有追单轮次（round_id 不同、signal 相同）。"""
    if not prefixes:
        return []
    async with db.session() as session:
        rows = (
            await session.execute(
                select(Order).where(
                    Order.account_id == account_id,
                    or_(*[Order.signal_id.like(f"{prefix}%") for prefix in prefixes]),
                )
            )
        ).scalars()
        return list(rows)


async def _fallback_account_state(db: Database, account_id: int) -> RollAccountState | None:
    """sessions 缺失时的最小账号视图：DB 查 profile；active 保守按 False。

    trade_gateway 正常路径总会注入完整 state；此兜底只用于测试/极端装配，
    且 ``active=False`` 会让计划保持等待，不会越权下单。
    """
    async with db.session() as session:
        row = (await session.execute(select(TradeAccount).where(TradeAccount.id == account_id))).scalar_one_or_none()
    if row is None:
        return None
    return RollAccountState(
        account_id=account_id,
        active=False,
        retained=bool(row.is_active),
        reconciled=False,
        resync_complete=False,
        profile=str(row.ctp_session_profile or "STANDARD"),
    )


def _order_id_of(command: OrderCommand) -> str:
    return f"{command.instance_id}-{command.idempotency_key}"


def _remaining_close_qty(legs: Sequence[RollLeg]) -> Decimal:
    return sum(
        (
            max(Decimal(leg.quantity) - Decimal(leg.filled_qty), ZERO)
            for leg in legs
            if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD
        ),
        ZERO,
    )


def _snapshot_direction_qty(snapshot: BrokerPositionSnapshot, contract: str, direction: Direction) -> Decimal:
    return sum(
        (
            Decimal(position.quantity)
            for position in snapshot.positions
            if position.contract == contract and position.direction == direction.value
        ),
        ZERO,
    )


def _close_direction(plan: RollPlan) -> Direction:
    return Direction.SHORT if Direction(str(plan.direction)) is Direction.LONG else Direction.LONG


def _group_filled(legs: Sequence[RollLeg], leg_type: str) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    for leg in legs:
        if leg.leg_type != leg_type:
            continue
        out[leg.leg_group] = out.get(leg.leg_group, ZERO) + Decimal(leg.filled_qty)
    return out


def _close_slices(
    plan: RollPlan,
    legs: Sequence[RollLeg],
    snapshot: BrokerPositionSnapshot,
    *,
    shfe_like: bool,
) -> list[tuple[RollLeg, Offset, Decimal]] | None:
    """按当前柜台今昨仓为重/未成交部分分配 offset（先平昨）。

    ``roll_legs`` 不存 offset（表结构），执行时按柜台最新今昨桶重建：
    部分成交/夜盘今昨翻转后仍落在真实可平桶上。桶不足返回 None → 转人工，
    绝不对某桶超量平仓。
    """
    ordered = sorted(
        legs,
        key=lambda leg: (0 if leg.leg_group == ROLL_LEG_GROUP_STRATEGY else 1, int(leg.seq)),
    )
    side = [
        position
        for position in snapshot.positions
        if position.contract == plan.old_contract and position.direction == str(plan.direction)
    ]
    today = sum((Decimal(position.today_quantity) for position in side), ZERO)
    yesterday = sum((Decimal(position.yesterday_quantity) for position in side), ZERO)
    available = today + yesterday
    out: list[tuple[RollLeg, Offset, Decimal]] = []
    for leg in ordered:
        remaining = Decimal(leg.quantity) - Decimal(leg.filled_qty)
        if remaining <= ZERO:
            continue
        if not shfe_like:
            out.append((leg, Offset.CLOSE, remaining))
            continue
        if remaining > available:
            # 柜台今昨仓不足以覆盖剩余平旧量：数据不一致，转人工（不超量）。
            return None
        available -= remaining
        take_yesterday = min(remaining, yesterday)
        if take_yesterday > ZERO:
            out.append((leg, Offset.CLOSE_YESTERDAY, take_yesterday))
            yesterday -= take_yesterday
        take_today = remaining - take_yesterday
        if take_today > ZERO:
            out.append((leg, Offset.CLOSE_TODAY, take_today))
            today -= take_today
    return out
