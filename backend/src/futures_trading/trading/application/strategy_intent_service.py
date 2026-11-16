"""新 OrderIntent 维护路径（B8）：活动态常量与取消入口。

``strategy_order_intents`` 是唯一活动 intent 表（INV-MIG-04）；旧
``strategy_pending_signals`` 已由 B8-A migration 归档重命名，账号/实例/用户
维护路径不得再查询或双写旧表。本模块只承担“停止/切换/删除时取消尚未生效的
intent”，运行时创建与执行归 ``strategy_ir_runtime``。

取消语义沿用 W-MA 裁决：
- 实例停止 / 用户禁用 / 账号删除：取消该范围全部活动 intent；
- 账号切换：只取消 OPEN intent，CLOSE 减仓意图留给 retained/DRAINING 执行；
- 已提交订单不撤单（D-16-7=A），取消只阻止重启后恢复旧意图。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    AuditLog,
    RiskEvent,
    StrategyInstance,
    StrategyOrderIntent,
    TradeAccount,
)

# 活动 intent 状态：与 ``uq_strategy_intent_active`` 部分唯一索引一致。
INTENT_ACTIVE_STATUSES = ("PENDING", "EXECUTING", "UNKNOWN")

# 取消原因（写进 cancel_reason/reason 与审计 detail，便于人工排查）。
CANCEL_INSTANCE_STOPPED = "实例已停止"
CANCEL_USER_DISABLED = "用户已禁用"
CANCEL_LIVE_DISABLED = "实盘权限已撤销"
CANCEL_ACCOUNT_INACTIVE = "交易账号已停用/切换"
CANCEL_ACCOUNT_RETAINED_OPEN = "交易账号已切换，未执行的开仓意图不执行"

AUDIT_INTENT_CANCELLED = "strategy.intent_cancelled"
RISK_INTENT_CANCELLED = "INTENT_CANCELLED"

_INTENT_COLUMNS = (
    StrategyOrderIntent.intent_id,
    StrategyOrderIntent.instance_id,
    StrategyOrderIntent.symbol,
    StrategyOrderIntent.action,
    StrategyOrderIntent.direction,
    StrategyOrderIntent.account_id,
)


async def _cancel_intent_rows(
    session: AsyncSession,
    rows: Sequence[Any],
    *,
    reason: str,
    actor: str,
    severity: str = "P2",
) -> list[dict[str, Any]]:
    """逐条把仍为活动态的 intent 置 CANCELLED，并写审计/风险事件。

    更新带 ``status IN INTENT_ACTIVE_STATUSES`` 条件，已被执行/拒绝/替代的
    intent 不会覆盖终态（与旧 PENDING 取消语义一致）。
    """
    now = datetime.now()
    cancelled: list[dict[str, Any]] = []
    for row in rows:
        result = await session.execute(
            update(StrategyOrderIntent)
            .where(
                StrategyOrderIntent.intent_id == row.intent_id,
                StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
            )
            .values(
                status="CANCELLED",
                cancel_reason=reason,
                reason=reason,
                updated_at=now,
            )
        )
        if not getattr(result, "rowcount", 0):
            continue
        detail = {
            "intent_id": row.intent_id,
            "instance_id": row.instance_id,
            "symbol": row.symbol,
            "action": row.action,
            "direction": row.direction,
            "account_id": row.account_id,
            "reason": reason,
        }
        session.add(AuditLog(action=AUDIT_INTENT_CANCELLED, actor=actor, detail=detail))
        session.add(
            RiskEvent(
                rule=RISK_INTENT_CANCELLED,
                severity=severity,
                instance_id=row.instance_id,
                detail=detail,
            )
        )
        cancelled.append(
            {
                "intent_id": row.intent_id,
                "instance_id": row.instance_id,
                "action": row.action,
            }
        )
    return cancelled


async def cancel_intents_for_instance_in_session(
    session: AsyncSession,
    instance_id: str,
    *,
    reason: str = CANCEL_INSTANCE_STOPPED,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """同事务取消实例全部活动 intent（停止/删除账号需要与状态变更原子提交）。"""
    rows = (
        (
            await session.execute(
                select(*_INTENT_COLUMNS).where(
                    StrategyOrderIntent.instance_id == instance_id,
                    StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                )
            )
        )
        .all()
    )
    return await _cancel_intent_rows(session, rows, reason=reason, actor=actor)


async def cancel_intents_for_account_in_session(
    session: AsyncSession,
    account_id: int,
    *,
    reason: str = CANCEL_ACCOUNT_INACTIVE,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """同事务取消账号全部活动 intent（删除账号 / retained 不再成立使用）。"""
    rows = (
        (
            await session.execute(
                select(*_INTENT_COLUMNS).where(
                    StrategyOrderIntent.account_id == account_id,
                    StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                )
            )
        )
        .all()
    )
    return await _cancel_intent_rows(session, rows, reason=reason, actor=actor)


async def cancel_open_intents_for_account_in_session(
    session: AsyncSession,
    account_id: int,
    *,
    reason: str = CANCEL_ACCOUNT_RETAINED_OPEN,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """同事务取消旧账号未执行的 OPEN intent（CLOSE 减仓意图保留）。"""
    rows = (
        (
            await session.execute(
                select(*_INTENT_COLUMNS).where(
                    StrategyOrderIntent.account_id == account_id,
                    StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                    StrategyOrderIntent.action == "OPEN",
                )
            )
        )
        .all()
    )
    return await _cancel_intent_rows(session, rows, reason=reason, actor=actor)


async def cancel_open_intents_for_account(
    account_id: int,
    *,
    reason: str = CANCEL_ACCOUNT_RETAINED_OPEN,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """切换提交后取消旧账号未执行的 OPEN intent（独立事务，失败由巡检兜底）。"""
    async with database.session() as session:
        return await cancel_open_intents_for_account_in_session(
            session, account_id, reason=reason, actor=actor
        )


async def cancel_intents_for_owner(
    owner_id: int,
    *,
    reason: str,
    live_only: bool = False,
    actor: str = "system",
    session: AsyncSession | None = None,
) -> list[dict[str, Any]]:
    """用户禁用/实盘权限撤销/删除 → 取消其名下实例的活动 intent。

    ``live_only=True`` 只取消 LIVE 实例（D-87-2：SIM 实例不受实盘授权影响）。
    ``session`` 传入时复用调用方事务（删除用户时与停实例同事务，避免
    FK 父行锁与独立事务互等）。
    """
    if session is not None:
        return await _cancel_intents_for_owner_in_session(
            session, owner_id, reason=reason, live_only=live_only, actor=actor
        )
    async with database.session() as own_session:
        return await _cancel_intents_for_owner_in_session(
            own_session, owner_id, reason=reason, live_only=live_only, actor=actor
        )


async def _cancel_intents_for_owner_in_session(
    session: AsyncSession,
    owner_id: int,
    *,
    reason: str,
    live_only: bool,
    actor: str,
) -> list[dict[str, Any]]:
    instance_query = select(StrategyInstance.instance_id).where(
        StrategyInstance.owner_id == owner_id
    )
    if live_only:
        # B-016：按绑定账号 effective_environment 判定；无绑定/账号缺失按 LIVE
        # fail-closed（与 strategy_service.list_permission_revoked_owners 一致）。
        instance_query = instance_query.outerjoin(
            TradeAccount, TradeAccount.id == StrategyInstance.account_id
        ).where(
            or_(
                StrategyInstance.account_id.is_(None),
                func.upper(func.trim(func.coalesce(TradeAccount.environment, ""))) != "SIM",
            )
        )
    rows = (
        (
            await session.execute(
                select(*_INTENT_COLUMNS).where(
                    StrategyOrderIntent.instance_id.in_(instance_query),
                    StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                )
            )
        )
        .all()
    )
    return await _cancel_intent_rows(session, rows, reason=reason, actor=actor)


__all__ = [
    "AUDIT_INTENT_CANCELLED",
    "CANCEL_ACCOUNT_INACTIVE",
    "CANCEL_ACCOUNT_RETAINED_OPEN",
    "CANCEL_INSTANCE_STOPPED",
    "CANCEL_LIVE_DISABLED",
    "CANCEL_USER_DISABLED",
    "INTENT_ACTIVE_STATUSES",
    "RISK_INTENT_CANCELLED",
    "cancel_intents_for_account_in_session",
    "cancel_intents_for_instance_in_session",
    "cancel_intents_for_owner",
    "cancel_open_intents_for_account",
    "cancel_open_intents_for_account_in_session",
]
