"""``RollExecutor`` 的平旧 handler mixin（async + DB）。

从 ``executor`` 原样搬出方法体：进入执行态、按柜台今昨桶切片平旧、
部分成交/超量/失败重试顺序不变。mixin 不定义 ``__init__`` / ``super()``。
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select, update

from futures_trading.common.risk_severity import RiskSeverity

from ....common.types import ZERO, Quantity
from ...domain.roll_policy import (
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_LEG_TYPE_CLOSE_OLD,
)
from ...infrastructure.persistence.models import (
    RollLeg,
    RollPlan,
    StrategyPositionOwnership,
)
from ..execution import (
    SNAPSHOT_OK,
)
from .events import _audit_once
from .executor_repository import (
    _close_direction,
    _close_slices,
    _order_id_of,
    _remaining_close_qty,
)
from .executor_types import (
    AUDIT_CLOSE_FILLED,
    AUDIT_CLOSE_SUBMITTED,
    AUDIT_PROTECTIVE_MIGRATED,
    RISK_OWNERSHIP_CONFLICT,
    _ExecutorBase,
    _symbol_is_shfe_like,
)


class CloseMixin(_ExecutorBase):
    async def _begin_execution(self, plan: RollPlan) -> None:
        now = self.deps.now()
        async with self._db().session() as session:
            await session.execute(
                update(RollPlan)
                .where(RollPlan.plan_id == plan.plan_id)
                .values(
                    status="PROTECTIVE_SUSPENDING",
                    started_at=now,
                    attempts=0,
                    target_exec_bar_ts=plan.target_exec_bar_ts,
                )
            )
            if Decimal(plan.strategy_qty) > ZERO:
                ownership = (
                    await session.execute(
                        select(StrategyPositionOwnership).where(
                            StrategyPositionOwnership.account_id == plan.account_id,
                            StrategyPositionOwnership.symbol == plan.symbol,
                            StrategyPositionOwnership.released_at.is_(None),
                        )
                    )
                ).scalar_one_or_none()
                if ownership is not None:
                    ownership.rolling_plan_id = plan.plan_id
                    ownership.closed_for_roll_qty = ZERO
            await _audit_once(
                session,
                action=AUDIT_PROTECTIVE_MIGRATED,
                dedup_key=f"roll:{plan.plan_id}:begin_execution",
                detail={
                    "account_id": plan.account_id,
                    "plan_id": plan.plan_id,
                    "to_status": "PROTECTIVE_SUSPENDING",
                    "rolling": True,
                },
            )

    async def _handle_close(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        close_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD]
        if close_legs and all(Decimal(leg.filled_qty) >= Decimal(leg.quantity) for leg in close_legs):
            if plan.status != "CLOSE_FILLED":
                await self._set_status(plan, "CLOSE_FILLED")
                await self._audit(
                    plan,
                    AUDIT_CLOSE_FILLED,
                    "close_filled",
                    close_filled=str(plan.close_filled),
                    dedup="close_filled",
                )
            return True

        snapshot = await self._snapshot(plan)
        if snapshot is None or snapshot.state != SNAPSHOT_OK:
            state = "missing" if snapshot is None else snapshot.state
            await self._defer(plan.plan_id, f"SNAPSHOT_{state}")
            return False

        slices = _close_slices(
            plan,
            close_legs,
            snapshot,
            shfe_like=_symbol_is_shfe_like(plan.symbol),
        )
        if slices is None:
            await self._mark_manual(
                plan,
                "CLOSE_BUCKET_INSUFFICIENT",
                risk_rule=RISK_OWNERSHIP_CONFLICT,
                severity=RiskSeverity.HIGH,
            )
            return True

        strategy_instance = await self._strategy_instance(plan)
        if Decimal(plan.strategy_qty) > ZERO and strategy_instance is None:
            await self._mark_manual(
                plan,
                "OWNERSHIP_MISSING",
                risk_rule=RISK_OWNERSHIP_CONFLICT,
                severity=RiskSeverity.HIGH,
            )
            return True

        for leg, offset, quantity in slices:
            if quantity <= ZERO:
                continue
            if self._leg_order_active(leg):
                await self._defer(plan.plan_id, "ORDER_IN_FLIGHT")
                return False
            command = self._order_command(
                plan,
                leg,
                instance_id=(strategy_instance or "manual" if leg.leg_group == ROLL_LEG_GROUP_STRATEGY else "manual"),
                direction=_close_direction(plan),
                offset=offset,
                quantity=Quantity(quantity),
            )
            result, error, retryable = await self._submit(command, plan, leg)
            if error is not None:
                await self._remember_leg_order(leg, command, error)
                if retryable:
                    await self._defer(plan.plan_id, error)
                    return False
                outcome = await self._failed_attempt(plan, leg, error, kind="close")
                if outcome == "manual":
                    await self._restore_old_protectives(plan, legs)
                    return True
                return False
            assert result is not None
            await self._audit(
                plan,
                AUDIT_CLOSE_SUBMITTED,
                "close_submitted",
                remaining_qty=str(_remaining_close_qty(legs)),
                dedup="close_submitted",
            )
            filled = Decimal(result.filled)
            total = Decimal(leg.filled_qty) + filled
            if total > Decimal(leg.quantity):
                await self._overfill(plan, leg, total)
                return True
            await self._update_leg(
                leg.id,
                filled_qty=total,
                order_id=_order_id_of(command),
                status="FILLED" if total >= Decimal(leg.quantity) else "SUBMITTED",
                error=None,
            )
            leg.filled_qty = total
            if filled <= ZERO:
                outcome = await self._failed_attempt(plan, leg, "NO_FILL", kind="close")
                if outcome == "manual":
                    await self._restore_old_protectives(plan, legs)
                    return True
                return False

        await self._sync_plan_filled(plan)
        remaining = _remaining_close_qty(legs)
        if remaining <= ZERO:
            await self._set_status(plan, "CLOSE_FILLED")
            await self._audit(
                plan,
                AUDIT_CLOSE_FILLED,
                "close_filled",
                close_filled=str(plan.close_filled),
                dedup="close_filled",
            )
            return True
        if Decimal(plan.close_filled) > ZERO:
            await self._set_status(plan, "CLOSE_PARTIAL")
        await self._defer(plan.plan_id, "CLOSE_PARTIAL")
        return False

    # ------------------------------------------------------------ 状态 5/6：开新
