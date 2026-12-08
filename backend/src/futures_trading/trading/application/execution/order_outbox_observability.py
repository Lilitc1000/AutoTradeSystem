"""order_outbox 只读观测服务（O1-D）。

边界与不变量（docs/agents/order-outbox-design.md §11.2 / §12）：
- **只读**：本模块只执行 SELECT，绝不修改 outbox 行，不触发重放/清理/投递；
- 状态/来源计数、`oldest_pending_age_seconds`（只统计非终态
  PENDING/CLAIMED/PUBLISHED，过期优先口径与 O1-A 一致）、`max_attempt`、
  `dead_count` 与按 source/account 汇总；
- payload 只输出白名单摘要（``_PAYLOAD_SUMMARY_KEYS``）并硬剔除凭据/前置类
  键，任何接口都不返回完整 payload；
- 账号归属：调用方传 ``account_ids``（普通用户=自有账号，admin=None 全部），
  本模块不读取请求上下文，保持 application 层无 HTTP 依赖；
- 时间沿用 O1-A/models 口径（``datetime.now(UTC)`` 与 timestamptz 差值，
  不做 +8 转换）；年龄只做差值，不参与业务判定；
- ``health_summary`` 失败/超时只返回 ``{"status": "unknown"}``，绝不向
  ``/healthz`` 抛异常（健康检查不得因 outbox 观测失败而失败）。

本模块不被 producer/consumer/dispatcher 调用，也不读开关
O4-D 硬切后 outbox 为唯一交易指令投递路径；观测只读，不参与投递开关。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import (
    ORDER_OUTBOX_SOURCES,
    ORDER_OUTBOX_STATUSES,
    OrderOutbox,
    TradeAccount,
)
from .order_outbox import ACTIVE_STATUSES, STATUS_DEAD, normalize_decimal

logger = logging.getLogger(__name__)

DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 200
# healthz 内 outbox 摘要的硬超时：DB 抖动/表缺失只降级 unknown，不拖慢探针。
HEALTH_TIMEOUT_SECONDS = 1.0

# payload 白名单：只回显信封/业务摘要字段，绝不回显完整 payload。
_PAYLOAD_SUMMARY_KEYS = (
    "outbox_id",
    "batch_id",
    "leg_no",
    "leg_count",
    "source",
    "instance_id",
    "signal_id",
    "contract",
    "symbol",
    "direction",
    "offset",
    "quantity",
    "price_type",
    "limit_price",
    "stop_loss_price",
    "take_profit_price",
    "trailing_mode",
    "trail_distance",
    "round_id",
    "account_id",
    "expires_at",
)

# 兜底硬剔除：即使白名单误加也绝不外泄账号凭据/柜台前置/认证信息。
_PAYLOAD_FORBIDDEN_KEYS = frozenset(
    {
        "password",
        "encrypted_password",
        "auth_code",
        "encrypted_auth_code",
        "app_id",
        "user_id",
        "md_front",
        "trade_front",
        "token",
        "secret",
        "api_key",
    }
)


def _now(value: datetime | None = None) -> datetime:
    """观测时间基准（aware；与 models.utc_now / O1-A 同口径，不做 +8）。"""
    return value if value is not None else datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    """DB timestamptz 正常返回 aware；兼容测试替身/历史 naive 值按 UTC 解释。"""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _fmt_decimal(value: Decimal | None) -> str | None:
    """Decimal → str；归一逻辑复用 order_outbox（全模块只有一处 Decimal 归一）。"""
    if value is None:
        return None
    return normalize_decimal(value)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _payload_summary(payload: Any) -> dict[str, Any]:
    """payload → 白名单摘要；非 dict/缺失返回空 dict，绝不透传原文。"""
    if not isinstance(payload, dict):
        return {}
    summary: dict[str, Any] = {}
    for key in _PAYLOAD_SUMMARY_KEYS:
        if key in payload and key.lower() not in _PAYLOAD_FORBIDDEN_KEYS:
            summary[key] = payload[key]
    return summary


def _serialize_row(
    row: OrderOutbox,
    *,
    include_payload_summary: bool,
    include_last_error: bool,
) -> dict[str, Any]:
    """行 → 观测视图（只含必要字段；payload 只给脱敏摘要）。"""
    out: dict[str, Any] = {
        "outbox_id": row.outbox_id,
        "batch_id": row.batch_id,
        "leg_no": int(row.leg_no),
        "leg_count": int(row.leg_count),
        "source": row.source,
        "account_id": int(row.account_id) if row.account_id is not None else None,
        "instance_id": row.instance_id,
        "signal_id": row.signal_id,
        "order_id": row.order_id,
        "contract": row.contract,
        "symbol": row.symbol,
        "direction": row.direction,
        "offset": row.offset,
        "quantity": _fmt_decimal(row.quantity),
        "status": row.status,
        "attempt_count": int(row.attempt_count),
        "result_code": row.result_code,
        "next_attempt_at": _iso(row.next_attempt_at),
        "expires_at": _iso(row.expires_at),
        "last_published_at": _iso(row.last_published_at),
        "last_ack_at": _iso(row.last_ack_at),
        "terminal_at": _iso(row.terminal_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }
    if include_last_error:
        out["last_error"] = row.last_error
    if include_payload_summary:
        out["payload_summary"] = _payload_summary(row.payload)
        out["payload_redacted"] = True
    return out


def _scope_clauses(account_ids: list[int] | None) -> list[Any]:
    """归属过滤子句：``None`` = 全量（admin）；空/非空列表都按 ``in_`` 收窄。"""
    if account_ids is None:
        return []
    return [OrderOutbox.account_id.in_([int(value) for value in account_ids])]


async def account_ids_for_owner(owner_id: int) -> list[int]:
    """该 owner 名下交易账号 id（只读；普通用户观测归属口径）。

    不调用 ``AccountService.list_accounts``——那条路径会附带运行态快照
    （Redis/CTP），观测接口不应为其引入额外依赖。
    """
    async with database.session() as session:
        rows = (
            await session.execute(
                select(TradeAccount.id).where(TradeAccount.owner_id == int(owner_id))
            )
        ).scalars()
        return [int(value) for value in rows]


async def _aggregate(
    session: AsyncSession,
    account_ids: list[int] | None,
    *,
    current: datetime,
    include_breakdown: bool,
) -> dict[str, Any]:
    """核心聚合：状态计数 + 非终态最老年龄 + max_attempt +（可选）分组。"""
    scope = _scope_clauses(account_ids)
    counts: dict[str, int] = {status: 0 for status in ORDER_OUTBOX_STATUSES}
    status_rows = (
        await session.execute(
            select(OrderOutbox.status, func.count(OrderOutbox.id))
            .where(*scope)
            .group_by(OrderOutbox.status)
        )
    ).all()
    for status, count in status_rows:
        counts[str(status)] = counts.get(str(status), 0) + int(count)
    total = sum(counts.values())

    oldest = (
        await session.execute(
            select(func.min(OrderOutbox.created_at)).where(
                *scope, OrderOutbox.status.in_(ACTIVE_STATUSES)
            )
        )
    ).scalar_one_or_none()
    oldest_age: float | None = None
    if oldest is not None:
        oldest_age = max(
            0.0, round((current - _aware(oldest)).total_seconds(), 3)
        )

    max_attempt = int(
        (
            await session.execute(
                select(func.max(OrderOutbox.attempt_count)).where(*scope)
            )
        ).scalar_one()
        or 0
    )

    data: dict[str, Any] = {
        "total": total,
        "by_status": counts,
        "dead_count": counts.get(STATUS_DEAD, 0),
        "oldest_pending_age_seconds": oldest_age,
        "max_attempt": max_attempt,
    }
    if not include_breakdown:
        return data

    source_by_status: dict[str, dict[str, Any]] = {
        source: {"source": source, "total": 0, "by_status": {}}
        for source in ORDER_OUTBOX_SOURCES
    }
    source_rows = (
        await session.execute(
            select(
                OrderOutbox.source,
                OrderOutbox.status,
                func.count(OrderOutbox.id),
            )
            .where(*scope)
            .group_by(OrderOutbox.source, OrderOutbox.status)
        )
    ).all()
    for source, status, count in source_rows:
        view = source_by_status.setdefault(
            str(source), {"source": str(source), "total": 0, "by_status": {}}
        )
        view["total"] += int(count)
        view["by_status"][str(status)] = int(count)
    data["by_source"] = list(source_by_status.values())

    account_by_status: dict[int | None, dict[str, Any]] = {}
    account_rows = (
        await session.execute(
            select(
                OrderOutbox.account_id,
                OrderOutbox.status,
                func.count(OrderOutbox.id),
            )
            .where(*scope)
            .group_by(OrderOutbox.account_id, OrderOutbox.status)
        )
    ).all()
    for account_id, status, count in account_rows:
        key = int(account_id) if account_id is not None else None
        view = account_by_status.setdefault(
            key, {"account_id": key, "total": 0, "by_status": {}}
        )
        view["total"] += int(count)
        view["by_status"][str(status)] = int(count)
    data["by_account"] = sorted(
        account_by_status.values(),
        key=lambda item: (item["account_id"] is None, item["account_id"] or 0),
    )
    return data


async def summary(
    *,
    account_ids: list[int] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """outbox 概览（admin）：状态计数/最老非终态年龄/最大尝试/来源与账号汇总。"""
    current = _now(now)
    async with database.session() as session:
        data = await _aggregate(
            session, account_ids, current=current, include_breakdown=True
        )
    data["generated_at"] = current.isoformat()
    return data


async def list_entries(
    *,
    status: str | None = None,
    source: str | None = None,
    account_id: int | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
    account_ids: list[int] | None = None,
) -> dict[str, Any]:
    """状态列表（admin）；最新在前，``limit`` 已由调用方校验（1..200）。"""
    limit = int(limit)
    if limit < 1 or limit > MAX_LIST_LIMIT:
        raise ValueError(f"outbox limit 必须在 1..{MAX_LIST_LIMIT}")
    stmt = select(OrderOutbox).order_by(
        OrderOutbox.created_at.desc(), OrderOutbox.id.desc()
    )
    scope = _scope_clauses(account_ids)
    if scope:
        stmt = stmt.where(*scope)
    if status is not None:
        stmt = stmt.where(OrderOutbox.status == status)
    if source is not None:
        stmt = stmt.where(OrderOutbox.source == source)
    if account_id is not None:
        stmt = stmt.where(OrderOutbox.account_id == int(account_id))
    stmt = stmt.limit(limit)
    async with database.session() as session:
        rows = (await session.execute(stmt)).scalars().all()
    items = [
        _serialize_row(
            row, include_payload_summary=False, include_last_error=True
        )
        for row in rows
    ]
    return {"items": items, "count": len(items), "limit": limit}


async def get_entry(
    outbox_id: str,
    *,
    account_ids: list[int] | None = None,
    include_last_error: bool = False,
) -> dict[str, Any] | None:
    """单条详情（owner/admin）；越权与不存在统一返回 ``None``（路由映射 404）。

    ``account_ids=None`` 表示不按账号收窄（admin）；普通用户传自有账号列表，
    ``account_id IS NULL``（账号已删除）的行因此不会可见。
    """
    stmt = select(OrderOutbox).where(OrderOutbox.outbox_id == outbox_id)
    scope = _scope_clauses(account_ids)
    if scope:
        stmt = stmt.where(*scope)
    async with database.session() as session:
        row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        return None
    return _serialize_row(
        row,
        include_payload_summary=True,
        include_last_error=include_last_error,
    )


async def health_summary(
    *,
    now: datetime | None = None,
    timeout_seconds: float = HEALTH_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """healthz 用精简摘要；查询失败/超时只标 unknown，绝不抛出。"""

    async def _read() -> dict[str, Any]:
        async with database.session() as session:
            return await _aggregate(
                session, None, current=_now(now), include_breakdown=False
            )

    try:
        data = await asyncio.wait_for(_read(), timeout=timeout_seconds)
    except Exception as exc:  # noqa: BLE001 - healthz 不得因观测查询失败而失败
        logger.warning("outbox 健康摘要查询失败（标记 unknown）：%s", exc)
        return {"status": "unknown"}
    return {"status": "ok", **data}


__all__ = [
    "DEFAULT_LIST_LIMIT",
    "HEALTH_TIMEOUT_SECONDS",
    "MAX_LIST_LIMIT",
    "account_ids_for_owner",
    "get_entry",
    "health_summary",
    "list_entries",
    "summary",
]
