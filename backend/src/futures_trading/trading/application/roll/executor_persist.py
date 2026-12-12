"""``RollExecutor`` 的持久化/事件 mixin（async + DB）。

从 ``executor`` 原样搬出方法体：账号视图、柜台快照、plan/leg 更新、
defer/audit/risk 写入与限频口径不变。mixin 不定义 ``__init__`` / ``super()``。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from sqlalchemy import select, update

from futures_trading.common.risk_severity import RiskSeverity

from ...infrastructure.persistence.models import (
    ProtectiveOrder,
    RollLeg,
    RollPlan,
    StrategyPositionOwnership,
)
from ..execution import (
    BrokerPositionSnapshot,
)
from .events import _audit_once, _risk_once
from .executor_repository import (
    _fallback_account_state,
    _load_plan,
)
from .executor_types import (
    AUDIT_DEFERRED,
    DEFER_RISK_WINDOW_SECONDS,
    RollAccountState,
    _ExecutorBase,
)

logger = logging.getLogger(__name__)


class PersistMixin(_ExecutorBase):
    async def _account_state(self, plan: RollPlan) -> RollAccountState | None:
        state = self.deps.accounts.get(int(plan.account_id))
        if state is not None:
            return state
        return await _fallback_account_state(self._db(), int(plan.account_id))

    async def _snapshot(self, plan: RollPlan) -> BrokerPositionSnapshot | None:
        try:
            return await self.deps.broker_snapshot(int(plan.account_id))
        except Exception as exc:  # noqa: BLE001 - 快照读取失败必须延后
            logger.warning("换月读取柜台持仓失败 account=%s: %s", plan.account_id, exc)
            return None

    async def _rolling_ownership(self, plan: RollPlan) -> StrategyPositionOwnership | None:
        async with self._db().session() as session:
            return (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.account_id == plan.account_id,
                        StrategyPositionOwnership.symbol == plan.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                )
            ).scalar_one_or_none()

    async def _protective_rows(self, protective_ids: Sequence[str]) -> dict[str, ProtectiveOrder]:
        if not protective_ids:
            return {}
        async with self._db().session() as session:
            rows = (
                await session.execute(
                    select(ProtectiveOrder).where(ProtectiveOrder.protective_id.in_(list(protective_ids)))
                )
            ).scalars()
            return {str(row.protective_id): row for row in rows}

    async def _update_plan(self, plan_id: str, **fields: Any) -> None:
        async with self._db().session() as session:
            await session.execute(update(RollPlan).where(RollPlan.plan_id == plan_id).values(**fields))

    async def _update_leg(self, leg_id: int, **fields: Any) -> None:
        async with self._db().session() as session:
            await session.execute(update(RollLeg).where(RollLeg.id == leg_id).values(**fields))

    async def _finish_leg(self, leg: RollLeg, *, status: str, error: str | None = None) -> None:
        await self._update_leg(leg.id, status=status, error=error)
        leg.status = status

    async def _finish_leg_by_id(self, leg_id: int, *, status: str, protective_id: str | None = None) -> None:
        fields: dict[str, Any] = {"status": status}
        if protective_id is not None:
            fields["protective_id"] = protective_id
        await self._update_leg(leg_id, **fields)

    async def _set_status(self, plan: RollPlan, status: str) -> None:
        if plan.status == status:
            return
        await self._update_plan(plan.plan_id, status=status)
        plan.status = status

    async def _defer(
        self,
        plan_id: str,
        reason: str,
        *,
        risk: tuple[str, RiskSeverity] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        now = self.deps.now()
        key = (plan_id, reason)
        last = self._defer_log_at.get(key)
        self._defer_log_at[key] = now
        if last is not None and (now - last).total_seconds() < 60 and risk is None:
            return
        plan, _legs = await _load_plan(self._db(), plan_id)
        if plan is None:
            return
        await self._update_plan(plan_id, last_error=reason)
        await self._audit(
            plan,
            AUDIT_DEFERRED,
            reason,
            dedup=f"defer:{reason}",
            **(detail or {}),
        )
        if risk is not None:
            rule, severity = risk
            window = int(now.timestamp() // DEFER_RISK_WINDOW_SECONDS)
            await self._risk(plan, rule, severity, f"{reason}:{window}", **(detail or {}))

    async def _audit(
        self,
        plan: RollPlan,
        action: str,
        reason: str,
        *,
        dedup: str,
        **extra: Any,
    ) -> None:
        detail: dict[str, Any] = {
            "account_id": plan.account_id,
            "plan_id": plan.plan_id,
            "symbol": plan.symbol,
            "old_contract": plan.old_contract,
            "new_contract": plan.new_contract,
            "reason": reason,
            **extra,
        }
        async with self._db().session() as session:
            await _audit_once(
                session,
                action=action,
                dedup_key=f"roll:{plan.plan_id}:{action}:{dedup}",
                detail=detail,
            )

    async def _risk(
        self,
        plan: RollPlan,
        rule: str,
        severity: RiskSeverity,
        reason: str,
        **extra: Any,
    ) -> None:
        window = int(self.deps.now().timestamp() // DEFER_RISK_WINDOW_SECONDS)
        detail: dict[str, Any] = {
            "account_id": plan.account_id,
            "plan_id": plan.plan_id,
            "symbol": plan.symbol,
            "old_contract": plan.old_contract,
            "new_contract": plan.new_contract,
            "reason": reason,
            **{key: value for key, value in extra.items() if key != "extra_rule"},
        }
        async with self._db().session() as session:
            await _risk_once(
                session,
                rule=rule,
                severity=severity,
                dedup_key=f"roll:{plan.plan_id}:{rule}:{reason[:80]}:{window}",
                detail=detail,
            )
