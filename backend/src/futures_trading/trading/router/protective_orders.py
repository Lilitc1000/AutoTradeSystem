"""平台保护单 API（M4-G-1）：创建/列表/修改/撤销 + OCO 组改价。

触发执行在 trade_gateway 后续接入；本路由只管理 owner/account 归属和状态。
W12-B 起新增错误统一 ``{code, message, context}`` 错误体（契约 §8.1.1）。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ...common.errors import ValidationError
from ..application.protective_order_service import (
    ProtectiveError,
    cancel_protective_order,
    create_protective_order,
    list_protective_orders,
    update_oco_group,
    update_protective_order,
)
from ..infrastructure.persistence.database import database
from .account_scope import resolve_account_scope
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
    # W12-B1-C08：移动止损已下线；保留字段只为显式拒绝（422 TRAILING_DEPRECATED），
    # 旧 trailing 行由服务层返回 409，不迁移、不级联。
    trailing_mode: str | None = Field(default=None, pattern="^(NONE|TICKS|PERCENT|ATR)$")
    trail_distance: Decimal | None = Field(default=None, gt=0)


class OcoPatch(BaseModel):
    """OCO 组改价请求（契约 §8.1.6 C09）：价格用字符串传输（§8.1.1）。"""

    stop_loss_price: str | None = Field(default=None, description="新止损价字符串")
    take_profit_price: str | None = Field(default=None, description="新止盈价字符串")


def _admin(user: CurrentUser) -> bool:
    return user.role == "admin"


def _protective_error(exc: ProtectiveError) -> HTTPException:
    """保护单业务错误 → 统一错误体（契约 §8.1.1）。"""
    return HTTPException(
        status_code=exc.status_code,
        detail={
            "code": exc.code,
            "message": exc.message,
            "context": dict(exc.context),
        },
    )


def _parse_price(value: str | None, field_name: str) -> Decimal | None:
    """OCO 价格字符串 → Decimal；非法格式 422（不泄漏内部异常）。"""
    if value is None:
        return None
    try:
        parsed = Decimal(value.strip())
    except ArithmeticError as exc:
        raise ProtectiveError(
            422, "OCO_PRICE_INVALID", f"{field_name} 格式非法", field=field_name
        ) from exc
    if not parsed.is_finite():
        raise ProtectiveError(
            422, "OCO_PRICE_INVALID", f"{field_name} 格式非法", field=field_name
        )
    if parsed <= 0:
        raise ProtectiveError(
            422, "OCO_PRICE_INVALID", f"{field_name} 必须为正", field=field_name
        )
    return parsed


@router.get("")
async def list_all(
    user: CurrentUser,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
    status: str | None = None,
    kind: Annotated[
        str | None,
        Query(pattern="^(STOP_LOSS|TAKE_PROFIT)$", description="类型过滤：止损/止盈"),
    ] = None,
    oco_group: Annotated[
        str | None,
        Query(min_length=1, max_length=64, description="OCO 组过滤（非空）"),
    ] = None,
    page: Annotated[int, Query(ge=1, description="页码（1 起）")] = 1,
    limit: Annotated[int, Query(ge=1, le=500, description="每页条数（1–500）")] = 20,
) -> dict[str, Any]:
    """保护单列表；P2-01：默认只看自己的，显式 account_id/owner_id/aggregate 才扩围。

    R-26：``total`` 为筛选后全量；服务层按 ``created_at DESC, id DESC`` 稳定
    排序，路由层按 ``page``/``limit`` 切页（保持旧字段与归属字段不变）。
    F-116/F-117：``kind``/``oco_group`` 与 status/account/owner 同一链路，
    服务端 SQL 过滤，非法/空值由 FastAPI 参数校验直接 422。
    """
    scope = await resolve_account_scope(
        user,
        account_id=account_id,
        owner_id=owner_id,
        aggregate=aggregate,
        db=database,
    )
    try:
        rows = await list_protective_orders(
            owner_id=user.id,
            is_admin=_admin(user),
            account_id=scope["account_id"],
            status=status,
            kind=kind,
            oco_group=oco_group,
            owner_filter=(
                scope["owner_id"]
                if scope["scope"] in ("self", "owner")
                else None
            ),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    total = len(rows)
    offset = (page - 1) * limit
    return {
        "protective_orders": rows[offset : offset + limit],
        "total": total,
        "page": page,
        "limit": limit,
        "account_id": scope["account_id"],
        "owner_id": scope["owner_id"],
        "scope": scope["scope"],
        "aggregate": scope["aggregate"],
    }


@router.post("")
async def create(payload: ProtectiveCreate, user: CurrentUser) -> dict[str, Any]:
    try:
        return await create_protective_order(
            **payload.model_dump(),
            owner_id=user.id,
            is_admin=_admin(user),
            created_by=user.username,
        )
    except ProtectiveError as exc:
        raise _protective_error(exc) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/oco/{oco_group}")
async def patch_oco(
    oco_group: str, payload: OcoPatch, user: CurrentUser
) -> dict[str, Any]:
    """OCO 组改价（W12-B1-C09）：同一事务更新全部 ARMED 腿，任一失败整体回滚。"""
    try:
        # 策略维护（instance_id 非空）的腿在 service 层锁定为只读：
        # 这里不得传 allow_strategy_managed=True，也不从请求体透传该参数。
        return await update_oco_group(
            oco_group,
            owner_id=user.id,
            is_admin=_admin(user),
            actor=user.username,
            stop_loss_price=_parse_price(payload.stop_loss_price, "stop_loss_price"),
            take_profit_price=_parse_price(payload.take_profit_price, "take_profit_price"),
        )
    except ProtectiveError as exc:
        raise _protective_error(exc) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/{protective_id}")
async def patch(
    protective_id: int, payload: ProtectivePatch, user: CurrentUser
) -> dict[str, Any]:
    try:
        # 策略维护（instance_id 非空）的保护单一律 409 PROTECTIVE_STRATEGY_MANAGED；
        # 人工 API 不暴露 allow_strategy_managed 开关。
        return await update_protective_order(
            protective_id,
            owner_id=user.id,
            is_admin=_admin(user),
            actor=user.username,
            **payload.model_dump(exclude_unset=True),
        )
    except ProtectiveError as exc:
        raise _protective_error(exc) from exc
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
