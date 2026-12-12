"""``ManualCloseRunner`` 的计划生成 mixin（async + DB）。

从 ``manual_close_runner`` 原样搬出方法体：显式桶优先、实时持仓裁剪、
total_planned 同步下降与审计语义不变。mixin 不定义 ``__init__`` /
``super()``；依赖属性与跨 mixin 方法在 ``_ManualCloseRunnerBase`` 类级声明。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import select, update

from futures_trading.common.instrument import SHFE_LIKE_EXCHANGES
from futures_trading.common.order_contract import Offset

from ....common.instrument_registry import get_instrument
from ....common.types import ZERO
from ...infrastructure.persistence.models import AuditLog, ManualCloseLeg, ManualCloseTask
from .manual_close_runner_types import (
    RESULT_SOURCE_BROKER,
    RealtimePosition,
    _fmt,
    _ManualCloseRunnerBase,
)
from .manual_close_service import PLAN_PLANNED, TASK_COMPLETED, TASK_RUNNING


class PlanMixin(_ManualCloseRunnerBase):
    def _build_plans(self, task: ManualCloseTask, position: RealtimePosition) -> list[tuple[Offset, Decimal]]:
        requested = Decimal(task.requested_quantity)
        # 注册表异常直接上抛给 run_once → WAIT；绝不按非 SHFE 单腿盲拆。
        instrument = get_instrument(task.symbol)
        is_shfe = instrument.exchange in SHFE_LIKE_EXCHANGES
        offset = task.requested_offset
        plans: list[tuple[Offset, Decimal]] = []
        if offset == Offset.CLOSE.value:
            total = position.today + position.yesterday
            quantity = min(requested, total)
            if quantity <= ZERO:
                return []
            if is_shfe:
                yesterday_lots = min(quantity, position.yesterday)
                if yesterday_lots > ZERO:
                    plans.append((Offset.CLOSE_YESTERDAY, yesterday_lots))
                today_lots = quantity - yesterday_lots
                if today_lots > ZERO:
                    plans.append((Offset.CLOSE_TODAY, today_lots))
            else:
                plans.append((Offset.CLOSE, quantity))
            return plans
        # 显式桶优先：只规划对应桶，不擅自换桶。
        bucket = position.today if offset == Offset.CLOSE_TODAY.value else position.yesterday
        quantity = min(requested, bucket)
        if quantity > ZERO:
            plans.append((Offset(offset), quantity))
        return plans

    async def _plan(self, task: ManualCloseTask, position: RealtimePosition, now: datetime) -> list[ManualCloseLeg]:
        plans = self._build_plans(task, position)
        if not plans:
            if position.total <= ZERO:
                await self._finish(
                    task,
                    [],
                    TASK_COMPLETED,
                    code="COMPLETED_EMPTY",
                    error="柜台无对应可平持仓",
                    now=now,
                    position=position,
                )
            else:
                # 显式桶（CLOSE_TODAY/CLOSE_YESTERDAY）当前为 0：不擅自换桶，
                # 保持 UNPLANNED 等待（不消耗失败次数，30 分钟到点转人工）。
                await self._defer(
                    task,
                    [],
                    kind="WAIT",
                    code="CLOSE_BUCKET_EMPTY",
                    error="显式平仓桶可平量为 0，不擅自换桶",
                    now=now,
                )
            return []
        planned_total = sum((quantity for _offset, quantity in plans), ZERO)
        async with self._db().session() as session:
            result = await session.execute(
                update(ManualCloseTask)
                .where(
                    ManualCloseTask.id == task.id,
                    ManualCloseTask.status == TASK_RUNNING,
                    ManualCloseTask.lease_owner == self._lease_owner,
                )
                .values(
                    plan_state=PLAN_PLANNED,
                    total_planned=planned_total,
                    total_filled=ZERO,
                    updated_at=now,
                    version=ManualCloseTask.version + 1,
                )
            )
            if not getattr(result, "rowcount", 0):
                return []
            legs: list[ManualCloseLeg] = []
            for index, (leg_offset, quantity) in enumerate(plans, start=1):
                leg = ManualCloseLeg(
                    task_id=task.id,
                    leg_no=index,
                    offset=leg_offset.value,
                    planned_quantity=quantity,
                    filled_quantity=ZERO,
                    status="PLANNED",
                    current_attempt_no=0,
                )
                session.add(leg)
                legs.append(leg)
            session.add(
                AuditLog(
                    action="manual_close.task.plan",
                    actor=self._lease_owner,
                    detail={
                        "task_id": task.task_id,
                        "account_id": task.account_id,
                        "contract": task.contract,
                        "requested_offset": task.requested_offset,
                        "requested_quantity": _fmt(task.requested_quantity),
                        "total_planned": _fmt(planned_total),
                        "position_source": RESULT_SOURCE_BROKER,
                        "position_today": _fmt(position.today),
                        "position_yesterday": _fmt(position.yesterday),
                        "legs": [
                            {
                                "leg_no": index,
                                "offset": leg_offset.value,
                                "planned_quantity": _fmt(quantity),
                            }
                            for index, (leg_offset, quantity) in enumerate(plans, start=1)
                        ],
                        "adjust_reason": "realtime_broker_position",
                    },
                )
            )
            await session.flush()
        task.plan_state = PLAN_PLANNED
        task.total_planned = planned_total
        task.total_filled = ZERO
        self._logger.info(
            "人工平仓任务规划 task_id=%s contract=%s legs=%s planned=%s",
            task.task_id,
            task.contract,
            [(leg.offset, _fmt(leg.planned_quantity)) for leg in legs],
            _fmt(planned_total),
        )
        return legs

    async def _trim_leg(
        self,
        task: ManualCloseTask,
        leg: ManualCloseLeg,
        position: RealtimePosition,
        now: datetime,
    ) -> Decimal | None:
        """按实时可平量裁剪本 leg 计划量；返回本次可报数量（0=不足）。"""
        remaining = Decimal(leg.planned_quantity) - Decimal(leg.filled_quantity)
        if remaining <= ZERO:
            return ZERO
        offset = leg.offset
        if offset == Offset.CLOSE_TODAY.value:
            closeable = position.today
        elif offset == Offset.CLOSE_YESTERDAY.value:
            closeable = position.yesterday
        else:
            closeable = position.today + position.yesterday
        lots = min(remaining, closeable)
        if lots < remaining and lots > ZERO:
            # 只减少本 leg 计划量（不增、不换桶），total_planned 同步下降。
            new_planned = Decimal(leg.filled_quantity) + lots
            async with self._db().session() as session:
                result = await session.execute(
                    update(ManualCloseLeg)
                    .where(
                        ManualCloseLeg.id == leg.id,
                        ManualCloseLeg.planned_quantity == leg.planned_quantity,
                    )
                    .values(planned_quantity=new_planned, updated_at=now)
                )
                if not getattr(result, "rowcount", 0):
                    return None
                new_total = (
                    await session.execute(select(ManualCloseTask.total_planned).where(ManualCloseTask.id == task.id))
                ).scalar_one()
                new_planned_total = Decimal(new_total) - (Decimal(leg.planned_quantity) - new_planned)
                if new_planned_total < Decimal(task.total_filled):
                    new_planned_total = Decimal(task.total_filled)
                await session.execute(
                    update(ManualCloseTask)
                    .where(
                        ManualCloseTask.id == task.id,
                        ManualCloseTask.status == TASK_RUNNING,
                    )
                    .values(total_planned=new_planned_total, updated_at=now)
                )
                await session.flush()
            session_detail = {
                "task_id": task.task_id,
                "leg_no": leg.leg_no,
                "offset": leg.offset,
                "before": _fmt(leg.planned_quantity),
                "after": _fmt(new_planned),
                "reason": "realtime_broker_closeable",
            }
            await self._audit("manual_close.task.adjust", session_detail)
            self._logger.info(
                "人工平仓裁剪 task_id=%s leg=%s planned %s→%s（实时可平 %s）",
                task.task_id,
                leg.leg_no,
                _fmt(leg.planned_quantity),
                _fmt(new_planned),
                _fmt(closeable),
            )
            leg.planned_quantity = new_planned
            task.total_planned = new_planned_total
        return lots

    # ---------------------------------------------------------------- attempt
