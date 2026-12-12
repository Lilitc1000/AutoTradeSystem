"""``RollExecutor`` 的保护单重建/完成 handler mixin（async + DB）。

从 ``executor`` 原样搬出方法体：价差迁移、OCO 整组同成同败、重建幂等，
以及完成前 ownership 迁移与部分成交转人工。mixin 不定义 ``__init__`` / ``super()``。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from futures_trading.common.order_contract import Direction
from futures_trading.common.risk_severity import RiskSeverity

from ....common.types import ZERO
from ...domain.roll_policy import (
    ROLL_LEG_TYPE_CLOSE_OLD,
    ROLL_LEG_TYPE_OPEN_NEW,
    ROLL_LEG_TYPE_PROTECTIVE_REBUILD,
    migrate_trigger_price,
)
from ...infrastructure.persistence.models import (
    RollLeg,
    RollPlan,
)
from ..risk_protection import (
    create_roll_protectives,
    list_roll_protectives,
    restore_for_roll,
)
from .executor_repository import (
    _group_filled,
)
from .executor_types import (
    AUDIT_COMPLETED,
    AUDIT_PROTECTIVE_REBUILT,
    RISK_PARTIAL_STUCK,
    RISK_PROTECTIVE_REBUILD_FAILED,
    RISK_QUOTE_UNAVAILABLE,
    _ExecutorBase,
    _tick_size,
)


class RebuildMixin(_ExecutorBase):
    async def _handle_rebuild(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        accounts_ok = await self._account_state(plan)
        if accounts_ok is None:
            await self._defer(plan.plan_id, "ACCOUNT_NOT_CONNECTED")
            return False
        rebuild_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_PROTECTIVE_REBUILD]
        if not rebuild_legs:
            await self._set_status(plan, "PROTECTIVE_REBUILT")
            return True

        open_filled = _group_filled(legs, ROLL_LEG_TYPE_OPEN_NEW)
        old_rows = await self._protective_rows([str(leg.protective_id) for leg in rebuild_legs if leg.protective_id])
        specs: list[dict[str, Any]] = []
        failures: list[str] = []
        oco_map: dict[str, str] = {}
        for leg in rebuild_legs:
            old = old_rows.get(str(leg.protective_id)) if leg.protective_id else None
            if old is None:
                failures.append(f"{leg.protective_id}:MISSING")
                continue
            group_filled = open_filled.get(leg.leg_group, ZERO)
            quantity = min(Decimal(leg.quantity), group_filled)
            if quantity <= ZERO:
                # 该组实际未开新仓：旧单随旧仓撤销，不重建。
                await self._finish_leg(leg, status="CANCELLED", error="NO_OPEN_FILL")
                continue
            avg = await self._group_fill_avg(plan, legs, leg.leg_group)
            if avg is None:
                failures.append(f"{leg.protective_id}:COST_UNKNOWN")
                continue
            # P0：校验器必须用 plan 的账号/新合约读报价；无报价是"延后"，
            # 不能当成价格非法（否则含保护单的换月必然裸仓转人工）。
            probe = self.deps.price_validator
            if probe is not None:
                available = probe(int(plan.account_id), plan.symbol, plan.new_contract, avg)
                if available is None:
                    await self._defer(
                        plan.plan_id,
                        "PROTECTIVE_QUOTE_UNAVAILABLE",
                        risk=(RISK_QUOTE_UNAVAILABLE, RiskSeverity.HIGH),
                    )
                    return False
            cost_basis = Decimal(leg.cost_basis_price) if leg.cost_basis_price is not None else None
            if cost_basis is None:
                failures.append(f"{leg.protective_id}:COST_UNKNOWN")
                continue
            migrated = migrate_trigger_price(
                old_trigger_price=Decimal(old.trigger_price),
                old_cost_basis_price=cost_basis,
                new_fill_avg=avg,
                kind=str(old.kind),
                position_direction=Direction(str(old.position_direction)),
                tick_size=_tick_size(plan.symbol),
                price_validator=self._price_validator(plan),
            )
            if migrated.price is None or migrated.reason is not None:
                failures.append(f"{leg.protective_id}:{migrated.reason or 'PRICE_INVALID'}")
                continue
            specs.append(
                {
                    "protective_id": leg.protective_id,
                    "leg_id": int(leg.id),
                    "owner_id": int(old.owner_id),
                    "account_id": int(old.account_id),
                    "instance_id": old.instance_id,
                    "contract": plan.new_contract,
                    "symbol": plan.symbol,
                    "position_direction": str(old.position_direction),
                    "kind": str(old.kind),
                    "trigger_price": Decimal(migrated.price),
                    "trigger_when": str(old.trigger_when),
                    "quantity": quantity,
                    "oco_group": (
                        oco_map.setdefault(
                            str(old.oco_group),
                            f"{plan.plan_id}-{len(oco_map)}",
                        )
                        if old.oco_group
                        else None
                    ),
                }
            )

        if failures:
            # 任一条不合法：整组不提交，恢复旧单并转人工（OCO 整组同成同败）。
            for protective_id in {str(leg.protective_id) for leg in rebuild_legs if leg.protective_id}:
                await restore_for_roll(protective_id, plan_id=plan.plan_id)
            await self._mark_manual(
                plan,
                "PROTECTIVE_REBUILD_FAILED:" + ";".join(failures),
                risk_rule=RISK_PROTECTIVE_REBUILD_FAILED,
                severity=RiskSeverity.CRITICAL,
                keep_rolling=True,
            )
            return True

        # 幂等：若本轮已创建过计划保护单（重启/重入），视为已重建。
        existing = await list_roll_protectives(plan.plan_id)
        if existing:
            by_source = {str(row.roll_source_protective_id): row for row in existing}
            for item in specs:
                row = by_source.get(str(item["protective_id"]))
                if row is not None:
                    await self._finish_leg_by_id(
                        int(item["leg_id"]),
                        status="FILLED",
                        protective_id=row.protective_id,
                    )
            await self._set_status(plan, "PROTECTIVE_REBUILT")
            return True

        created = await create_roll_protectives(plan_id=plan.plan_id, items=specs, actor="roll")
        for item, row in zip(specs, created, strict=True):
            await self._finish_leg_by_id(int(item["leg_id"]), status="FILLED", protective_id=row.protective_id)
        await self._set_status(plan, "PROTECTIVE_REBUILT")
        await self._audit(
            plan,
            AUDIT_PROTECTIVE_REBUILT,
            "protective_rebuilt",
            new_contract=plan.new_contract,
            protective_ids=[row.protective_id for row in created],
            dedup="protective_rebuilt",
        )
        return True

    # ------------------------------------------------------------ 状态 8/9：ownership + 完成

    async def _handle_finish(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        await self._sync_plan_filled(plan)
        close_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_CLOSE_OLD]
        open_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_OPEN_NEW]
        if not close_legs:
            # 零腿计划（预检阻断转人工）不得被当成"平旧/开新已完成"：
            # 否则 retry 会把它误标 COMPLETED(0/0)，且旧仓仍在。转人工兜底。
            await self._mark_manual(
                plan,
                "NO_EXECUTABLE_LEGS",
                risk_rule=RISK_PARTIAL_STUCK,
                severity=RiskSeverity.HIGH,
            )
            return True
        close_done = all(Decimal(leg.filled_qty) >= Decimal(leg.quantity) for leg in close_legs)
        open_filled = sum(
            (Decimal(leg.filled_qty) for leg in open_legs),
            ZERO,
        )
        open_planned = sum(
            (Decimal(leg.quantity) for leg in open_legs),
            ZERO,
        )

        await self._migrate_ownership(plan, legs)

        if not close_done or open_filled < open_planned:
            reason = "OPEN_PARTIAL" if close_done else "CLOSE_PARTIAL"
            await self._mark_manual(
                plan,
                reason,
                risk_rule=RISK_PARTIAL_STUCK,
                severity=RiskSeverity.HIGH,
            )
            return True

        now = self.deps.now()
        await self._update_plan(
            plan.plan_id,
            status="COMPLETED",
            finished_at=now,
            last_error=None,
        )
        await self._audit(
            plan,
            AUDIT_COMPLETED,
            "completed",
            close_filled=str(plan.close_filled),
            open_filled=str(plan.open_filled),
            reduced_qty=str(plan.reduced_qty),
            dedup="completed",
        )
        return False
