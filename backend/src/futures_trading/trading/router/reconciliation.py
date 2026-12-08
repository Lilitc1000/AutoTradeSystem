"""对账状态路由（G-01-E1-G）：CTP 对账结果按账号隔离读取。

从 ``trading.py`` 原样迁出 ``GET /reconciliation`` 及其解析/聚合 helper，保持
path/method/schema/tags/operationId 与 Redis 不可用降级行为不变。账号键
``{prefix}:trade:reconcile:<account_id>`` 优先，旧全局键仅兼容读取；全局预检
degraded 必须覆盖账号级旧 ok=true（P2-13），非 dict/非法 JSON 按 unknown 返回。
"""

from __future__ import annotations

import json
from typing import Any

import redis.asyncio as redis
from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from ..application.execution.reconcile_status import ReconcileFailureClass
from ..application.execution.reconcile_status_store import RECONCILE_KEY, reconcile_key
from ..infrastructure.persistence.models import TradeAccount
from . import trading_shared as shared
from .account_scope import resolve_account_scope
from .auth import CurrentUser
from .trading_shared import _is_admin, _session

router = APIRouter()

_RECONCILE_STATUS_DEFAULTS: dict[str, Any] = {
    "error_class": None,
    "last_sync_at": None,
    "last_success_at": None,
    "retry_count": 0,
    "next_retry_at": None,
    "external_orders": None,
    "external_trades": None,
    "backfill_stats": None,
    # 旧 payload 无 block：由 ok 推导；unknown 保持 None（状态不可知）。
    "block": None,
}


def _parse_reconcile_payload(raw: object) -> dict[str, Any] | None:
    """解析 Redis 对账 JSON；非 dict/非法 JSON 一律 None（按 unknown，不 500）。"""
    if raw is None:
        return None
    if isinstance(raw, bytes):
        try:
            raw = raw.decode()
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _reconcile_status_from_payload(payload: object) -> dict[str, Any]:
    """补齐新字段默认值；旧 payload（无 error_class 等）原样兼容。

    非 dict（``[]``/``"x"``/``123``/``null``）按 unknown 返回，不抛 500。
    """
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "status": "unknown",
            "checked_at": None,
            "diffs": [],
            **_RECONCILE_STATUS_DEFAULTS,
        }
    status = {
        **_RECONCILE_STATUS_DEFAULTS,
        **payload,
        "status": payload.get("status") or ("ready" if payload.get("ok") else "error"),
    }
    if not isinstance(status.get("block"), bool):
        status["block"] = not bool(status.get("ok"))
    return status


def _degraded_overlay(legacy: dict[str, Any]) -> dict[str, Any]:
    """全局预检 degraded 覆盖账号级聚合：不能被账号旧 ok=true 掩盖。"""
    return {
        "ok": False,
        "status": "degraded",
        "error_class": legacy.get("error_class") or "UNKNOWN",
        "block": True,
        "degraded": True,
        "checked_at": legacy.get("checked_at"),
        "last_sync_at": legacy.get("last_sync_at"),
        "last_success_at": legacy.get("last_success_at"),
        "retry_count": legacy.get("retry_count") or 0,
        "next_retry_at": legacy.get("next_retry_at"),
        "external_orders": legacy.get("external_orders"),
        "external_trades": legacy.get("external_trades"),
        "backfill_stats": legacy.get("backfill_stats"),
        "failures": legacy.get("failures") or [],
    }


def _aggregate_reconcile_fields(known: list[dict[str, Any]]) -> dict[str, Any]:
    """多账号聚合：顶层也带新字段（明细仍在 accounts 内逐账号独立）。"""
    if not known:
        return {**_RECONCILE_STATUS_DEFAULTS, "error_class": None}
    failed = [item for item in known if not item.get("ok")]
    if failed:
        error_class = str(failed[0].get("error_class") or "UNKNOWN")
    elif any(
        str(item.get("error_class") or "") == ReconcileFailureClass.EXTERNAL_BACKFILL
        for item in known
    ):
        error_class = str(ReconcileFailureClass.EXTERNAL_BACKFILL)
    else:
        error_class = str(ReconcileFailureClass.NONE)
    external_orders = [
        int(item["external_orders"])
        for item in known
        if item.get("external_orders") is not None
    ]
    external_trades = [
        int(item["external_trades"])
        for item in known
        if item.get("external_trades") is not None
    ]
    next_retries = [
        str(item["next_retry_at"]) for item in known if item.get("next_retry_at")
    ]
    return {
        "error_class": error_class,
        "last_sync_at": max(
            (str(item.get("last_sync_at") or "") for item in known), default=""
        )
        or None,
        "last_success_at": max(
            (str(item.get("last_success_at") or "") for item in known), default=""
        )
        or None,
        "retry_count": max((int(item.get("retry_count") or 0) for item in known), default=0),
        "next_retry_at": min(next_retries) if next_retries else None,
        "external_orders": sum(external_orders) if external_orders else None,
        "external_trades": sum(external_trades) if external_trades else None,
        "backfill_stats": None,
        "block": any(bool(item.get("block")) for item in known),
    }


