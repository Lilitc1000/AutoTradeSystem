"""``RollExecutor`` 的等待/保护单撤销 handler mixin（async + DB）。

从 ``executor`` 原样搬出方法体：等待执行 bar、账号/日历/行情/快照门控、
target bar 顺延与撤旧保护单顺序不变。mixin 不定义 ``__init__`` / ``super()``；
依赖属性与跨 mixin 方法在 ``_ExecutorBase`` 类级声明。
"""

from __future__ import annotations

from decimal import Decimal

from futures_trading.common.order_contract import Direction
from futures_trading.common.risk_severity import RiskSeverity

from ....common.trading_calendar import TradingCalendarError
from ....common.types import ZERO
from ...domain.roll_policy import (
    ROLL_LEG_TYPE_PROTECTIVE_CANCEL,
)
from ...infrastructure.persistence.models import (
    RollLeg,
    RollPlan,
)
from ..execution import (
    SNAPSHOT_OK,
)
from ..risk_protection import (
    cancel_for_roll,
)
from .executor_repository import (
    _remaining_close_qty,
    _snapshot_direction_qty,
)
from .executor_types import (
    AUDIT_DEFERRED,
    AUDIT_PROTECTIVE_MIGRATED,
    REASON_EXEC_BAR_MISSED,
    REASON_PROTECTIVE_MIGRATED,
    RISK_EXEC_BAR_MISSED,
    RISK_MANUAL_REQUIRED,
    RISK_OWNERSHIP_CONFLICT,
    RISK_QUOTE_UNAVAILABLE,
    RISK_RETAINED,
    _ExecutorBase,
    _naive_local,
    _next_exec_bar,
)


