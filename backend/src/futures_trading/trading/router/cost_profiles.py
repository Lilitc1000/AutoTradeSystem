"""成本配置 API（Wave RC-B1，设计 §9；当前为 admin-only）。

- ``GET /api/cost-profiles?symbol=&as_of=``：指定交易日生效版本（admin only）；
- ``GET /api/cost-profiles/{symbol}/versions``：历史版本（admin only）；
- ``POST /api/cost-profiles/{symbol}``：新增版本（admin only）。

成本配置仅供管理员维护，普通用户不可读取或修改。错误统一为
``{"detail": {"code", "message", "context"}}``：无版本 404
``COST_PROFILE_NOT_FOUND``、配置不完整 422 ``COST_PROFILE_INCOMPLETE``、
版本重叠/乱序 409 ``COST_PROFILE_OVERLAP``、非管理员 403
``COST_PROFILE_FORBIDDEN``。B1 只落库，不接回测/前端/实盘。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..application.cost_profile_service import (
    COST_PROFILE_FORBIDDEN,
    CostProfileError,
    create_version,
    list_versions,
    profile_view,
    resolve_profile,
)
from .auth import CurrentUser

router = APIRouter(prefix="/api/cost-profiles", tags=["cost-profiles"])


class CostProfileCreate(BaseModel):
    """新增成本版本请求；字段留空时由服务层按默认值/必填规则严格校验。

    ``version`` 由服务端按该品种版本链计算，不接受外部传入；``source`` 只允许
    四类可信来源（无 LEGACY）。保证金率没有默认值——必须显式提供，禁止用近似值。
    """

    effective_from: date | None = None
    exchange: str | None = Field(default=None, max_length=16)
    commission_mode: str | None = Field(default=None, max_length=24)
    open_per_lot: Decimal | None = None
    open_rate: Decimal | None = None
    close_per_lot: Decimal | None = None
    close_rate: Decimal | None = None
    close_today_per_lot: Decimal | None = None
    close_today_rate: Decimal | None = None
    close_yesterday_per_lot: Decimal | None = None
    close_yesterday_rate: Decimal | None = None
    broker_per_lot_fee: Decimal | None = None
    broker_rate: Decimal | None = None
    min_commission_per_order: Decimal | None = None
    margin_exchange_rate: Decimal | None = None
    margin_broker_rate: Decimal | None = None
    margin_holiday_rate: Decimal | None = None
    margin_holiday_multiplier: Decimal | None = None
    slippage_mode: str | None = None
    slippage_value: Decimal | None = None
    source: str | None = None
    note: str | None = None


def _http(exc: CostProfileError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail={"code": exc.code, "message": exc.message, "context": dict(exc.context)},
    )


def _ensure_admin(user: Any) -> None:
    if user.role != "admin":
        raise _http(CostProfileError(403, COST_PROFILE_FORBIDDEN, "需要管理员权限"))


@router.get("")
async def get_profile(user: CurrentUser, symbol: str = "", as_of: date | None = None) -> dict[str, Any]:
    """指定交易日（默认今天）生效的成本版本；admin only，未配置 404，不返回近似默认值。"""
    _ensure_admin(user)
    try:
        profile = await resolve_profile(symbol, as_of or datetime.now().date())
    except CostProfileError as exc:
        raise _http(exc) from exc
    return {"profile": profile_view(profile)}


@router.get("/{symbol}/versions")
async def get_versions(symbol: str, user: CurrentUser) -> dict[str, Any]:
    """全部历史版本（新→旧）；admin only，未配置返回空列表。"""
    _ensure_admin(user)
    try:
        versions = await list_versions(symbol)
    except CostProfileError as exc:
        raise _http(exc) from exc
    return {"symbol": symbol, "versions": versions}


@router.post("/{symbol}", status_code=201)
async def create(symbol: str, payload: CostProfileCreate, user: CurrentUser) -> dict[str, Any]:
    """新增版本（admin）；``effective_from`` 必须晚于最新版本，重复/乱序 409。"""
    _ensure_admin(user)
    try:
        return await create_version(symbol, payload.model_dump(exclude_unset=True), user.username)
    except CostProfileError as exc:
        raise _http(exc) from exc