@router.get("/reconciliation")
async def reconciliation_status(
    user: CurrentUser,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
) -> dict[str, object]:
    """交易出口最近一次 CTP 对账结果（W2-09：按账号隔离）。

    有 account_id 时只读 ``trade:reconcile:<account_id>``；旧全局键仅当
    账号键不存在时兼容读取并标注 ``legacy=true``，不作为唯一判定来源。
    P2-01：默认只读取当前用户自有账号（管理员），显式 ``owner_id``/``aggregate``
    才扩到他人/全量。
    """
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="仅管理员可查看对账状态")

    from ...common.settings import settings

    legacy_key = RECONCILE_KEY
    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        if account_id is not None:
            async with _session() as session:
                row = await session.get(TradeAccount, account_id)
            if row is None:
                raise HTTPException(
                    status_code=404, detail=f"交易账号 {account_id} 不存在"
                )
            owner_context = int(row.owner_id) if row.owner_id is not None else None
            account_raw = await client.get(reconcile_key(account_id))
            legacy_raw = await client.get(legacy_key)
            raw = account_raw if account_raw is not None else legacy_raw
            source = "account" if account_raw is not None else "legacy"
            if raw is None:
                return {
                    "ok": False,
                    "status": "unknown",
                    "checked_at": None,
                    "diffs": [],
                    **_RECONCILE_STATUS_DEFAULTS,
                    "account_id": account_id,
                    "owner_id": owner_context,
                    "scope": "account",
                    "aggregate": False,
                    "source": source,
                }
            legacy_payload = (
                _reconcile_status_from_payload(_parse_reconcile_payload(legacy_raw))
                if legacy_raw is not None
                else None
            )
            payload = _reconcile_status_from_payload(_parse_reconcile_payload(raw))
            # 全局预检 degraded 优先于账号级旧 ok=true：不能掩盖不可用状态。
            if legacy_payload is not None and legacy_payload.get("status") == "degraded":
                payload.update(_degraded_overlay(legacy_payload))
            payload.update(
                {
                    "account_id": account_id,
                    "owner_id": owner_context,
                    "scope": "account",
                    "aggregate": False,
                    "source": source,
                }
            )
            return payload

        scope = await resolve_account_scope(
            user,
            account_id=None,
            owner_id=owner_id,
            aggregate=aggregate,
            db=shared.database,
        )
        if scope["account_ids"] is None:
            async with _session() as session:
                account_ids = list(
                    (
                        await session.execute(
                            select(TradeAccount.id).order_by(TradeAccount.id)
                        )
                    )
                    .scalars()
                    .all()
                )
        else:
            account_ids = list(scope["account_ids"])
        accounts: dict[str, Any] = {}
        for target in account_ids:
            raw = await client.get(reconcile_key(target))
            accounts[str(target)] = (
                _reconcile_status_from_payload(_parse_reconcile_payload(raw))
                if raw is not None
                else None
            )
        legacy_raw = await client.get(legacy_key)
        legacy_payload = (
            _reconcile_status_from_payload(_parse_reconcile_payload(legacy_raw))
            if legacy_raw is not None
            else None
        )
        known = [item for item in accounts.values() if item is not None]
        if not known and legacy_raw is None:
            return {
                "ok": False,
                "status": "unknown",
                "checked_at": None,
                "diffs": [],
                **_RECONCILE_STATUS_DEFAULTS,
                "account_id": None,
                "accounts": accounts,
                "owner_id": scope["owner_id"],
                "scope": scope["scope"],
                "aggregate": scope["aggregate"],
                "source": "account",
            }
        result: dict[str, Any] = {
            "ok": bool(known) and all(bool(item.get("ok")) for item in known),
            "status": (
                "unknown"
                if not known
                else "ready"
                if all(bool(item.get("ok")) for item in known)
                else "error"
            ),
            "checked_at": max(
                (str(item.get("checked_at") or "") for item in known), default=None
            )
            or None,
            "diffs": [
                f"账号 {target}: {diff}"
                for target, item in accounts.items()
                if item
                for diff in (item.get("position_diffs") or [])
                + (item.get("order_diffs") or [])
                + (item.get("trade_diffs") or [])
            ],
            "account_id": None,
            "accounts": accounts,
            **_aggregate_reconcile_fields(known),
            "owner_id": scope["owner_id"],
            "scope": scope["scope"],
            "aggregate": scope["aggregate"],
            "legacy": legacy_payload,
            "source": "account",
        }
        # P2-13：全局预检 degraded 必须让聚合顶层 ok=false/error_class/block
        # 一致，不能被账号级旧 ok=true 掩盖。
        if legacy_payload is not None and legacy_payload.get("status") == "degraded":
            result.update(_degraded_overlay(legacy_payload))
        return result
    finally:
        await client.aclose()
