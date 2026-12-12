"""实盘换月执行器的模块级公开入口（trade_gateway / service 层调用）。

``run_once``/``retry_plan``/``manual_resolve_plan``/``cancel_plan`` 从
``executor`` 原样搬出；DB 入口经 ``executor._database()``，保证测试
monkeypatch 主模块 ``database`` 仍生效。计划/腿状态机与审计口径不变。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select, update

from ....common.beijing_time import now_cst
from ....common.types import ZERO
from ...domain.roll_policy import (
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_LEG_TYPE_CLOSE_OLD,
    ROLL_LEG_TYPE_OPEN_NEW,
    ROLL_STATUS_MANUAL_REQUIRED,
    ROLL_STATUS_WAITING_EXEC_BAR,
)
from ...infrastructure.persistence.models import (
    RollLeg,
    RollPlan,
    StrategyPositionOwnership,
)
from .events import _audit_once
from .executor import RollExecutor, _database
from .executor_repository import (
    _load_plan,
)
from .executor_types import (
    AUDIT_CANCELLED,
    AUDIT_MANUAL_RESOLVE,
    AUDIT_RETRY,
    RollExecutionDeps,
    RollExecutionReport,
)


async def run_once(deps: RollExecutionDeps) -> RollExecutionReport:
    """便捷入口：trade_gateway 每轮调用。"""
    return await RollExecutor(deps).run_once()


# ---------------------------------------------------------------- 人工入口（service 层）


async def _require_plan(plan_id: str) -> tuple[RollPlan, list[RollLeg]]:
    plan, legs = await _load_plan(_database(), plan_id)
    if plan is None:
        raise KeyError(f"换月计划 {plan_id} 不存在")
    return plan, legs


# 人工重试允许的状态（设计 §11 ``MANUAL_REQUIRED``/``RETRY_WAIT``）。
# 当前 roll_plans 状态机/DB CHECK 未落 ``RETRY_WAIT``，仅作为状态机扩展预留。
RETRYABLE_RETRY_STATUSES = (ROLL_STATUS_MANUAL_REQUIRED, "RETRY_WAIT")

# 人工取消只允许尚未触碰平旧/保护单的状态（设计 §11「仅未提交平旧」）。
# ``PROTECTIVE_SUSPENDING`` 起旧保护单可能已撤销，取消会裸仓，必须拒绝。
CANCELLABLE_STATUSES = ("DETECTED", "PRECHECK_OK", ROLL_STATUS_WAITING_EXEC_BAR)


async def retry_plan(plan_id: str, *, actor: str, reason: str) -> dict[str, Any]:
    """人工重试：仅 ``MANUAL_REQUIRED``/``RETRY_WAIT``；按已成交腿回到最早未完成阶段。

    零腿计划（预检阻断转人工）没有可执行动作，重试会空转并误判完成：
    必须显式拒绝（409），由人工取消或线下处理。
    """
    plan, legs = await _require_plan(plan_id)
    if plan.status not in RETRYABLE_RETRY_STATUSES:
        raise ValueError(f"计划状态 {plan.status} 不允许重试")
    close_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD]
    if not close_legs:
        raise ValueError("计划无可执行平旧腿，不能重试（零腿计划请人工取消）")
    open_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW]
    close_done = all(Decimal(leg.filled_qty) >= Decimal(leg.quantity) for leg in close_legs) if close_legs else True
    open_done = all(Decimal(leg.filled_qty) >= Decimal(leg.quantity) for leg in open_legs) if open_legs else True
    if not close_done:
        status = "CLOSE_SUBMITTED"
    elif not open_done:
        status = "OPEN_SUBMITTED"
    else:
        status = "PROTECTIVE_REBUILDING"
    async with _database().session() as session:
        await session.execute(
            update(RollPlan)
            .where(RollPlan.plan_id == plan_id)
            .values(status=status, finished_at=None, attempts=0, last_error=None)
        )
        await session.execute(
            update(RollLeg)
            .where(RollLeg.plan_id == int(plan.id), RollLeg.status == "PARTIAL")
            .values(status="SUBMITTED", attempts=0, error=None)
        )
        await _audit_once(
            session,
            action=AUDIT_RETRY,
            dedup_key=f"roll:{plan_id}:retry:{actor}:{reason[:40]}:{status}",
            detail={
                "account_id": plan.account_id,
                "plan_id": plan_id,
                "actor": actor,
                "reason": reason,
                "to_status": status,
            },
        )
    return {"plan_id": plan_id, "status": status}


async def manual_resolve_plan(plan_id: str, *, actor: str, reason: str) -> dict[str, Any]:
    """人工确认已线下处理：保持终态 ``MANUAL_REQUIRED``，写原因与审计。

    同时解除换月门控（``rolling_plan_id``），并按 STRATEGY 腿组实际成交收敛
    ownership；手工/外部组不影响 ownership（INV-ROLL-5）。
    """
    plan, legs = await _require_plan(plan_id)
    if plan.status != ROLL_STATUS_MANUAL_REQUIRED:
        raise ValueError(f"计划状态 {plan.status} 不允许人工解决")
    strategy_open = sum(
        (
            Decimal(leg.filled_qty)
            for leg in legs
            if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
        ),
        ZERO,
    )
    strategy_close = sum(
        (
            Decimal(leg.filled_qty)
            for leg in legs
            if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
        ),
        ZERO,
    )
    strategy_qty = Decimal(plan.strategy_qty)
    now = now_cst()
    async with _database().session() as session:
        await session.execute(
            update(RollPlan).where(RollPlan.plan_id == plan_id).values(finished_at=plan.finished_at or now)
        )
        if strategy_qty > ZERO:
            row = (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is not None:
                if strategy_open > ZERO:
                    row.contract = plan.new_contract
                    row.remaining_qty = strategy_open
                elif strategy_close >= strategy_qty:
                    row.released_at = now
                    row.release_reason = "ROLL_FLAT"
                else:
                    row.remaining_qty = max(strategy_qty - strategy_close, ZERO)
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None
        await _audit_once(
            session,
            action=AUDIT_MANUAL_RESOLVE,
            dedup_key=(f"roll:{plan_id}:manual_resolve:{actor}:{reason[:40]}:{ROLL_STATUS_MANUAL_REQUIRED}"),
            detail={
                "account_id": plan.account_id,
                "plan_id": plan_id,
                "actor": actor,
                "reason": reason,
            },
        )
    return {"plan_id": plan_id, "status": ROLL_STATUS_MANUAL_REQUIRED}


async def cancel_plan(plan_id: str, *, actor: str, reason: str) -> dict[str, Any]:
    """取消未提交平旧的计划（INV-ROLL-17：不得修改已发生成交）。

    状态必须仍在 ``CANCELLABLE_STATUSES``：``PROTECTIVE_SUSPENDING`` 起旧保护单
    可能已撤销，取消会让旧仓裸仓，必须转人工而不是直接取消。
    """
    plan, legs = await _require_plan(plan_id)
    if plan.status not in CANCELLABLE_STATUSES:
        raise ValueError(f"计划状态 {plan.status} 不允许取消（仅未提交平旧可取消）")
    if Decimal(plan.close_filled) > ZERO or any(leg.order_id for leg in legs):
        raise ValueError("计划已提交平旧/已有成交，不能取消")
    async with _database().session() as session:
        await session.execute(
            update(RollPlan)
            .where(RollPlan.plan_id == plan_id)
            .values(
                status="CANCELLED",
                finished_at=now_cst(),
                last_error=reason,
            )
        )
        if Decimal(plan.strategy_qty) > ZERO:
            await session.execute(
                update(StrategyPositionOwnership)
                .where(
                    StrategyPositionOwnership.account_id == plan.account_id,
                    StrategyPositionOwnership.symbol == plan.symbol,
                    StrategyPositionOwnership.released_at.is_(None),
                )
                .values(rolling_plan_id=None, closed_for_roll_qty=ZERO)
            )
        await _audit_once(
            session,
            action=AUDIT_CANCELLED,
            dedup_key=f"roll:{plan_id}:cancel:{actor}:{reason[:40]}",
            detail={
                "account_id": plan.account_id,
                "plan_id": plan_id,
                "actor": actor,
                "reason": reason,
            },
        )
    return {"plan_id": plan_id, "status": "CANCELLED"}


__all__ = [
    "cancel_plan",
    "manual_resolve_plan",
    "retry_plan",
    "run_once",
]
