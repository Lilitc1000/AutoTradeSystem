"""订单列表与系统撤单路由（G-01-E1-F）。

从 ``trading.py`` 原样迁出 ``GET /orders`` 与
``POST /orders/{order_id}/cancel`` 及其专属 helper / 常量，保持
path/method/schema/tags/operationId 与 202 状态码不变。撤单只写审计与
CANCEL outbox（同事务），由 trade_gateway 单一交易出口投递，本模块
永不直连 CTP、不开第二交易会话。
"""

from __future__ import annotations

import logging
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..application.account import AccountService
from ..application.execution.order_outbox import (
    CancelTargetUnavailableError,
    enqueue_cancel,
)
from ..application.strategy_service import record_audit
from ..infrastructure.persistence.models import AuditLog, Order
from . import trading_shared as shared
from .account_scope import resolve_account_scope
from .auth import CurrentUser
from .trading_shared import (
    _api_error,
    _is_admin,
    _owned_account_ids,
    _row_to_dict,
    _session,
    _trade_time_bound,
)

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/orders")
async def list_orders(
    user: CurrentUser,
    status: Annotated[
        str | None,
        Query(description="PENDING/SUBMITTED/PARTIAL/FILLED/CANCELLED/REJECTED"),
    ] = None,
    # 不用 Query(False)：路由被测试直接调用时默认值必须是真正的 bool。
    open: bool = False,
    instance_id: str | None = None,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
    contract: str | None = None,
    direction: str | None = None,
    offset: str | None = None,
    start: str | None = None,
    end: str | None = None,
    page: Annotated[int, Query(ge=1, description="页码（1 起）")] = 1,
    limit: Annotated[int, Query(ge=1, le=500, description="每页条数（1–500）")] = 20,
) -> dict[str, object]:
    """订单列表（分页；可按账号/状态/实例/活动态/合约/方向/开平/时间过滤）。

    P2-01：默认只查当前用户自有账号；``owner_id``/``aggregate`` 需管理员显式传入。

    W12-B1-C03：``open=true`` 只返回 ``PENDING/SUBMITTED/PARTIAL`` 且
    ``filled_quantity < quantity`` 的订单；与 ``status`` 同时使用语义冲突，
    直接 422（不静默忽略任一条件）。

    R-26：``total`` 是当前筛选条件下全量条数；排序固定为
    ``created_at DESC, id DESC``，保证分页稳定。``start``/``end`` 是订单时间
    （``orders.created_at``，DB UTC 口径），沿用 trade 的 ISO 解析与逆序 422。
    """
    if open and status:
        # 契约 §8.1.4：两种过滤互斥，避免前端以为取交集却拿到空集。
        raise HTTPException(
            status_code=422,
            detail={
                "code": "ORDER_FILTER_CONFLICT",
                "message": "open 与 status 不能同时使用",
                "context": {"open": open, "status": status},
            },
        )
    start_at = _trade_time_bound(start, "start")
    end_at = _trade_time_bound(end, "end")
    if start_at is not None and end_at is not None and start_at > end_at:
        raise _api_error(
            422,
            "TRADE_TIME_RANGE_INVALID",
            "start 不能晚于 end",
            start=start,
            end=end,
        )
    scope = await resolve_account_scope(
        user,
        account_id=account_id,
        owner_id=owner_id,
        aggregate=aggregate,
        db=shared.database,
    )
    account_ids = scope["account_ids"]
    conditions: list[Any] = []
    if account_ids is not None:
        conditions.append(Order.account_id.in_(account_ids))
    if open:
        conditions.append(Order.status.in_(CANCELLABLE_ORDER_STATUSES))
        conditions.append(Order.filled_quantity < Order.quantity)
    if status:
        conditions.append(Order.status == status.upper())
    if instance_id:
        conditions.append(Order.instance_id == instance_id)
    if contract:
        conditions.append(Order.contract == contract)
    if direction:
        conditions.append(Order.direction == direction.upper())
    if offset:
        conditions.append(Order.offset == offset.upper())
    if start_at is not None:
        conditions.append(Order.created_at >= start_at)
    if end_at is not None:
        conditions.append(Order.created_at <= end_at)
    async with _session() as session:
        total = int(
            (
                await session.scalar(
                    select(func.count()).select_from(Order).where(*conditions)
                )
            )
            or 0
        )
        stmt = (
            select(Order)
            .where(*conditions)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .offset((page - 1) * limit)
            .limit(limit)
        )
        rows = (await session.execute(stmt)).scalars().all()
    orders: list[dict[str, Any]] = []
    for row in rows:
        item = _row_to_dict(row)
        # P2-05：显式命名本地接收时间（= orders.created_at，订单建单/首次投影
        # 接收时间）；柜台报单时间 broker_insert_time/broker_trading_day 原样
        # 由 row 列输出，旧行为 NULL。
        item["local_received_at"] = item.get("created_at")
        orders.append(item)
    return {
        "orders": orders,
        "total": total,
        "page": page,
        "limit": limit,
        "account_id": scope["account_id"],
        "owner_id": scope["owner_id"],
        "scope": scope["scope"],
        "aggregate": scope["aggregate"],
    }


