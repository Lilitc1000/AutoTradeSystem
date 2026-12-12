"""``ManualCloseRunner`` 的成交刷新/完成判定 mixin（async + DB）。

从 ``manual_close_runner`` 原样搬出方法体：订单投影汇总、迟到成交、leg
状态迁移与完成前实时持仓确认语义不变。mixin 不定义 ``__init__`` /
``super()``；依赖属性与跨 mixin 方法在 ``_FillsBase`` 类级声明。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ....common.types import ZERO
from ...domain.model.order import OrderStatus
from ...infrastructure.persistence.models import AuditLog, ManualCloseLeg, ManualCloseTask, Order
from .manual_close_runner_types import RealtimePosition, _fmt, _ManualCloseRunnerBase
from .manual_close_service import TASK_COMPLETED, TASK_RUNNING, leg_signal_id


class FillsMixin(_ManualCloseRunnerBase):
    # ---------------------------------------------------------------- 成交汇总

    @staticmethod
    async def _orders_for_signals(
        session: AsyncSession,
        *,
        account_id: int | None,
        signal_ids: list[str],
        created_after: datetime | None = None,
    ) -> list[Order]:
        if not signal_ids:
            return []
        stmt = select(Order).where(Order.signal_id.in_(signal_ids))
        if account_id is not None:
            stmt = stmt.where(Order.account_id == account_id)
        if created_after is not None:
            stmt = stmt.where(Order.created_at >= created_after)
        return list((await session.execute(stmt.order_by(Order.id))).scalars())

    async def _signal_orders(self, task: ManualCloseTask, signal_id: str) -> list[Order]:
        async with self._db().session() as session:
            return await self._orders_for_signals(
                session,
                account_id=task.account_id,
                signal_ids=[signal_id],
            )

    async def _inflight_ids(self, task: ManualCloseTask, legs: list[ManualCloseLeg]) -> list[str]:
        """本任务归属的非终态委托（含执行器内部追价轮次）。"""
        signal_ids = [leg_signal_id(task.task_id, leg.leg_no) for leg in legs]
        if not signal_ids:
            return []
        async with self._db().session() as session:
            rows = (
                await session.execute(
                    select(Order.order_id).where(
                        Order.signal_id.in_(signal_ids),
                        Order.status.in_(
                            (
                                OrderStatus.PENDING.value,
                                OrderStatus.SUBMITTED.value,
                                OrderStatus.PARTIAL.value,
                            )
                        ),
                    )
                )
            ).scalars()
            return [str(order_id) for order_id in rows]

    async def _refresh_fills(self, task: ManualCloseTask, legs: list[ManualCloseLeg], now: datetime) -> bool:
        """按订单投影汇总各 leg 累计成交（含迟到成交）；不超计划。"""
        if not legs:
            return False
        changed = False
        async with self._db().session() as session:
            orders = await self._orders_for_signals(
                session,
                account_id=task.account_id,
                signal_ids=[leg_signal_id(task.task_id, leg.leg_no) for leg in legs],
            )
            by_signal: dict[str, Decimal] = {}
            for order in orders:
                key = str(order.signal_id or "")
                by_signal[key] = by_signal.get(key, ZERO) + Decimal(order.filled_quantity)
            total = ZERO
            for leg in legs:
                signal_id = leg_signal_id(task.task_id, leg.leg_no)
                filled = min(by_signal.get(signal_id, ZERO), leg.planned_quantity)
                previous = leg.status
                target = "FILLED" if filled >= leg.planned_quantity else ("PARTIAL" if filled > ZERO else leg.status)
                status_change = previous not in ("FILLED", "CANCELLED", "MANUAL_REQUIRED") and target != previous
                if filled != leg.filled_quantity or status_change:
                    # task/legs 来自已关闭的读取 session（detached）：直接
                    # 修改对象不会被本 session flush，必须显式 UPDATE。
                    values: dict[str, Any] = {
                        "filled_quantity": filled,
                        "updated_at": now,
                    }
                    if status_change:
                        values["status"] = target
                    await session.execute(update(ManualCloseLeg).where(ManualCloseLeg.id == leg.id).values(**values))
                    leg.filled_quantity = filled
                    leg.updated_at = now
                    changed = True
                    if status_change:
                        leg.status = target
                        session.add(
                            AuditLog(
                                action="manual_close.task.transition",
                                actor=self._lease_owner,
                                detail={
                                    "task_id": task.task_id,
                                    "account_id": task.account_id,
                                    "contract": task.contract,
                                    "leg_no": leg.leg_no,
                                    "offset": leg.offset,
                                    "from": previous,
                                    "to": target,
                                    "planned_quantity": _fmt(leg.planned_quantity),
                                    "filled_quantity": _fmt(filled),
                                    "source": "order_projection",
                                },
                            )
                        )
                total += filled
            if total != task.total_filled:
                await session.execute(
                    update(ManualCloseTask)
                    .where(ManualCloseTask.id == task.id)
                    .values(total_filled=total, updated_at=now)
                )
                task.total_filled = total
                task.updated_at = now
                changed = True
            if changed:
                await session.flush()
        return changed

    # ---------------------------------------------------------------- 完成/规划

    async def _maybe_complete(
        self,
        task: ManualCloseTask,
        legs: list[ManualCloseLeg],
        *,
        position: RealtimePosition | None,
        now: datetime,
    ) -> bool:
        if task.status != TASK_RUNNING:
            return task.status == TASK_COMPLETED
        if not legs:
            # UNPLANNED 任务尚未生成 legs，不能因“没有待办 leg”判完成。
            return False
        if any(leg.status == "MANUAL_REQUIRED" for leg in legs):
            return False
        inflight = await self._inflight_ids(task, legs)
        pending = [leg for leg in legs if leg.status not in ("FILLED", "CANCELLED")]
        planned_done = task.total_planned > ZERO and task.total_filled >= task.total_planned
        broker_empty = position is not None and position.total <= ZERO and not inflight
        if pending and not planned_done and not broker_empty:
            return False
        if position is None:
            # 完成前必须由实时柜台持仓确认 flat；本地投影/任务 filled
            # 只能证明“任务计划量已成交”，不能证明柜台没有其它来源的持仓。
            # 查询失败/会话不可用则不完成，下一轮重试（绝不猜测）。
            position = await self._safe_position(task)
            if position is None:
                return False
        await self._finish(
            task,
            legs,
            TASK_COMPLETED,
            code="COMPLETED",
            error=None,
            now=now,
            position=position,
        )
        return True
