"""``RollExecutor`` 的 ownership 迁移与失败/人工/取消 mixin（async + DB）。

从 ``executor`` 原样搬出方法体：INV-ROLL-5 ownership 计量、失败重试计数、
旧保护单恢复、超量/人工/取消分支不变。mixin 不定义 ``__init__`` / ``super()``。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import select

from futures_trading.common.risk_severity import RiskSeverity

from ....common.types import ZERO
from ...domain.roll_policy import (
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_LEG_TYPE_CLOSE_OLD,
    ROLL_LEG_TYPE_OPEN_NEW,
    ROLL_LEG_TYPE_PROTECTIVE_CANCEL,
    ROLL_STATUS_MANUAL_REQUIRED,
)
from ...infrastructure.persistence.models import (
    RollLeg,
    RollPlan,
    StrategyPositionOwnership,
)
from ..risk_protection import (
    restore_for_roll,
)
from .events import _audit_once, _risk_once
from .executor_repository import (
    _load_legs,
    _remaining_close_qty,
)
from .executor_types import (
    AUDIT_CANCELLED,
    AUDIT_MANUAL_REQUIRED,
    AUDIT_OWNERSHIP_MIGRATED,
    REASON_PARTIAL_STUCK,
    RISK_MANUAL_REQUIRED,
    RISK_OVERFILL,
    RISK_OWNERSHIP_CONFLICT,
    RISK_PARTIAL_STUCK,
    RISK_PROTECTIVE_REBUILD_FAILED,
    _ExecutorBase,
)

logger = logging.getLogger(__name__)


class OwnershipMixin(_ExecutorBase):
    async def _migrate_ownership(self, plan: RollPlan, legs: list[RollLeg]) -> None:
        if Decimal(plan.strategy_qty) <= ZERO:
            return  # 手工/系统外仓不创建 ownership（INV-ROLL-5）
        strategy_open = sum(
            (
                Decimal(leg.filled_qty)
                for leg in legs
                if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
            ),
            ZERO,
        )
        # INV-ROLL-5：ownership 只按 STRATEGY 腿组计量，手工/外部组不得写入。
        strategy_close = sum(
            (
                Decimal(leg.filled_qty)
                for leg in legs
                if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD and leg.leg_group == ROLL_LEG_GROUP_STRATEGY
            ),
            ZERO,
        )
        strategy_qty = Decimal(plan.strategy_qty)
        now = self.deps.now()
        async with self._db().session() as session:
            row = (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                await _risk_once(
                    session,
                    rule=RISK_OWNERSHIP_CONFLICT,
                    severity=RiskSeverity.HIGH,
                    dedup_key=f"roll:{plan.plan_id}:ownership_missing",
                    detail={
                        "account_id": plan.account_id,
                        "plan_id": plan.plan_id,
                        "reason": "OWNERSHIP_MISSING",
                    },
                )
                return
            if strategy_open > ZERO:
                row.contract = plan.new_contract
                row.remaining_qty = strategy_open
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None
            elif strategy_qty > ZERO and strategy_close >= strategy_qty:
                row.released_at = now
                row.release_reason = "ROLL_FLAT"
                row.rolling_plan_id = None
                row.closed_for_roll_qty = ZERO
            else:
                row.remaining_qty = max(strategy_qty - strategy_close, ZERO)
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None
            await _audit_once(
                session,
                action=AUDIT_OWNERSHIP_MIGRATED,
                dedup_key=f"roll:{plan.plan_id}:ownership_migrated",
                detail={
                    "account_id": plan.account_id,
                    "plan_id": plan.plan_id,
                    "contract": plan.new_contract,
                    "strategy_open": str(strategy_open),
                    "strategy_close": str(strategy_close),
                },
            )

    # ------------------------------------------------------------ 失败/人工/取消

    async def _failed_attempt(self, plan: RollPlan, leg: RollLeg, error: str, *, kind: str) -> str:
        """失败/零成交计数；返回 ``retry`` / ``partial`` / ``manual``。

        - ``retry``：未达上限，等下一轮（30s）复用同一计划重试；
        - ``partial``：开新已有成交但未达上限，不再补开，继续保护重建并最终转人工；
        - ``manual``：达到上限或无法继续，转 ``MANUAL_REQUIRED``。
        """
        attempts = int(leg.attempts) + 1
        await self._update_leg(leg.id, attempts=attempts, error=error)
        await self._sync_plan_filled(plan)
        plan.attempts = max(int(plan.attempts), attempts)
        await self._update_plan(plan.plan_id, attempts=int(plan.attempts), last_error=error)
        if attempts < self.deps.max_attempts:
            await self._defer(plan.plan_id, f"RETRY:{error}")
            return "retry"
        if kind == "open" and Decimal(leg.filled_qty) > ZERO:
            # §9：旧腿已全平、新腿部分成交 → 迁移已成交部分并转人工，不再补开。
            await self._update_leg(leg.id, status="PARTIAL", error=REASON_PARTIAL_STUCK)
            leg.status = "PARTIAL"
            await self._risk(plan, RISK_PARTIAL_STUCK, RiskSeverity.HIGH, f"OPEN_PARTIAL:{error}")
            return "partial"
        await self._mark_manual(
            plan,
            f"RETRY_EXHAUSTED:{error}",
            risk_rule=RISK_PARTIAL_STUCK,
            severity=RiskSeverity.HIGH,
        )
        return "manual"

    async def _restore_old_protectives(self, plan: RollPlan, legs: Sequence[RollLeg]) -> None:
        """平旧未清时的兜底：按剩余量恢复旧保护单（设计 §11）。"""
        remaining = _remaining_close_qty(legs)
        if remaining <= ZERO:
            return
        for leg in legs:
            if leg.leg_type != ROLL_LEG_TYPE_PROTECTIVE_CANCEL or not leg.protective_id:
                continue
            try:
                await restore_for_roll(
                    str(leg.protective_id),
                    plan_id=plan.plan_id,
                    max_quantity=remaining,
                )
            except Exception as exc:  # noqa: BLE001 - 恢复失败写入 P1，不吞掉
                logger.warning(
                    "换月恢复旧保护单失败 plan=%s protective=%s: %s",
                    plan.plan_id,
                    leg.protective_id,
                    exc,
                )
                await self._risk(
                    plan,
                    RISK_PROTECTIVE_REBUILD_FAILED,
                    RiskSeverity.CRITICAL,
                    f"RESTORE_FAILED:{leg.protective_id}",
                )

    async def _overfill(self, plan: RollPlan, leg: RollLeg, total: Decimal) -> None:
        await self._update_leg(leg.id, filled_qty=leg.quantity, status="FILLED", error="ROLL_OVERFILL")
        await self._mark_manual(
            plan,
            f"OVERFILL:{plan.plan_id}:{leg.id}:{total}>{leg.quantity}",
            risk_rule=RISK_OVERFILL,
            severity=RiskSeverity.CRITICAL,
        )

    async def _mark_manual(
        self,
        plan: RollPlan,
        reason: str,
        *,
        risk_rule: str = RISK_MANUAL_REQUIRED,
        severity: RiskSeverity = RiskSeverity.HIGH,
        keep_rolling: bool = False,
    ) -> None:
        # 保护重建失败时旧仓已平、新仓裸奔，必须保持实例 ROLLING，
        # 直到重建成功或人工确认；其余失败按 §9 恢复 ownership。
        if not keep_rolling:
            await self._restore_ownership(plan)
        await self._update_plan(
            plan.plan_id,
            status=ROLL_STATUS_MANUAL_REQUIRED,
            finished_at=self.deps.now(),
            last_error=reason[:2000],
        )
        await self._audit(
            plan,
            AUDIT_MANUAL_REQUIRED,
            reason,
            dedup=f"manual:{reason}",
        )
        await self._risk(
            plan,
            risk_rule,
            severity,
            reason,
        )
        if risk_rule != RISK_MANUAL_REQUIRED:
            await self._risk_if_absent(plan, reason)

    async def _risk_if_absent(self, plan: RollPlan, reason: str) -> None:
        await self._risk(plan, RISK_MANUAL_REQUIRED, RiskSeverity.HIGH, reason)

    async def _restore_ownership(self, plan: RollPlan) -> None:
        """按 §9 失败口径恢复 ownership（不篡改已发生成交）。"""
        if Decimal(plan.strategy_qty) <= ZERO:
            return
        async with self._db().session() as session:
            row = (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return
            legs = await _load_legs(self._db(), plan.plan_id)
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
            if strategy_open > ZERO:
                row.contract = plan.new_contract
                row.remaining_qty = strategy_open
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None
            elif strategy_qty > ZERO and strategy_close >= strategy_qty:
                row.released_at = self.deps.now()
                row.release_reason = "ROLL_FLAT"
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None
            else:
                row.remaining_qty = max(strategy_qty - strategy_close, ZERO)
                row.closed_for_roll_qty = ZERO
                row.rolling_plan_id = None

    async def _mark_cancelled(self, plan: RollPlan, *, actor: str, reason: str) -> None:
        if Decimal(plan.close_filled) > ZERO:
            # 已发生成交的计划不允许取消（INV-ROLL-17）。
            await self._mark_manual(plan, f"CANCEL_REJECTED:{reason}", risk_rule=RISK_MANUAL_REQUIRED)
            return
        await self._restore_ownership(plan)
        await self._update_plan(
            plan.plan_id,
            status="CANCELLED",
            finished_at=self.deps.now(),
            last_error=reason,
        )
        await self._audit(plan, AUDIT_CANCELLED, reason, dedup="cancelled", actor=actor)

    # ------------------------------------------------------------ 提交/记账
