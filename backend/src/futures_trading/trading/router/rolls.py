"""换月计划 API（Wave RC-G3）：列表/详情/手工创建（dry_run 预检）/人工干预。

边界（设计 §14.3）：
- 只做鉴权、参数校验、HTTP 状态码映射；计划创建/查询/权限在 ``roll_service``，
  人工状态转换在 ``roll_executor`` 的公开入口；本模块不直接操作 ORM。
- 账号隔离：列表沿用 ``resolve_account_scope``（普通用户只看本人账号；管理员
  显式 ``account_id``/``owner_id``/``aggregate`` 才扩围），详情/写操作按计划
  ``owner_id`` 校验，非 owner 一律 403 ``ROLL_FORBIDDEN``。
- 手工创建用于 SIM 验收/运维：``dry_run=true`` 只返回预检结果（无副作用），
  ``dry_run=false`` 只创建/复用计划（``WAITING_EXEC_BAR``），不直接下单。
- 本批不触发执行器、不改执行器状态机。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ...common.errors import ValidationError
from ..application.roll_service import (
    RollError,
    cancel_roll_plan,
    create_manual_plan,
    get_roll_plan,
    list_roll_plans,
    manual_resolve_roll_plan,
    preview_manual_plan,
    retry_roll_plan,
)
from ..infrastructure.persistence.models import ROLL_PLAN_STATUSES
from .account_scope import resolve_account_scope
from .auth import CurrentUser

router = APIRouter(prefix="/api/rolls", tags=["rolls"])

_PLAN_STATUSES = frozenset(ROLL_PLAN_STATUSES)
_VALIDATION_ERROR = "VALIDATION_ERROR"


class RollCreate(BaseModel):
    """手工创建/预检请求（设计 §14.3）。

    ``dry_run`` 默认 True：预检无副作用是安全默认，真实创建必须显式关闭。
    """

    account_id: int = Field(gt=0)
    symbol: str = Field(min_length=1, max_length=32)
    old_contract: str = Field(min_length=1, max_length=32)
    new_contract: str = Field(min_length=1, max_length=32)
    dry_run: bool = True


class RollAction(BaseModel):
    """重试/取消：原因可选（写审计），不修改成交与成交价。"""

    reason: str = Field(default="", max_length=500)


class RollResolve(BaseModel):
    """人工解决：确认已线下处理，原因必填（设计 §11）。"""

    reason: str = Field(min_length=1, max_length=500)


def _admin(user: CurrentUser) -> bool:
    return user.role == "admin"


def _invalid(message: str, **context: Any) -> HTTPException:
    """参数校验 422 也使用统一 ``{code, message, context}`` 错误体。"""
    return HTTPException(
        status_code=422,
        detail={
            "code": _VALIDATION_ERROR,
            "message": message,
            "context": context,
        },
    )


def _roll_error(exc: RollError) -> HTTPException:
    """业务错误 → 统一 ``{code, message, context}`` 错误体（契约 §8.1.1）。"""
    return HTTPException(
        status_code=exc.status_code,
        detail={
            "code": exc.code,
            "message": exc.message,
            "context": dict(exc.context),
        },
    )


@router.get("")
async def list_all(
    user: CurrentUser,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
    status: str | None = None,
) -> dict[str, Any]:
    """计划列表；默认只看本人 active+retained 账号下的计划。"""
    if status:
        status = status.upper()
        if status not in _PLAN_STATUSES:
            raise _invalid(f"未知换月计划状态：{status}", status=status)
    scope = await resolve_account_scope(
        user,
        account_id=account_id,
        owner_id=owner_id,
        aggregate=aggregate,
    )
    try:
        rows = await list_roll_plans(
            account_ids=scope["account_ids"],
            status=status,
        )
    except RollError as exc:
        raise _roll_error(exc) from exc
    return {
        "rolls": rows,
        "account_id": scope["account_id"],
        "owner_id": scope["owner_id"],
        "scope": scope["scope"],
        "aggregate": scope["aggregate"],
    }


@router.get("/{plan_id}")
async def detail(plan_id: str, user: CurrentUser) -> dict[str, Any]:
    """计划详情：腿、事件、风险事件、失败原因与成本（无基准价 NOT_APPLICABLE）。"""
    try:
        return await get_roll_plan(
            plan_id, owner_id=int(user.id), is_admin=_admin(user)
        )
    except RollError as exc:
        raise _roll_error(exc) from exc


@router.post("")
async def create(payload: RollCreate, user: CurrentUser) -> dict[str, Any]:
    """手工创建/预检：dry_run 返回预检结果；否则创建/复用计划，不直接下单。"""
    kwargs: dict[str, Any] = {
        "account_id": payload.account_id,
        "symbol": payload.symbol.strip(),
        "old_contract": payload.old_contract.strip(),
        "new_contract": payload.new_contract.strip(),
        "owner_id": int(user.id),
        "is_admin": _admin(user),
    }
    try:
        if payload.dry_run:
            return await preview_manual_plan(**kwargs)
        return await create_manual_plan(**kwargs, actor=user.username)
    except RollError as exc:
        raise _roll_error(exc) from exc
    except ValidationError as exc:
        raise _invalid(str(exc)) from exc


@router.post("/{plan_id}/retry")
async def retry(
    plan_id: str, payload: RollAction, user: CurrentUser
) -> dict[str, Any]:
    """人工重试：仅 ``MANUAL_REQUIRED``/``RETRY_WAIT``，否则 409。"""
    try:
        return await retry_roll_plan(
            plan_id,
            owner_id=int(user.id),
            is_admin=_admin(user),
            actor=user.username,
            reason=payload.reason.strip() or "manual_retry",
        )
    except RollError as exc:
        raise _roll_error(exc) from exc
    except ValidationError as exc:
        raise _invalid(str(exc)) from exc


@router.post("/{plan_id}/manual-resolve")
async def manual_resolve(
    plan_id: str, payload: RollResolve, user: CurrentUser
) -> dict[str, Any]:
    """人工确认已线下处理（原因必填）；仅 ``MANUAL_REQUIRED``。"""
    try:
        return await manual_resolve_roll_plan(
            plan_id,
            owner_id=int(user.id),
            is_admin=_admin(user),
            actor=user.username,
            reason=payload.reason,
        )
    except RollError as exc:
        raise _roll_error(exc) from exc
    except ValidationError as exc:
        raise _invalid(str(exc)) from exc


@router.post("/{plan_id}/cancel")
async def cancel(
    plan_id: str, payload: RollAction, user: CurrentUser
) -> dict[str, Any]:
    """取消未提交平旧/无成交的计划；已提交平旧或终态返回 409。"""
    try:
        return await cancel_roll_plan(
            plan_id,
            owner_id=int(user.id),
            is_admin=_admin(user),
            actor=user.username,
            reason=payload.reason.strip() or "manual_cancel",
        )
    except RollError as exc:
        raise _roll_error(exc) from exc
    except ValidationError as exc:
        raise _invalid(str(exc)) from exc


__all__ = ["router"]
