"""结算单拉取观测路由（G-01-E1-B）：summary / jobs + fetcher 心跳读取。

从 ``trading.py`` 原样迁出。admin-only、字段白名单、Redis 不可用降级行为不变；
``redis`` / ``_settlement_fetcher_heartbeat`` 等 patch 目标随符号迁移到本模块。
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import Annotated, Any

import redis.asyncio as redis
from fastapi import APIRouter, Query
from sqlalchemy import func, select

from ...common.settings import settings
from ..application import settlement_fetch as settlement_fetch_jobs
from ..infrastructure.persistence.models import (
    SETTLEMENT_FETCH_STATUSES,
    SettlementFetchJob,
)
from .auth import CurrentUser
from .trading_shared import _api_error, _is_admin, _session

router = APIRouter()
logger = logging.getLogger(__name__)

# 结算单拉取观测（Wave S3-C）：admin-only，白名单字段，不含原文/凭证/PII。
_SETTLEMENT_FETCH_JOB_FIELDS: tuple[str, ...] = (
    "account_id",
    "trading_day",
    "source",
    "status",
    "attempts",
    "next_attempt_at",
    "last_error_code",
    "last_error_msg",
    "settlement_id",
    "raw_bytes",
    "created_at",
    "updated_at",
)
_SETTLEMENT_FETCH_JOB_STATUSES = frozenset(SETTLEMENT_FETCH_STATUSES)
_SETTLEMENT_FETCH_ERROR_MSG_LIMIT = 256


def _require_admin(user: CurrentUser, action: str) -> None:
    """观测接口统一 admin 门禁（普通用户 403）。"""
    if not _is_admin(user):
        raise _api_error(403, "ADMIN_REQUIRED", f"仅管理员可{action}")


async def _settlement_fetcher_heartbeat() -> dict[str, Any]:
    """读 fetcher 心跳（Redis ``proc:settlement_fetcher:hb``，只读）。

    只返回存活状态/最近时间/年龄，不含账号、凭证或原文；Redis 不可用时
    降级为 ``alive=false`` + ``error=redis_unavailable``，不让观测接口 500。
    """
    key = f"{settings.redis_key_prefix}:proc:settlement_fetcher:hb"
    try:
        client = redis.from_url(settings.redis_url, decode_responses=True)
        try:
            value = await client.get(key)
        finally:
            await client.aclose()
    except Exception as exc:  # noqa: BLE001 - 观测接口不因 Redis 故障失败
        logger.warning("读取结算单 fetcher 心跳失败: %s", exc)
        return {
            "alive": False,
            "last_seen_at": None,
            "age_seconds": None,
            "error": "redis_unavailable",
        }
    if not value:
        return {"alive": False, "last_seen_at": None, "age_seconds": None}
    try:
        seen = datetime.fromisoformat(str(value))
    except ValueError:
        return {"alive": True, "last_seen_at": str(value), "age_seconds": None}
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    age = max(0, int((datetime.now(UTC) - seen).total_seconds()))
    return {"alive": True, "last_seen_at": seen.isoformat(), "age_seconds": age}


@router.get("/settlements/fetch/summary")
async def settlement_fetch_summary(user: CurrentUser) -> dict[str, Any]:
    """结算单自动拉取摘要（admin-only；W3-17）。

    计数/成功率来自 ``settlement_fetch.summarize``；fetcher 心跳来自 Redis。
    **绝不返回**原文、凭证、客户号或账号 PII（INV-S3-01）。
    """
    _require_admin(user, "查看结算单拉取摘要")
    summary = await settlement_fetch_jobs.summarize()
    summary["fetcher_heartbeat"] = await _settlement_fetcher_heartbeat()
    return summary


@router.get("/settlements/fetch/jobs")
async def settlement_fetch_jobs_list(
    user: CurrentUser,
    status: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """结算单拉取作业分页（admin-only；W3-17）。

    ``status`` 只接受合法状态枚举（大小写不敏感），非法值 422；响应字段是
    严格白名单——不含租约、hash、trigger，也不含原文/凭证/PII；
    ``last_error_msg`` 再次截断 256 字（DB 层已截断，防未来写入放大）。
    """
    _require_admin(user, "查看结算单拉取作业")
    if status is not None:
        normalized = status.strip().upper()
        if normalized not in _SETTLEMENT_FETCH_JOB_STATUSES:
            raise _api_error(
                422,
                "SETTLEMENT_FETCH_STATUS_INVALID",
                f"未知作业状态：{status}",
                status=status,
            )
        status = normalized
    async with _session() as session:
        filters: list[Any] = []
        if status is not None:
            filters.append(SettlementFetchJob.status == status)
        count_stmt = select(func.count()).select_from(SettlementFetchJob)
        if filters:
            count_stmt = count_stmt.where(*filters)
        total = (await session.execute(count_stmt)).scalar_one()
        rows = (
            (
                await session.execute(
                    select(SettlementFetchJob)
                    .where(*filters)
                    .order_by(
                        SettlementFetchJob.updated_at.desc(),
                        SettlementFetchJob.id.desc(),
                    )
                    .offset((page - 1) * limit)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
    items: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {}
        for field in _SETTLEMENT_FETCH_JOB_FIELDS:
            value = getattr(row, field)
            if isinstance(value, (date, datetime)):
                value = value.isoformat()
            elif field == "last_error_msg" and isinstance(value, str):
                value = value[:_SETTLEMENT_FETCH_ERROR_MSG_LIMIT]
            item[field] = value
        items.append(item)
    return {
        "jobs": items,
        "total": total,
        "page": page,
        "limit": limit,
        "status": status,
    }