class WaitingMixin(_ExecutorBase):
    # ------------------------------------------------------------ 状态 1：等执行 bar

    async def _handle_waiting(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        account = await self._account_state(plan)
        if account is None:
            await self._defer(plan.plan_id, "ACCOUNT_NOT_CONNECTED")
            return False
        if not account.active and not account.retained:
            await self._mark_cancelled(plan, actor="system", reason="ACCOUNT_DISABLED")
            return True
        if account.retained:
            # INV-ROLL-6：retained 不自动移仓，只告警；计划保持等待（人工取消/恢复）。
            await self._defer(
                plan.plan_id,
                "RETAINED_ACCOUNT",
                risk=(RISK_RETAINED, RiskSeverity.HIGH),
            )
            return False

        now = self.deps.now()
        target = plan.target_exec_bar_ts
        if target is None:
            try:
                target = _next_exec_bar(plan.symbol, now, include_current=True)
            except TradingCalendarError as exc:
                await self._defer(plan.plan_id, f"CALENDAR_UNAVAILABLE:{exc}")
                return False
            await self._update_plan(plan.plan_id, target_exec_bar_ts=target)
            await self._audit(
                plan,
                AUDIT_DEFERRED,
                "target_exec_bar",
                target_exec_bar_ts=target.isoformat(),
                dedup="target",
            )
            return False
        if _naive_local(now) < _naive_local(target):
            return False

        in_window = self._in_window(plan.symbol, account.profile, now)
        if not in_window:
            # 已错过目标 bar：顺延到下一可交易时段，不补历史 bar（INV-ROLL-22）。
            try:
                nxt = _next_exec_bar(plan.symbol, now)
            except TradingCalendarError as exc:
                await self._defer(plan.plan_id, f"CALENDAR_UNAVAILABLE:{exc}")
                return False
            if _naive_local(nxt) <= _naive_local(target):
                # 仍在目标 bar 窗口内但当前不满足精确 session（如午休），等下一轮。
                await self._defer(plan.plan_id, "OUTSIDE_EXEC_WINDOW")
                return False
            await self._update_plan(plan.plan_id, target_exec_bar_ts=nxt, last_error=REASON_EXEC_BAR_MISSED)
            await self._risk(
                plan,
                RISK_EXEC_BAR_MISSED,
                RiskSeverity.HIGH,
                f"missed:{target.isoformat()}",
                previous_target=target.isoformat(),
                next_target=nxt.isoformat(),
            )
            await self._audit(
                plan,
                AUDIT_DEFERRED,
                "exec_bar_missed",
                previous_target=target.isoformat(),
                next_target=nxt.isoformat(),
                dedup=f"missed:{target.isoformat()}",
            )
            return False

        if not account.resync_complete:
            await self._defer(plan.plan_id, "RESYNC_INCOMPLETE")
            return False
        if self.deps.tick_provider(plan.old_contract, plan.account_id) is None:
            await self._defer(
                plan.plan_id,
                "QUOTE_UNAVAILABLE",
                risk=(RISK_QUOTE_UNAVAILABLE, RiskSeverity.HIGH),
            )
            return False

        snapshot = await self._snapshot(plan)
        if snapshot is None or snapshot.state != SNAPSHOT_OK:
            state = "missing" if snapshot is None else snapshot.state
            await self._defer(plan.plan_id, f"SNAPSHOT_{state}")
            return False

        remaining = _remaining_close_qty(legs)
        held = _snapshot_direction_qty(snapshot, plan.old_contract, Direction(str(plan.direction)))
        if held < remaining:
            # 柜台持仓少于计划：归属/数据不一致，不猜测（设计 §5/§11）。
            await self._mark_manual(
                plan,
                "OLD_POSITION_INSUFFICIENT",
                risk_rule=RISK_OWNERSHIP_CONFLICT,
                severity=RiskSeverity.HIGH,
            )
            return True

        if Decimal(plan.strategy_qty) > ZERO:
            ownership = await self._rolling_ownership(plan)
            if ownership is None:
                await self._mark_manual(
                    plan,
                    "OWNERSHIP_MISSING",
                    risk_rule=RISK_OWNERSHIP_CONFLICT,
                    severity=RiskSeverity.HIGH,
                )
                return True

        await self._begin_execution(plan)
        return True

    # ------------------------------------------------------------ 状态 2：撤旧保护

    async def _handle_protective(self, plan: RollPlan, legs: list[RollLeg]) -> bool:
        cancel_legs = [leg for leg in legs if leg.leg_type == ROLL_LEG_TYPE_PROTECTIVE_CANCEL]
        if not cancel_legs:
            await self._set_status(plan, "CLOSE_SUBMITTED")
            return True
        rows = await self._protective_rows([str(leg.protective_id) for leg in cancel_legs if leg.protective_id])
        for leg in cancel_legs:
            if leg.status in ("CANCELLED", "FILLED"):
                continue
            row = rows.get(str(leg.protective_id)) if leg.protective_id else None
            if row is None:
                await self._finish_leg(leg, status="CANCELLED", error="PROTECTIVE_NOT_FOUND")
                continue
            if row.status in ("TRIGGERED", "EXECUTING"):
                # 保护单正在平仓：本轮不移仓，等终态后重新评估（设计 §8）。
                await self._defer(
                    plan.plan_id,
                    f"PROTECTIVE_{row.status}",
                    detail={"protective_id": row.protective_id},
                )
                return False
            if row.status == "ARMED":
                try:
                    await cancel_for_roll(
                        row.protective_id,
                        plan_id=plan.plan_id,
                        reason=REASON_PROTECTIVE_MIGRATED,
                    )
                except Exception as exc:  # noqa: BLE001 - 撤单失败必须延后/转人工
                    attempts = int(leg.attempts) + 1
                    await self._update_leg(leg.id, attempts=attempts, error=str(exc))
                    if attempts >= self.deps.max_attempts:
                        await self._mark_manual(
                            plan,
                            f"PROTECTIVE_CANCEL_FAILED:{exc}",
                            risk_rule=RISK_MANUAL_REQUIRED,
                            severity=RiskSeverity.HIGH,
                        )
                        return True
                    await self._defer(plan.plan_id, "PROTECTIVE_CANCEL_FAILED")
                    return False
            await self._finish_leg(leg, status="CANCELLED", error=REASON_PROTECTIVE_MIGRATED)
        await self._set_status(plan, "CLOSE_SUBMITTED")
        await self._audit(
            plan,
            AUDIT_PROTECTIVE_MIGRATED,
            "protective_cancelled",
            protective_ids=[leg.protective_id for leg in cancel_legs],
            to_status="CLOSE_SUBMITTED",
            dedup="protective_cancelled",
        )
        return True

    # ------------------------------------------------------------ 状态 3/4：平旧
