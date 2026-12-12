"""``RollExecutor`` 的开新 handler mixin（async + DB）。

从 ``executor`` 原样搬出方法体：对账/行情门控、开新腿、部分成交累计与
不再补开语义不变。mixin 不定义 ``__init__`` / ``super()``。
"""

from __future__ import annotations

from decimal import Decimal

from futures_trading.common.order_contract import Direction, Offset
from futures_trading.common.risk_severity import RiskSeverity

from ....common.types import ZERO, Quantity
from ...domain.roll_policy import (
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_LEG_TYPE_OPEN_NEW,
)
from ...infrastructure.persistence.models import (
    RollLeg,
    RollPlan,
)
from .executor_repository import (
    _order_id_of,
)
from .executor_types import (
    AUDIT_OPEN_FILLED,
    AUDIT_OPEN_SUBMITTED,
    RISK_OWNERSHIP_CONFLICT,
    RISK_QUOTE_UNAVAILABLE,
    _ExecutorBase,
)


class OpenMixin(_ExecutorBase):
    async def _handle_open(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        await self._sync_plan_filled(plan)
        open_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW]
        if not open_legs:
            await self._set_status(plan, "OPEN_FILLED")
            await self._set_status(plan, "PROTECTIVE_REBUILDING")
            return True
        if all(
            Decimal(leg.filled_qty) >= Decimal(leg.quantity) or leg.status in ("PARTIAL", "CANCELLED")
            for leg in open_legs
        ):
            if plan.status != "OPEN_FILLED":
                await self._set_status(plan, "OPEN_FILLED")
                await self._audit(
                    plan,
                    AUDIT_OPEN_FILLED,
                    "open_filled",
                    open_filled=str(plan.open_filled),
                    reduced_qty=str(plan.reduced_qty),
                    dedup="open_filled",
                )
                await self._set_status(plan, "PROTECTIVE_REBUILDING")
            return True

        account = await self._account_state(plan)
        if account is None:
            await self._defer(plan.plan_id, "ACCOUNT_NOT_CONNECTED")
            return False
        if not account.reconciled:
            # 开新属非减仓动作：对账未通过一律延后，不绕过 Router 门控。
            await self._defer(plan.plan_id, "RECONCILE_PENDING")
            return False
        if self.deps.tick_provider(plan.new_contract, plan.account_id) is None:
            await self._defer(
                plan.plan_id,
                "QUOTE_UNAVAILABLE",
                risk=(RISK_QUOTE_UNAVAILABLE, RiskSeverity.HIGH),
            )
            return False

        strategy_instance = await self._strategy_instance(plan)
        if Decimal(plan.strategy_qty) > ZERO and strategy_instance is None:
            await self._mark_manual(
                plan,
                "OWNERSHIP_MISSING",
                risk_rule=RISK_OWNERSHIP_CONFLICT,
                severity=RiskSeverity.HIGH,
            )
            return True

        for leg in open_legs:
            if leg.status in ("PARTIAL", "CANCELLED", "FAILED"):
                continue
            remaining = Decimal(leg.quantity) - Decimal(leg.filled_qty)
            if remaining <= ZERO:
                continue
            if self._leg_order_active(leg):
                await self._defer(plan.plan_id, "ORDER_IN_FLIGHT")
                return False
            command = self._order_command(
                plan,
                leg,
                instance_id=(strategy_instance or "manual" if leg.leg_group == ROLL_LEG_GROUP_STRATEGY else "manual"),
                direction=Direction(str(plan.direction)),
                offset=Offset.OPEN,
                quantity=Quantity(remaining),
            )
            result, error, retryable = await self._submit(command, plan, leg)
            if error is not None:
                await self._remember_leg_order(leg, command, error)
                if retryable:
                    await self._defer(plan.plan_id, error)
                    return False
                outcome = await self._failed_attempt(plan, leg, error, kind="open")
                # 有成交的部分腿：不再补开，继续保护重建并最终转人工（§9）。
                if outcome == "partial":
                    break
                return outcome == "manual"
            assert result is not None
            await self._audit(
                plan,
                AUDIT_OPEN_SUBMITTED,
                "open_submitted",
                planned_open_qty=str(sum((Decimal(leg.quantity) for leg in open_legs), ZERO)),
                reduced_qty=str(plan.reduced_qty),
                dedup="open_submitted",
            )
            filled = Decimal(result.filled)
            total = Decimal(leg.filled_qty) + filled
            allowed = Decimal(leg.quantity)
            if total > allowed:
                await self._overfill(plan, leg, total)
                return True
            if result.avg_price is not None and filled > ZERO:
                leg_id = int(leg.id)
                self._fill_qty[leg_id] = self._fill_qty.get(leg_id, ZERO) + filled
                self._fill_notional[leg_id] = self._fill_notional.get(leg_id, ZERO) + filled * Decimal(result.avg_price)
            await self._update_leg(
                leg.id,
                filled_qty=total,
                order_id=_order_id_of(command),
                status="FILLED" if total >= allowed else "SUBMITTED",
                error=None,
            )
            leg.filled_qty = total
            if filled <= ZERO:
                outcome = await self._failed_attempt(plan, leg, "NO_FILL", kind="open")
                if outcome == "partial":
                    break
                return outcome == "manual"

        await self._sync_plan_filled(plan)
        remaining = sum(
            (
                Decimal(leg.quantity) - Decimal(leg.filled_qty)
                for leg in open_legs
                if leg.status not in ("PARTIAL", "CANCELLED", "FAILED")
            ),
            ZERO,
        )
        if remaining <= ZERO:
            await self._set_status(plan, "OPEN_FILLED")
            await self._audit(
                plan,
                AUDIT_OPEN_FILLED,
                "open_filled",
                open_filled=str(plan.open_filled),
                reduced_qty=str(plan.reduced_qty),
                dedup="open_filled",
            )
            await self._set_status(plan, "PROTECTIVE_REBUILDING")
            return True
        if Decimal(plan.open_filled) > ZERO:
            await self._set_status(plan, "OPEN_PARTIAL")
        return False

    # ------------------------------------------------------------ 状态 7：保护单重建
