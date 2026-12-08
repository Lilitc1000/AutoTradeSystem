"""F-10 人工平仓任务 API（F10-A）：创建 + 内部查询/取消。

- ``POST /api/trading/close-tasks``：受理任务并返回 ``202``；**不报单**。
  旧端点 ``POST /api/trading/orders`` 的 CLOSE 分支本批不改（F10-C 才切换）。
- ``GET /api/trading/close-tasks[/{task_id}]`` 与 ``POST .../cancel`` 仅供
  网关恢复、运维排障与自动化测试；**不接入用户 UI**，不在导航/任务条暴露。
- 错误体统一 ``{"code", "message", "context"}``；前端只按 ``code`` 决定
  toast 文案（``{contract} 平仓处理中`` / ``{contract} 平仓失败，剩余 n 手``）。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..application.execution.manual_close_service import (
    CreateCloseTaskRequest,
    ManualCloseError,
    cancel_close_task,
    create_close_task,
    get_close_task,
    list_close_tasks,
)
from .auth import CurrentUser

router = APIRouter(prefix="/api/trading/close-tasks", tags=["trading-close-tasks"])


class CloseTaskCreate(BaseModel):
    """人工平仓任务入参（沿用现有平仓字段 + client_request_id）。"""

    contract: str = Field(min_length=1, max_length=32, description="合约代码，如 rb2701")
    direction: str = Field(pattern="^(LONG|SHORT)$", description="报单方向：平多 SHORT / 平空 LONG")
    offset: str = Field(
        default="CLOSE",
        pattern="^(CLOSE|CLOSE_TODAY|CLOSE_YESTERDAY)$",
        description="CLOSE=按柜台今昨仓自动拆分；显式桶只生成对应 leg",
    )
    quantity: int = Field(gt=0, le=1000)
    price_type: str = Field(default="LIMIT", pattern="^(LIMIT|MARKET)$")
    limit_price: Decimal | None = None
    client_request_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="前端打开确认框时生成，双击/网络重试幂等",
    )


def _http_error(exc: ManualCloseError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code,
        detail={
            "code": exc.code,
            "message": exc.message,
            "context": dict(exc.context),
        },
    )


def _admin(user: CurrentUser) -> bool:
    return getattr(user, "role", "") == "admin"


@router.post("", status_code=202)
async def create_task(payload: CloseTaskCreate, user: CurrentUser) -> dict[str, Any]:
    """受理人工平仓任务：落 DB + 审计后立即返回 202，由网关后台执行。"""
    try:
        return await create_close_task(
            owner_id=getattr(user, "id", None),
            actor=user.username,
            request=CreateCloseTaskRequest(
                contract=payload.contract,
                direction=payload.direction,
                offset=payload.offset,
                quantity=payload.quantity,
                price_type=payload.price_type,
                limit_price=payload.limit_price,
                client_request_id=payload.client_request_id,
            ),
        )
    except ManualCloseError as exc:
        raise _http_error(exc) from exc


@router.get("")
async def list_tasks(
    user: CurrentUser,
    status: str = Query(
        default="active",
        pattern="^(active|PENDING|RUNNING|RETRY_WAIT|MANUAL_REQUIRED|COMPLETED|CANCELLED)$",
    ),
    limit: int = Query(default=100, ge=1, le=100),
) -> dict[str, Any]:
    """任务列表（内部诊断/测试；用户 UI 不轮询）。"""
    try:
        return await list_close_tasks(
            owner_id=getattr(user, "id", None),
            is_admin=_admin(user),
            status=status,
            limit=limit,
        )
    except ManualCloseError as exc:
        raise _http_error(exc) from exc


@router.get("/{task_id}")
async def get_task(task_id: str, user: CurrentUser) -> dict[str, Any]:
    """单任务详情（内部/诊断）；跨用户 404。"""
    try:
        return await get_close_task(
            task_id,
            owner_id=getattr(user, "id", None),
            is_admin=_admin(user),
        )
    except ManualCloseError as exc:
        raise _http_error(exc) from exc


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str, user: CurrentUser) -> dict[str, Any]:
    """取消任务（内部/运维/测试）；幂等，不自动撤销在途委托。"""
    try:
        return await cancel_close_task(
            task_id,
            actor=user.username,
            owner_id=getattr(user, "id", None),
            is_admin=_admin(user),
        )
    except ManualCloseError as exc:
        raise _http_error(exc) from exc