# W1-06：仅非终态订单可撤；终态重复撤单 409 + 明确提示（幂等语义）。
CANCELLABLE_ORDER_STATUSES = frozenset({"PENDING", "SUBMITTED", "PARTIAL"})


class CancelOrderIn(BaseModel):
    """撤单请求。account_id 缺省时普通用户用当前激活账号。"""

    account_id: int | None = Field(
        default=None, description="交易账号；缺省用当前用户的激活账号"
    )
    reason: str | None = Field(default=None, max_length=200)


async def _resolve_cancel_account(
    order: Order, user: CurrentUser, explicit: int | None
) -> int:
    """解析撤单目标账号并做归属校验（越权一律 404，不泄露订单存在性）。"""
    owned = await _owned_account_ids(user)
    if explicit is not None:
        if owned is not None and explicit not in owned:
            raise HTTPException(status_code=404, detail=f"交易账号 {explicit} 不存在")
        if order.account_id is None or int(order.account_id) != explicit:
            raise HTTPException(status_code=404, detail=f"订单 {order.order_id} 不存在")
        return explicit
    if _is_admin(user):
        # 管理员可跨账号；缺省用订单自身账号（不要求管理员持有激活账号）。
        if order.account_id is None:
            raise HTTPException(
                status_code=409,
                detail=f"订单 {order.order_id} 缺少交易账号，无法路由撤单",
            )
        return int(order.account_id)
    active = (
        await AccountService().get_active_id(owner_id=user.id)
        if getattr(user, "id", None) is not None
        else None
    )
    if active is None:
        raise HTTPException(
            status_code=409, detail="当前用户没有激活交易账号，请先激活后再撤单"
        )
    if order.account_id is None or int(order.account_id) != int(active):
        raise HTTPException(status_code=404, detail=f"订单 {order.order_id} 不存在")
    return int(active)


OUTBOX_CANCEL_UNAVAILABLE = "OUTBOX_CANCEL_UNAVAILABLE"


def _cancel_audit_detail(
    order: Order,
    *,
    account_id: int,
    status: str,
    reason: str | None,
    result: str,
    outbox_id: str | None = None,
) -> dict[str, Any]:
    """撤单审计 detail（附加 outbox 证据）。"""
    detail: dict[str, Any] = {
        "order_id": order.order_id,
        "account_id": account_id,
        "contract": order.contract,
        "direction": order.direction,
        "offset": order.offset,
        "quantity": str(order.quantity),
        "filled_quantity": str(order.filled_quantity),
        "before_status": status,
        "order_ref": order.order_ref,
        "front_id": order.front_id,
        "session_id": order.session_id,
        "result": result,
        "reason": reason,
    }
    if outbox_id is not None:
        detail["outbox_id"] = outbox_id
    return detail


