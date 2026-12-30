"""交易保护风险事件已读状态：查询/幂等写入（派生读状态，不改 risk_events）。

表 ``trade_guard_event_acks`` 只记录“某登录用户已读某账号某条风险事件”，
主键 ``(user_id, risk_event_id)``；``risk_events`` 保持 append-only，本模块
只读取风险事件、不更新其行。审计写 ``trade_guard.risk.ack``。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ...infrastructure.persistence.models import (
    AuditLog,
    RiskEvent,
    TradeAccount,
    TradeGuardEventAck,
)
from .trade_guard_policy import TRADE_GUARD_RISK_RULES

RECENT_RISK_LIMIT = 20


def _actor(value: str) -> str:
    return (value or "unknown")[:64]


async def recent_guard_events(session: AsyncSession, account_id: int) -> list[RiskEvent]:
    """该账号最近 N 条 TRADE_GUARD_* 风险事件（id 倒序）。"""
    rows = (
        (
            await session.execute(
                select(RiskEvent)
                .where(
                    RiskEvent.rule.in_(TRADE_GUARD_RISK_RULES),
                    RiskEvent.detail["account_id"].astext == str(int(account_id)),
                )
                .order_by(RiskEvent.id.desc())
                .limit(RECENT_RISK_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def load_acknowledged_ids(
    session: AsyncSession,
    *,
    user_id: int,
    account_id: int,
    risk_ids: list[int],
) -> set[int]:
    """该用户在该账号下已确认的给定风险事件 id 集合。"""
    if not risk_ids:
        return set()
    rows = (
        (
            await session.execute(
                select(TradeGuardEventAck.risk_event_id).where(
                    TradeGuardEventAck.user_id == int(user_id),
                    TradeGuardEventAck.account_id == int(account_id),
                    TradeGuardEventAck.risk_event_id.in_(risk_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    return {int(item) for item in rows}


async def acknowledge_risk_events(
    db: Any,
    account_id: int,
    event_ids: list[int],
    *,
    viewer_user_id: int,
    actor: str,
    now: datetime,
) -> dict[str, Any]:
    """把指定风险事件标为当前用户已读（幂等；仅该账号 TRADE_GUARD_* 事件）。

    返回 ``{"acknowledged_ids": [...], "unread_count": N}``；``unread_count``
    为最近风险事件（与 status 同窗口）中该用户尚未确认的数量。整批校验失败
    不写入任何 ack/audit；写入仅针对 ``viewer_user_id``，不影响其他用户。
    """
    if len(event_ids) == 0:
        raise ValueError("event_ids 不能为空")
    if len(event_ids) > 200:
        raise ValueError("event_ids 最多 200 个")
    unique_ids = list(dict.fromkeys(int(item) for item in event_ids))
    if any(item <= 0 for item in unique_ids):
        raise ValueError("event_ids 必须为正整数")
    if int(viewer_user_id) <= 0:
        raise ValueError("viewer_user_id 非法")
    who = _actor(actor)
    async with db.session() as session:
        account = await session.get(TradeAccount, int(account_id))
        if account is None:
            raise LookupError(f"交易账号 {account_id} 不存在")
        allowed_ids = set(
            (
                await session.execute(
                    select(RiskEvent.id).where(
                        RiskEvent.id.in_(unique_ids),
                        RiskEvent.rule.in_(TRADE_GUARD_RISK_RULES),
                        RiskEvent.detail["account_id"].astext == str(int(account_id)),
                    )
                )
            )
            .scalars()
            .all()
        )
        invalid = [event_id for event_id in unique_ids if event_id not in allowed_ids]
        if invalid:
            raise ValueError("包含不属于该账号或非交易保护的风险事件 ID：" + "、".join(str(item) for item in invalid))
        insert_stmt = (
            pg_insert(TradeGuardEventAck)
            .values(
                [
                    {
                        "user_id": int(viewer_user_id),
                        "risk_event_id": event_id,
                        "account_id": int(account_id),
                        "acknowledged_at": now,
                    }
                    for event_id in unique_ids
                ]
            )
            .on_conflict_do_nothing(index_elements=["user_id", "risk_event_id"])
            .returning(TradeGuardEventAck.risk_event_id)
        )
        newly_acknowledged = [int(item) for item in (await session.execute(insert_stmt)).scalars().all()]
        recent_ids = [int(row.id) for row in await recent_guard_events(session, account_id)]
        acked_recent = await load_acknowledged_ids(
            session,
            user_id=int(viewer_user_id),
            account_id=int(account_id),
            risk_ids=recent_ids,
        )
        unread_count = len([event_id for event_id in recent_ids if event_id not in acked_recent])
        session.add(
            AuditLog(
                action="trade_guard.risk.ack",
                actor=who,
                detail={
                    "account_id": int(account_id),
                    "event_ids": unique_ids,
                    "newly_acknowledged_ids": newly_acknowledged,
                    "already_acknowledged_count": len(unique_ids) - len(newly_acknowledged),
                    "unread_count": unread_count,
                },
            )
        )
    return {"acknowledged_ids": unique_ids, "unread_count": unread_count}


__all__ = [
    "RECENT_RISK_LIMIT",
    "acknowledge_risk_events",
    "load_acknowledged_ids",
    "recent_guard_events",
]
