"""换月审计/风险事件的幂等写入 helper（换月计划与执行共用）。

``service``（计划状态机）与 ``executor``（实盘执行）都需要按 ``dedup_key``
写审计/风险事件；放在独立模块避免两者互相 import 形成模块环。只做单事务
内的 advisory lock + 查重 + add，不提交、不发单、不改状态机。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.risk_severity import RiskSeverity

from ...infrastructure.persistence.models import AuditLog, RiskEvent


async def _dedup_lock(session: AsyncSession, dedup_key: str) -> None:
    """同一 ``dedup_key`` 的“查-插”串行化（事务级 advisory lock）。

    ``audit_log``/``risk_events`` 的 ``detail.dedup_key`` 无唯一约束，仅查询在
    并发（维护重入/多进程）下会重复写。事务级锁提交/回滚自动释放，无需迁移。
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": dedup_key}
    )


async def _audit_once(
    session: AsyncSession,
    *,
    action: str,
    dedup_key: str,
    detail: dict[str, Any],
    actor: str = "system",
) -> None:
    """按 ``detail.dedup_key`` 幂等写审计（重复维护最多一次）。"""
    await _dedup_lock(session, dedup_key)
    exists = (
        await session.execute(
            select(AuditLog.id)
            .where(
                AuditLog.action == action,
                AuditLog.detail["dedup_key"].astext == dedup_key,
            )
            .limit(1)
        )
    ).first()
    if exists is not None:
        return
    session.add(AuditLog(action=action, actor=actor, detail={"dedup_key": dedup_key, **detail}))


async def _risk_once(
    session: AsyncSession,
    *,
    rule: str,
    severity: RiskSeverity,
    dedup_key: str,
    detail: dict[str, Any],
) -> None:
    """按 ``detail.dedup_key`` 幂等写风险事件。"""
    await _dedup_lock(session, dedup_key)
    exists = (
        await session.execute(
            select(RiskEvent.id)
            .where(
                RiskEvent.rule == rule,
                RiskEvent.detail["dedup_key"].astext == dedup_key,
            )
            .limit(1)
        )
    ).first()
    if exists is not None:
        return
    session.add(
        RiskEvent(
            rule=rule,
            severity=severity,
            detail={"dedup_key": dedup_key, **detail},
        )
    )
