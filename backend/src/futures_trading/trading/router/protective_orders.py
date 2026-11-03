"""平台保护单 API（M4-G-1）：创建/列表/修改/撤销。

触发执行在 trade_gateway 后续接入；本路由只管理 owner/account 归属和状态。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...common.errors import ValidationError
from ..application.protective_order_service import (
    cancel_protective_order,
    create_protective_order,
    list_protective_orders,
    update_protective_order,
)
from .auth import CurrentUser

router = APIRouter(prefix="/api/protective-orders", tags=["protective-orders"])


class ProtectiveCreate(BaseModel):
    account_id: int = Field(gt=0)
    contract: str = Field(min_length=1, max_length=32)
    symbol: str = Field(default="", max_length=32)
    position_direction: str = Field(pattern="^(LONG|SHORT)$")
    kind: str = Field(pattern="^(STOP_LOSS|TAKE_PROFIT)$")
    trigger_price: Decimal = Field(gt=0)
    quantity: Decimal = Field(gt=0)
    instance_id: str | None = Field(default=None, max_length=64)
    parent_order_id: str | None = Field(default=None, max_length=64)
    trailing_mode: str = Field(default="NONE", pattern="^(NONE|TICKS|PERCENT|ATR)$")
    trail_distance: Decimal | None = Field(default=None, gt=0)
    oco_group: str | None = Field(default=None, max_length=64)


class ProtectivePatch(BaseModel):
    trigger_price: Decimal | None = Field(default=None, gt=0)
    quantity: Decimal | None = Field(default=None, gt=0)
    trailing_mode: str | None = Field(default=None, pattern="^(NONE|TICKS|PERCENT|ATR)$")
    trail_distance: Decimal | None = Field(default=None, gt=0)


def _admin(user: CurrentUser) -> bool:
    return user.role == "admin"


@router.get("")
async def list_all(
    user: CurrentUser,
    account_id: int | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    try:
        rows = await list_protective_orders(
            owner_id=user.id,
            is_admin=_admin(user),
            account_id=account_id,
            status=status,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"protective_orders": rows}


@router.post("")
async def create(payload: ProtectiveCreate, user: CurrentUser) -> dict[str, Any]:
    try:
        return await create_protective_order(
            **payload.model_dump(),
            owner_id=user.id,
            is_admin=_admin(user),
            created_by=user.username,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/{protective_id}")
async def patch(
    protective_id: int, payload: ProtectivePatch, user: CurrentUser
) -> dict[str, Any]:
    try:
        return await update_protective_order(
            protective_id,
            owner_id=user.id,
            is_admin=_admin(user),
            actor=user.username,
            **payload.model_dump(exclude_unset=True),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/{protective_id}/cancel")
async def cancel(protective_id: int, user: CurrentUser) -> dict[str, Any]:
    try:
        return await cancel_protective_order(
            protective_id,
            owner_id=user.id,
            is_admin=_admin(user),
            actor=user.username,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


__all__ = ["router"]
