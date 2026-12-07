"""保护单创建/成交重建/移动止损推进（G-01-E3-C2）。

人工创建保护单与 FillWriter/resync 的 ``upsert_bracket_from_fill`` 共用
``_upsert_bracket``：保护单数量语义是剩余保护量，成交扩量时只写 Redis 短期
标记，不改变其它状态机。移动止损已下线，本模块只保留旧 trailing 行的推进
能力（旧数据只读/可撤/不迁移）。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, TypedDict, cast
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.errors import ValidationError
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    ProtectiveOrder,
    StrategyInstance,
    TradeAccount,
)
from .protective_models import (
    TRAILING_MODES,
    ProtectiveError,
    _normalize_contract,
    _trigger_when,
    _validate,
    _view,
)
from .protective_quantity_markers import _mark_quantity_expanded
from .protective_query import _account, _require_position_and_price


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
    contract = _normalize_contract(contract)
    if not contract:
        raise ValidationError("合约不能为空")
    # W12-B：symbol 决定 tick_size 与 SHFE 平今/平昨分支，不能由客户端
    # 任意指定；一律从 contract 推导，客户端传入时仅校验一致。
    derived_symbol = "".join(ch for ch in contract if not ch.isdigit())
    supplied_symbol = str(symbol).strip()
    if supplied_symbol and supplied_symbol != derived_symbol:
        raise ValidationError(
            f"symbol({supplied_symbol}) 与 contract({contract}) 不一致，"
            f"应为 {derived_symbol}"
        )
    symbol = derived_symbol
    # W12-B1-C07：移动止损已下线（R-08/UI 入口已删）。新请求一律拒绝；
    # 旧 trailing 数据仍可读、可撤、不迁移。
    if trailing_mode not in (None, "NONE"):
        raise ProtectiveError(
            422,
            "TRAILING_DEPRECATED",
            "移动止损已下线，请改为手动更新止损价",
            trailing_mode=trailing_mode,
        )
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
        await _require_position_and_price(
            session,
            account_id=account_id,
            contract=contract,
            symbol=symbol,
            position_direction=position_direction,
            kind=kind,
            trigger_price=trigger_price,
        )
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


class _UpsertBracketValues(TypedDict):
    """``_upsert_bracket`` 的关键字参数；避免 ``**dict[str, object]`` 丢失类型。"""

    parent_order_id: str
    account_id: int
    instance_id: str | None
    contract: str
    symbol: str
    direction: str
    quantity: Decimal
    stop_loss_price: Decimal | None
    take_profit_price: Decimal | None
    trailing_mode: str
    trail_distance: Decimal | None
    quantity_by_kind: Mapping[str, Decimal] | None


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
                # B-020 P1：只有数量扩大（新成交按累计成交量扩保护量）才写
                # 短期标记；改价/trailing 不扩大数量，不写，避免宽限被续期。
                if kind_quantity > Decimal(existing.quantity):
                    await _mark_quantity_expanded(existing.protective_id)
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
    values: _UpsertBracketValues = {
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
