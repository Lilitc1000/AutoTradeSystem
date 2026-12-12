"""``ManualCloseRunner`` 的 attempt 查询/解析/取消来源 mixin（async + DB）。

从 ``manual_close_runner`` 原样搬出方法体：未决 attempt 定位、订单归属隔离、
撤单来源辨识（INV-F10-24）、解析结果与审计写入语义不变。mixin 不定义
``__init__`` / ``super()``；依赖属性与跨 mixin 方法在 ``_ManualCloseRunnerBase``
类级声明。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select, update

from futures_trading.common.risk_severity import RiskSeverity

from ....common.types import ZERO
from ...domain.model.order import OrderStatus
from ...infrastructure.persistence.models import (
    AuditLog,
    ManualCloseAttempt,
    ManualCloseLeg,
    ManualCloseTask,
    Order,
)
from .manual_close_runner_types import (
    ATTEMPT_ORDER_TIME_TOLERANCE_SECONDS,
    ATTEMPT_UNRESOLVED_STATUSES,
    CANCEL_AUDIT_EXECUTOR,
    CANCEL_AUDIT_REQUEST,
    CANCEL_SOURCE_EXECUTOR,
    CANCEL_SOURCE_EXTERNAL,
    CANCEL_SOURCE_SYSTEM,
    ERR_ORDER_REJECTED,
    ERR_ORDER_UNKNOWN,
    ERR_SUPERSEDED,
    FINAL_ORDER_STATUSES,
    RISK_PARTIAL,
    RISK_SUPERSEDED,
    RealtimePosition,
    _fmt,
    _ManualCloseRunnerBase,
)
from .manual_close_service import TASK_MANUAL_REQUIRED


class AttemptReadMixin(_ManualCloseRunnerBase):
    async def _unresolved_attempt(self, leg: ManualCloseLeg) -> ManualCloseAttempt | None:
        async with self._db().session() as session:
            return (
                await session.execute(
                    select(ManualCloseAttempt)
                    .where(
                        ManualCloseAttempt.leg_id == leg.id,
                        ManualCloseAttempt.status.in_(ATTEMPT_UNRESOLVED_STATUSES),
                    )
                    .order_by(ManualCloseAttempt.attempt_no.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()

    async def _attempt_orders(self, attempt: ManualCloseAttempt) -> list[Order]:
        """本 attempt 归属订单（含执行器内部追价轮），排除其他 attempt 主键。

        ``created_at`` 使用容差覆盖事务/时钟边界；同时排除同一 leg 其他
        attempt 的主订单键，避免快速重试时把上一 attempt 的成交重复计入。
        """
        created_after = attempt.created_at - timedelta(seconds=ATTEMPT_ORDER_TIME_TOLERANCE_SECONDS)
        async with self._db().session() as session:
            orders = await self._orders_for_signals(
                session,
                account_id=None,
                signal_ids=[attempt.signal_id],
                created_after=created_after,
            )
            other_keys = set(
                (
                    await session.execute(
                        select(ManualCloseAttempt.idempotency_key).where(
                            ManualCloseAttempt.leg_id == attempt.leg_id,
                            ManualCloseAttempt.id != attempt.id,
                        )
                    )
                ).scalars()
            )
        return [order for order in orders if order.idempotency_key not in other_keys]

    async def _cancel_source(self, orders: list[Order]) -> str:
        """本 attempt 被撤订单的来源（INV-F10-24），逐笔辨识。

        - 任一订单有 ``order.cancel.request``：用户经 API 撤单（请求审计先行落库）；
        - 任一笔没有 ``order.cancel.executor``：存在不可辨识的外部撤单；
        - 全部订单都有执行器标记：纯执行器自身追价撤单。

        同一 attempt 可能包含多轮追价订单，只有**全部**被撤订单都由本次
        执行器撤销才允许报剩余量；任一外部撤单（含恢复时标记缺失）都视为
        接管。快照对账写入的 ``order.cancelled_from_broker_snapshot`` 不在
        此查询中，归入外部未知（不可辨识 → 视为接管）。
        """
        order_ids = [order.order_id for order in orders]
        if not order_ids:
            return CANCEL_SOURCE_EXTERNAL
        async with self._db().session() as session:
            rows = (
                await session.execute(
                    select(AuditLog.detail["order_id"].astext, AuditLog.action).where(
                        AuditLog.action.in_((CANCEL_AUDIT_REQUEST, CANCEL_AUDIT_EXECUTOR)),
                        AuditLog.detail["order_id"].astext.in_(order_ids),
                    )
                )
            ).all()
        actions_by_order: dict[str, set[str]] = {order_id: set() for order_id in order_ids}
        for order_id, action in rows:
            actions_by_order.setdefault(str(order_id), set()).add(str(action))
        if any(CANCEL_AUDIT_REQUEST in actions for actions in actions_by_order.values()):
            return CANCEL_SOURCE_SYSTEM
        if any(CANCEL_AUDIT_EXECUTOR not in actions for actions in actions_by_order.values()):
            return CANCEL_SOURCE_EXTERNAL
        return CANCEL_SOURCE_EXECUTOR

    async def _resolve_attempt(
        self,
        task: ManualCloseTask,
        leg: ManualCloseLeg,
        attempt: ManualCloseAttempt,
        *,
        position: RealtimePosition | None,
        now: datetime,
    ) -> str:
        """解析未决 attempt，返回 PENDING/ZERO/PARTIAL/FILLED/SUPERSEDED。

        不在这里 defer/complete：调用方按 outcome 决定下一动作，避免同一轮
        既写 RETRY_WAIT 又判完成。
        """
        orders = await self._attempt_orders(attempt)
        unresolved = [order for order in orders if str(order.status) not in FINAL_ORDER_STATUSES]
        if unresolved:
            async with self._db().session() as session:
                await session.execute(
                    update(ManualCloseAttempt)
                    .where(
                        ManualCloseAttempt.id == attempt.id,
                        ManualCloseAttempt.status == "PUBLISHING",
                    )
                    .values(status="SUBMITTED", submitted_at=attempt.submitted_at or now)
                )
            attempt.status = "SUBMITTED"
            attempt.submitted_at = attempt.submitted_at or now
            return "PENDING"

        filled = sum((Decimal(order.filled_quantity) for order in orders), ZERO)
        filled = min(filled, Decimal(attempt.requested_quantity))
        cancelled_orders = [order for order in orders if str(order.status) == OrderStatus.CANCELLED.value]
        # INV-F10-24：部分成交后被撤销同样可能是用户/外部接管。只要存在
        # 撤单且未全部成交，就必须查撤单来源；只有执行器自身追价撤单
        # （EXECUTOR_CHASE）才允许为剩余量创建下一 attempt。
        if cancelled_orders and filled < Decimal(attempt.requested_quantity):
            source = await self._cancel_source(cancelled_orders)
            if source != CANCEL_SOURCE_EXECUTOR:
                # 用户撤单/外部撤单（含恢复时标记缺失）：视为接管，不猜测、
                # 不重报（INV-F10-24）。执行器自身追价撤单继续走 ZERO/
                # PARTIAL→重试。
                await self._mark_attempt_resolved(
                    attempt,
                    "REJECTED",
                    filled,
                    now,
                    error_code=ERR_SUPERSEDED,
                    error="任务挂单已被外部撤销/接管",
                )
                await self._refresh_fills(task, [leg], now)
                await self._finish(
                    task,
                    [leg],
                    TASK_MANUAL_REQUIRED,
                    code=ERR_SUPERSEDED,
                    error="任务挂单已被外部撤销/接管，未自动重报",
                    now=now,
                    position=position,
                    risk_rule=RISK_SUPERSEDED,
                    severity=RiskSeverity.MEDIUM,
                )
                return "SUPERSEDED"

        if filled <= ZERO:
            await self._mark_attempt_resolved(
                attempt,
                "REJECTED",
                ZERO,
                now,
                error_code=ERR_ORDER_REJECTED,
                error="attempt 零成交且订单已终结",
            )
            await self._refresh_fills(task, [leg], now)
            return "ZERO"

        await self._refresh_fills(task, [leg], now)
        if Decimal(leg.filled_quantity) >= Decimal(leg.planned_quantity):
            await self._mark_attempt_resolved(attempt, "FILLED", filled, now)
            return "FILLED"
        await self._mark_attempt_resolved(attempt, "PARTIAL", filled, now)
        return "PARTIAL"

    async def _handle_outcome(
        self,
        task: ManualCloseTask,
        legs: list[ManualCloseLeg],
        leg: ManualCloseLeg,
        outcome: str,
        *,
        position: RealtimePosition | None,
        now: datetime,
    ) -> None:
        """按 attempt 解析结果推进任务（PENDING 不消耗失败次数）。"""
        if outcome == "PENDING":
            await self._defer(
                task,
                legs,
                kind="UNKNOWN",
                code=ERR_ORDER_UNKNOWN,
                error="订单仍在途，等待投影/对账后再推进",
                now=now,
            )
        elif outcome == "ZERO":
            await self._defer(
                task,
                legs,
                kind="RETRYABLE",
                code=ERR_ORDER_REJECTED,
                error="attempt 零成交且订单已终结，按真实失败重试",
                now=now,
            )
        elif outcome == "PARTIAL":
            await self._defer(
                task,
                legs,
                kind="RETRYABLE",
                code=ERR_ORDER_REJECTED,
                error=(f"部分成交 {_fmt(leg.filled_quantity)}/{_fmt(leg.planned_quantity)} 手，剩余等待下一 attempt"),
                now=now,
                risk_rule=RISK_PARTIAL,
                severity=RiskSeverity.MEDIUM,
            )
        elif outcome == "FILLED":
            await self._maybe_complete(task, legs, position=position, now=now)
        # SUPERSEDED：_resolve_attempt 已写终态，不再重报。

    async def _mark_attempt_resolved(
        self,
        attempt: ManualCloseAttempt,
        status: str,
        filled: Decimal,
        now: datetime,
        *,
        error_code: str | None = None,
        error: str | None = None,
    ) -> None:
        async with self._db().session() as session:
            attempt_row = (
                await session.execute(
                    select(ManualCloseAttempt).where(ManualCloseAttempt.id == attempt.id).with_for_update()
                )
            ).scalar_one()
            attempt_row.status = status
            attempt_row.filled_quantity = filled
            attempt_row.resolved_at = now
            attempt_row.error_code = error_code
            attempt_row.error = error[:2000] if error else None
            await session.flush()
        attempt.status = status
        attempt.filled_quantity = filled
        attempt.resolved_at = now
        attempt.error_code = error_code
        attempt.error = error

    async def _order_by_key(self, idempotency_key: str) -> Order | None:
        async with self._db().session() as session:
            return (
                await session.execute(select(Order).where(Order.idempotency_key == idempotency_key))
            ).scalar_one_or_none()
