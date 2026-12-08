"""交易指令 outbox 只读观测 API（O1-D）。

边界（docs/agents/order-outbox-design.md §11.2 / §15.2）：
- **只读**：本路由不修改 outbox 行、不触发重放/清理/投递，也不读取开关
  O4-D 硬切后的唯一 outbox 观测入口；
- 鉴权：``summary`` / 列表仅 admin（``require_admin`` 显式校验，直调路由
  函数同样生效）；详情 owner/admin，
  普通用户只能看到自有 ``trade_accounts.owner_id`` 名下账号的行，越权与
  不存在统一 404（不泄露他人指令是否存在）；
- 状态/来源做大小写归一 + 白名单校验，未知值 422（不静默返回空集）；
  ``limit`` 默认 100、上限 200，非法 422；
- payload 只经 application 白名单摘要输出，任何接口都不返回完整 payload；
  ``last_error`` 仅 admin 可见（普通用户只看 ``result_code``）；
- 查询异常统一 503，不向调用方回显 SQL/连接细节（按现有 API 错误格式）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from ..application.execution import order_outbox_observability as observability
from ..infrastructure.persistence.models import (
    ORDER_OUTBOX_SOURCES,
    ORDER_OUTBOX_STATUSES,
)
from .auth import CurrentUser, require_admin

router = APIRouter(prefix="/api/trading/outbox", tags=["trading-outbox"])

FILTER_INVALID = "OUTBOX_FILTER_INVALID"
OBSERVABILITY_UNAVAILABLE = "OUTBOX_OBSERVABILITY_UNAVAILABLE"


def _normalize_filter(
    value: str | None, allowed: tuple[str, ...], field: str
) -> str | None:
    """状态/来源归一 + 校验；空串按未传处理，未知值 422。"""
    if value is None:
        return None
    normalized = str(value).strip().upper()
    if not normalized:
        return None
    if normalized not in allowed:
        raise HTTPException(
            status_code=422,
            detail={
                "code": FILTER_INVALID,
                "message": f"{field} 非法",
                "context": {
                    "field": field,
                    "value": str(value),
                    "allowed": list(allowed),
                },
            },
        )
    return normalized


def _validate_limit(limit: int) -> int:
    """直接调用路由函数（绕过 FastAPI 的 Query 约束）时仍 fail-closed。"""
    value = int(limit)
    if value < 1 or value > observability.MAX_LIST_LIMIT:
        raise HTTPException(
            status_code=422,
            detail={
                "code": FILTER_INVALID,
                "message": f"limit 必须在 1..{observability.MAX_LIST_LIMIT}",
                "context": {
                    "field": "limit",
                    "value": value,
                    "max": observability.MAX_LIST_LIMIT,
                },
            },
        )
    return value


async def _visible_account_ids(user: CurrentUser) -> list[int] | None:
    """admin → None（全部）；普通用户 → 自有账号 id（可能为空列表）。"""
    if user.role == "admin":
        return None
    owner_id = int(user.id) if getattr(user, "id", None) is not None else None
    if owner_id is None:
        return []
    return await observability.account_ids_for_owner(owner_id)


def _unavailable() -> HTTPException:
    """查询失败固定 503（不回显内部异常原文/SQL）。"""
    return HTTPException(
        status_code=503,
        detail={
            "code": OBSERVABILITY_UNAVAILABLE,
            "message": "outbox 观测数据暂不可用",
        },
    )


@router.get("/summary")
async def outbox_summary(user: CurrentUser) -> dict[str, Any]:
    """outbox 概览：状态计数、最老非终态年龄、max_attempt、来源/账号汇总。"""
    await require_admin(user)
    try:
        return await observability.summary()
    except Exception as exc:  # noqa: BLE001 - 查询失败不能 500 泄漏 SQL
        raise _unavailable() from exc


@router.get("")
async def list_outbox(
    user: CurrentUser,
    status: str | None = None,
    source: str | None = None,
    account_id: int | None = None,
    limit: int = Query(
        default=observability.DEFAULT_LIST_LIMIT,
        ge=1,
        le=observability.MAX_LIST_LIMIT,
    ),
) -> dict[str, Any]:
    """outbox 状态列表（最新在前；payload 不回显，仅 admin 可见 last_error）。"""
    await require_admin(user)
    normalized_status = _normalize_filter(status, ORDER_OUTBOX_STATUSES, "status")
    normalized_source = _normalize_filter(source, ORDER_OUTBOX_SOURCES, "source")
    limit_value = _validate_limit(limit)
    if account_id is not None and int(account_id) <= 0:
        raise HTTPException(
            status_code=422,
            detail={
                "code": FILTER_INVALID,
                "message": "account_id 必须为正整数",
                "context": {"field": "account_id", "value": int(account_id)},
            },
        )
    try:
        result = await observability.list_entries(
            status=normalized_status,
            source=normalized_source,
            account_id=int(account_id) if account_id is not None else None,
            limit=limit_value,
        )
    except Exception as exc:  # noqa: BLE001 - 查询失败不能 500 泄漏 SQL
        raise _unavailable() from exc
    return {
        "outbox": result["items"],
        "count": result["count"],
        "limit": result["limit"],
        "filters": {
            "status": normalized_status,
            "source": normalized_source,
            "account_id": int(account_id) if account_id is not None else None,
        },
    }


@router.get("/{outbox_id}")
async def get_outbox(outbox_id: str, user: CurrentUser) -> dict[str, Any]:
    """单条详情（owner/admin）；普通用户不返回完整 payload 与 last_error。"""
    account_ids = await _visible_account_ids(user)
    try:
        entry = await observability.get_entry(
            outbox_id,
            account_ids=account_ids,
            include_last_error=user.role == "admin",
        )
    except Exception as exc:  # noqa: BLE001 - 查询失败不能 500 泄漏 SQL
        raise _unavailable() from exc
    if entry is None:
        # 越权与不存在统一 404，不泄露他人指令是否存在。
        raise HTTPException(status_code=404, detail="outbox 指令不存在")
    return entry


__all__ = ["router"]