async def _cancel_via_outbox(
    order: Order,
    user: CurrentUser,
    *,
    target_account: int,
    status: str,
    reason: str | None,
) -> dict[str, object]:
    """O4-A：audit + CANCEL outbox 同事务，不 direct publish（INV-O4A-1/2）。

    重复“在途”撤单返回既有行（``duplicate=true``），不新增行也不 500；
    订单在事务内已转为终态/无可撤量 → 409（不建行）。
    """
    outbox_id = str(uuid4())
    created = False
    try:
        async with _session() as session:
            row, created = await enqueue_cancel(
                session,
                outbox_id=outbox_id,
                target_order_id=order.order_id,
                account_id=target_account,
                actor=user.username,
                reason=reason,
            )
            resolved_outbox_id = row.outbox_id
            session.add(
                AuditLog(
                    action="order.cancel.request",
                    actor=user.username,
                    detail=_cancel_audit_detail(
                        order,
                        account_id=target_account,
                        status=status,
                        reason=reason,
                        result="requested" if created else "deduplicated",
                        outbox_id=resolved_outbox_id,
                    ),
                )
            )
    except CancelTargetUnavailableError as exc:
        # 预检后订单被并发撤/成交（窗口）：仍要留审计，否则唯一“已拒绝”
        # 证据只剩响应体。审计失败不得掩盖 409。
        try:
            await record_audit(
                "order.cancel.request",
                user.username,
                {
                    **_cancel_audit_detail(
                        order,
                        account_id=target_account,
                        status=status,
                        reason=reason,
                        result="unavailable",
                    ),
                    "error": str(exc),
                },
            )
        except Exception:  # noqa: BLE001 - 审计失败不得掩盖 409
            logger.exception("撤单 409 审计写入失败 order_id=%s", order.order_id)
        raise HTTPException(
            status_code=409,
            detail=f"订单 {order.order_id} 已不可撤：{exc}",
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 入队失败必须 503，不得假装已投递
        logger.error("撤单 outbox 入队失败 order_id=%s: %s", order.order_id, exc)
        raise HTTPException(
            status_code=503,
            detail={
                "code": OUTBOX_CANCEL_UNAVAILABLE,
                "message": "撤单指令暂不可入队，请稍后重试",
            },
        ) from exc
    return {
        "accepted": True,
        "queued": True,
        "order_id": order.order_id,
        "account_id": target_account,
        "status": status,
        "state": "QUEUED",
        "outbox_ids": [resolved_outbox_id],
        "duplicate": not created,
        "note": "撤单指令已入队，等待交易出口受理；执行结果见订单状态 / trade.order.status",
    }


@router.post("/orders/{order_id}/cancel", status_code=202)
async def cancel_order(
    order_id: str,
    user: CurrentUser,
    payload: CancelOrderIn | None = None,
) -> dict[str, object]:
    """系统撤单（W1-06/O4-D）：写审计 + CANCEL outbox（同事务）→ 202。

    本接口不直连 CTP；trade_gateway 路由到账号会话并做 fail-closed 撤单。
    O4-D 硬切后撤单永远写 CANCEL outbox（不 direct publish），由 dispatcher
    投递。调用方应轮询 ``GET /api/trading/orders`` 直至 ``status=CANCELLED``。
    """
    async with _session() as session:
        order = (
            await session.execute(select(Order).where(Order.order_id == order_id))
        ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail=f"订单 {order_id} 不存在")
    target_account = await _resolve_cancel_account(
        order, user, payload.account_id if payload is not None else None
    )

    status = str(order.status).upper()
    if status not in CANCELLABLE_ORDER_STATUSES:
        # 重复撤单/迟到请求：明确 409，但留审计便于追溯（不发布总线、不碰 CTP）。
        detail = (
            "订单已撤销（重复撤单无需处理）"
            if status == "CANCELLED"
            else f"订单已终态 {status}，无法撤单"
        )
        await record_audit(
            "order.cancel.request",
            user.username,
            {
                "order_id": order.order_id,
                "account_id": target_account,
                "contract": order.contract,
                "before_status": status,
                "result": "already_terminal",
                "reason": payload.reason if payload is not None else None,
            },
        )
        raise HTTPException(status_code=409, detail=detail)

    return await _cancel_via_outbox(
        order,
        user,
        target_account=target_account,
        status=status,
        reason=payload.reason if payload is not None else None,
    )
