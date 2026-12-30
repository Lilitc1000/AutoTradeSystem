"""交易保护（Trade Guard）API 路由：状态/配置/程序化确认/控制/批量撤单。

薄路由：权限（owner/admin、全局仅 admin）、入参校验、中文错误体与 HTTP 状态
映射；业务在 ``application.execution.trade_guard_admin``。所有业务错误统一
``detail={"code","message","context"?}``。路由在 api_dashboard 统一挂鉴权。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from ..application.execution import (
    TradeGuardAdminService,
    TradeGuardConfigError,
    TradeGuardSelectionError,
)
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import TradeAccount
from .auth import CurrentUser

router = APIRouter(prefix="/api/trade-guard", tags=["trade-guard"])
logger = logging.getLogger(__name__)

_VALID_MODES = ("ACTIVE", "SUSPEND_OPEN", "HALT_ALL")
_MAX_REASON = 500
_MAX_REFERENCE = 255
_MAX_CANCEL_REASON = 200


class TradeGuardConfigIn(BaseModel):
    """PUT /config 请求体（字段由业务层给中文 422，不依赖 Pydantic 默认错误）。"""

    account_id: int | None = None
    config: dict[str, Any] | None = None


class TradeGuardApprovalIn(BaseModel):
    """PUT /approval 请求体。"""

    account_id: int | None = None
    approved: bool | None = None
    reference: str | None = None


class TradeGuardControlIn(BaseModel):
    """POST /control 请求体。"""

    scope: str | None = None
    account_id: int | None = None
    mode: str | None = None
    reason: str | None = None


class TradeGuardBatchCancelIn(BaseModel):
    """POST /batch-cancel 请求体；order_ids 省略=全部，[]=非法。"""

    account_id: int | None = None
    order_ids: list[str] | None = None
    contract: str | None = None
    reason: str | None = None


class TradeGuardAckIn(BaseModel):
    """POST /ack 请求体：把 1..200 个本账号 TRADE_GUARD_* 风险事件标为当前用户已读。"""

    account_id: int | None = None
    event_ids: list[int] | None = None


def _is_admin(user: Any) -> bool:
    return getattr(user, "role", None) == "admin"


def _api_error(status_code: int, code: str, message: str, **context: Any) -> HTTPException:
    detail: dict[str, Any] = {"code": code, "message": message}
    if context:
        detail["context"] = context
    return HTTPException(status_code=status_code, detail=detail)


def _require_account_id(account_id: int | None) -> int:
    if account_id is None:
        raise _api_error(422, "TRADE_GUARD_ACCOUNT_REQUIRED", "account_id 必填")
    if isinstance(account_id, bool) or int(account_id) <= 0:
        raise _api_error(422, "TRADE_GUARD_ACCOUNT_INVALID", "account_id 必须为正整数")
    return int(account_id)


async def _load_account(user: Any, account_id: int) -> TradeAccount:
    """账号存在；普通用户只能操作自有账号（越权/不存在统一 404）。"""
    async with database.session() as session:
        account = await session.get(TradeAccount, int(account_id))
    if account is None:
        raise _api_error(404, "ACCOUNT_NOT_FOUND", f"交易账号 {account_id} 不存在")
    if not _is_admin(user):
        owner = int(account.owner_id) if account.owner_id is not None else None
        if owner is None or owner != int(getattr(user, "id", 0) or 0):
            raise _api_error(404, "ACCOUNT_NOT_FOUND", f"交易账号 {account_id} 不存在")
    return account


def _admin_service() -> TradeGuardAdminService:
    return TradeGuardAdminService(db=database)


@router.get("/status")
async def get_trade_guard_status(
    user: CurrentUser,
    account_id: int | None = Query(default=None, description="交易账号 ID"),
) -> dict[str, Any]:
    """账号交易保护状态（owner/admin；含模式/确认/配置/计数/重复窗口/最近风险）。"""
    aid = _require_account_id(account_id)
    await _load_account(user, aid)
    try:
        return await _admin_service().get_status(aid, viewer_user_id=int(user.id))
    except LookupError as exc:
        raise _api_error(404, "ACCOUNT_NOT_FOUND", str(exc)) from exc
    except TradeGuardConfigError as exc:
        raise _api_error(409, "TRADE_GUARD_CONFIG_INVALID", f"交易保护配置无效：{exc}") from exc


@router.put("/config")
async def update_trade_guard_config(payload: TradeGuardConfigIn, user: CurrentUser) -> dict[str, Any]:
    """更新账号保护配置（owner/admin；部分字段合并后校验；写审计）。"""
    aid = _require_account_id(payload.account_id)
    await _load_account(user, aid)
    if payload.config is None:
        raise _api_error(422, "TRADE_GUARD_CONFIG_INVALID", "config 必填且必须为 JSON 对象")
    try:
        return await _admin_service().update_config(aid, payload.config, user.username)
    except TradeGuardConfigError as exc:
        raise _api_error(422, "TRADE_GUARD_CONFIG_INVALID", f"交易保护配置无效：{exc}") from exc
    except LookupError as exc:
        raise _api_error(404, "ACCOUNT_NOT_FOUND", str(exc)) from exc


@router.put("/approval")
async def update_trade_guard_approval(payload: TradeGuardApprovalIn, user: CurrentUser) -> dict[str, Any]:
    """程序化实盘确认（仅 admin；批准必须提供依据/文号；写审计）。"""
    if not _is_admin(user):
        raise _api_error(403, "ADMIN_ONLY", "仅管理员可维护程序化实盘确认")
    aid = _require_account_id(payload.account_id)
    if payload.approved is None:
        raise _api_error(422, "TRADE_GUARD_APPROVAL_INVALID", "approved 必填")
    reference = (payload.reference or "").strip()
    if payload.approved and not reference:
        raise _api_error(422, "TRADE_GUARD_REFERENCE_REQUIRED", "批准程序化实盘时必须填写确认依据/文号")
    if len(reference) > _MAX_REFERENCE:
        raise _api_error(422, "TRADE_GUARD_APPROVAL_INVALID", f"确认依据/文号不能超过 {_MAX_REFERENCE} 个字符")
    await _load_account(user, aid)
    try:
        return await _admin_service().update_approval(aid, bool(payload.approved), reference, user.username)
    except ValueError as exc:
        raise _api_error(422, "TRADE_GUARD_APPROVAL_INVALID", str(exc)) from exc
    except LookupError as exc:
        raise _api_error(404, "ACCOUNT_NOT_FOUND", str(exc)) from exc


@router.post("/control")
async def set_trade_guard_control(payload: TradeGuardControlIn, user: CurrentUser) -> dict[str, Any]:
    """设置账号/全局控制（账号 owner/admin；全局仅 admin；写审计）。"""
    scope = (payload.scope or "").strip()
    if scope not in ("account", "global"):
        raise _api_error(422, "TRADE_GUARD_SCOPE_INVALID", "scope 仅支持 account 或 global")
    mode = (payload.mode or "").strip()
    if mode not in _VALID_MODES:
        raise _api_error(422, "TRADE_GUARD_MODE_INVALID", "mode 仅支持 ACTIVE/SUSPEND_OPEN/HALT_ALL")
    reason = (payload.reason or "").strip()
    if not reason:
        raise _api_error(422, "TRADE_GUARD_REASON_REQUIRED", "必须填写原因")
    if len(reason) > _MAX_REASON:
        raise _api_error(422, "TRADE_GUARD_REASON_INVALID", f"原因不能超过 {_MAX_REASON} 个字符")
    target_account_id: int | None
    if scope == "global":
        if not _is_admin(user):
            raise _api_error(403, "ADMIN_ONLY", "仅管理员可设置全局交易保护控制")
        if payload.account_id is not None:
            raise _api_error(422, "TRADE_GUARD_SCOPE_INVALID", "scope=global 时不能指定 account_id")
        target_account_id = None
    else:
        target_account_id = _require_account_id(payload.account_id)
        await _load_account(user, target_account_id)
    try:
        return await _admin_service().set_control(scope, target_account_id, mode, reason, user.username)
    except LookupError as exc:
        raise _api_error(404, "ACCOUNT_NOT_FOUND", str(exc)) from exc
    except ValueError as exc:
        raise _api_error(422, "TRADE_GUARD_CONTROL_INVALID", str(exc)) from exc


@router.post("/ack")
async def acknowledge_trade_guard_risks(payload: TradeGuardAckIn, user: CurrentUser) -> dict[str, Any]:
    """风险提示已读（owner/admin；按登录用户持久化；不改 risk_events 行）。"""
    aid = _require_account_id(payload.account_id)
    await _load_account(user, aid)
    if payload.event_ids is None or len(payload.event_ids) == 0:
        raise _api_error(422, "TRADE_GUARD_ACK_INVALID", "event_ids 不能为空")
    if len(payload.event_ids) > 200:
        raise _api_error(422, "TRADE_GUARD_ACK_INVALID", "event_ids 最多 200 个")
    if any(int(item) <= 0 for item in payload.event_ids):
        raise _api_error(422, "TRADE_GUARD_ACK_INVALID", "event_ids 必须为正整数")
    try:
        return await _admin_service().ack_risk_events(
            aid,
            [int(item) for item in payload.event_ids],
            viewer_user_id=int(user.id),
            actor=user.username,
        )
    except ValueError as exc:
        raise _api_error(422, "TRADE_GUARD_ACK_INVALID", str(exc)) from exc
    except LookupError as exc:
        raise _api_error(404, "ACCOUNT_NOT_FOUND", str(exc)) from exc
    except SQLAlchemyError as exc:
        logger.exception("交易保护风险事件已读写入失败 account_id=%s: %s", aid, exc)
        raise _api_error(503, "TRADE_GUARD_ACK_FAILED", "交易保护已读状态暂不可用，请稍后重试") from exc


@router.post("/batch-cancel", status_code=202)
async def batch_cancel_trade_guard(payload: TradeGuardBatchCancelIn, user: CurrentUser) -> dict[str, Any]:
    """批量撤单（owner/admin）：先持久化 SUSPEND_OPEN 再逐单入既有 cancel outbox。"""
    aid = _require_account_id(payload.account_id)
    await _load_account(user, aid)
    if payload.order_ids is not None:
        if len(payload.order_ids) == 0:
            raise _api_error(
                422,
                "TRADE_GUARD_BATCH_CANCEL_INVALID",
                "order_ids 不能为空列表；撤全部请省略 order_ids",
            )
        if any(not isinstance(item, str) or not item.strip() for item in payload.order_ids):
            raise _api_error(422, "TRADE_GUARD_BATCH_CANCEL_INVALID", "order_ids 包含空或非法订单号")
    contract = payload.contract.strip() if isinstance(payload.contract, str) else None
    if payload.contract is not None and not contract:
        raise _api_error(422, "TRADE_GUARD_BATCH_CANCEL_INVALID", "contract 不能为空字符串")
    if contract is not None and len(contract) > 32:
        raise _api_error(422, "TRADE_GUARD_BATCH_CANCEL_INVALID", "contract 过长")
    reason = payload.reason
    if reason is not None and len(reason) > _MAX_CANCEL_REASON:
        raise _api_error(422, "TRADE_GUARD_BATCH_CANCEL_INVALID", f"撤单原因不能超过 {_MAX_CANCEL_REASON} 个字符")
    try:
        return await _admin_service().batch_cancel(
            aid,
            payload.order_ids,
            contract,
            user.username,
            reason,
        )
    except TradeGuardSelectionError as exc:
        raise _api_error(422, "TRADE_GUARD_BATCH_CANCEL_INVALID", str(exc)) from exc
    except LookupError as exc:
        raise _api_error(404, "ACCOUNT_NOT_FOUND", str(exc)) from exc
    except ValueError as exc:
        raise _api_error(422, "TRADE_GUARD_BATCH_CANCEL_INVALID", str(exc)) from exc
    except SQLAlchemyError as exc:
        logger.exception("交易保护批量撤单写入失败 account_id=%s: %s", aid, exc)
        raise _api_error(503, "TRADE_GUARD_BATCH_CANCEL_FAILED", "批量撤单暂不可用，请稍后重试") from exc
