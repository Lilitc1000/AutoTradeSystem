"""``ManualCloseRunner`` 的 overlap/重试让路 mixin（async + DB）。

从 ``manual_close_runner`` 原样搬出方法体：保护单/在途减仓让路、WAIT/
RETRYABLE 预算、退避与 leg 状态迁移语义不变。mixin 不定义 ``__init__`` /
``super()``；依赖属性与跨 mixin 方法在 ``_ManualCloseRunnerBase`` 类级声明。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update

from futures_trading.common.order_contract import Offset
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.settings import settings

from ...domain.model.order import OrderStatus
from ...infrastructure.persistence.models import ManualCloseLeg, ManualCloseTask, Order, ProtectiveOrder
from .manual_close_runner_types import (
    ERR_OVERLAP,
    ERR_RETRY_EXHAUSTED,
    RISK_MANUAL_REQUIRED,
    RISK_OVERLAP,
    _backoff,
    _fmt,
    _ManualCloseRunnerBase,
)
from .manual_close_service import ACTIVE_TASK_STATUSES, TASK_MANUAL_REQUIRED, TASK_RETRY_WAIT, leg_signal_id


class RetryMixin(_ManualCloseRunnerBase):
    async def _overlap(self, task: ManualCloseTask, legs: list[ManualCloseLeg], now: datetime) -> bool:
        """保护单执行中/其他减仓委托在途时让路（避免并发超平）。

        只把 TRIGGERED/EXECUTING 保护单视为“正在减仓”；ARMED 仅是待命，
        长期存在时不应让任务永久 WAIT。任务自身的 signal 不参与判断。
        """
        own_signals = {leg_signal_id(task.task_id, leg.leg_no) for leg in legs}
        async with self._db().session() as session:
            protective = (
                (
                    await session.execute(
                        select(ProtectiveOrder.protective_id)
                        .where(
                            ProtectiveOrder.account_id == task.account_id,
                            ProtectiveOrder.contract == task.contract,
                            ProtectiveOrder.position_direction == task.position_direction,
                            ProtectiveOrder.status.in_(("TRIGGERED", "EXECUTING")),
                        )
                        .limit(1)
                    )
                )
                .scalars()
                .first()
            )
            conditions = [
                Order.account_id == task.account_id,
                Order.contract == task.contract,
                Order.direction == task.close_direction,
                Order.offset.in_(
                    (
                        Offset.CLOSE.value,
                        Offset.CLOSE_TODAY.value,
                        Offset.CLOSE_YESTERDAY.value,
                    )
                ),
                Order.status.in_(
                    (
                        OrderStatus.PENDING.value,
                        OrderStatus.SUBMITTED.value,
                        OrderStatus.PARTIAL.value,
                    )
                ),
            ]
            if own_signals:
                # PostgreSQL 的 NOT IN 遇到 NULL 结果为 NULL（非真）→ 外部/对账
                # 补拉订单（signal_id 为 NULL）会被漏掉。必须显式把 NULL 纳入
                # 让路判断，否则并发减仓可能超平。
                conditions.append(
                    or_(
                        Order.signal_id.is_(None),
                        Order.signal_id.not_in(own_signals),
                    )
                )
            inflight = list((await session.execute(select(Order.order_id).where(*conditions))).scalars())
        if protective is None and not inflight:
            return False
        key = (task.id, ERR_OVERLAP)
        if not self._throttled(key, now):
            return True
        await self._persist_risk(
            RISK_OVERLAP,
            {
                "task_id": task.task_id,
                "account_id": task.account_id,
                "contract": task.contract,
                "protective_id": protective,
                "inflight_order_ids": [str(order_id) for order_id in inflight[:10]],
            },
            severity=RiskSeverity.MEDIUM,
        )
        return True

    # ---------------------------------------------------------------- 延迟/终态

    async def _defer_by_pk(self, task_pk: int, *, kind: str, code: str, error: str, now: datetime) -> None:
        async with self._db().session() as session:
            task = (await session.execute(select(ManualCloseTask).where(ManualCloseTask.id == task_pk))).scalar_one()
            legs = await self._load_legs_with(session, task_pk)
        await self._defer(task, legs, kind=kind, code=code, error=error, now=now)

    async def _defer(
        self,
        task: ManualCloseTask,
        legs: list[ManualCloseLeg],
        *,
        kind: str,
        code: str,
        error: str,
        now: datetime,
        risk_rule: str | None = None,
        severity: RiskSeverity = RiskSeverity.MEDIUM,
    ) -> None:
        """推迟到下一次重试；WAIT 不计数，RETRYABLE 计数并受 5 次上限。"""
        retry_count = int(task.retryable_failure_count)
        wait_count = int(task.wait_round_count)
        if kind == "RETRYABLE":
            retry_count += 1
            if retry_count >= settings.manual_close_max_retryable_failures:
                # 达到上限不再进入 RETRY_WAIT，但第 N 次失败必须落库：终态
                # UPDATE 若只写终态字段会让计数停在 N-1（第 5 次丢计数）。
                async with self._db().session() as session:
                    result = await session.execute(
                        update(ManualCloseTask)
                        .where(
                            ManualCloseTask.id == task.id,
                            ManualCloseTask.status.in_(ACTIVE_TASK_STATUSES),
                        )
                        .values(
                            retryable_failure_count=retry_count,
                            wait_round_count=wait_count,
                            updated_at=now,
                        )
                    )
                    if not getattr(result, "rowcount", 0):
                        return
                    await session.flush()
                task.retryable_failure_count = retry_count
                task.wait_round_count = wait_count
                await self._finish(
                    task,
                    legs,
                    TASK_MANUAL_REQUIRED,
                    code=ERR_RETRY_EXHAUSTED,
                    error=(f"真实失败达到 {settings.manual_close_max_retryable_failures} 次，最后一次: {error}"),
                    now=now,
                    position=None,
                    risk_rule=RISK_MANUAL_REQUIRED,
                    severity=RiskSeverity.HIGH,
                )
                return
            delay = _backoff(settings.manual_close_retry_backoff_seconds, retry_count)
        elif kind == "WAIT":
            wait_count += 1
            delay = _backoff(settings.manual_close_wait_backoff_seconds, wait_count)
        else:
            delay = _backoff(settings.manual_close_retry_backoff_seconds, 99)
        next_retry = now + timedelta(seconds=delay)
        if task.deadline_at is not None and next_retry > task.deadline_at:
            next_retry = task.deadline_at

        current_leg = self._current_leg(legs)
        # 设计 §3.2：SUBMITTING/ACTIVE/PARTIAL 均可转 RETRY_WAIT。必须一起
        # 迁移，否则任务已 RETRY_WAIT 而 leg 停在 SUBMITTING/ACTIVE，审计与
        # 下一轮 current_leg 判定不一致；未决 attempt 仍由 attempt 表驱动。
        leg_previous = current_leg.status if current_leg is not None else None
        leg_to_retry = (
            current_leg is not None
            and current_leg.status not in ("FILLED", "CANCELLED", "MANUAL_REQUIRED")
            and current_leg.status != "RETRY_WAIT"
        )
        async with self._db().session() as session:
            result = await session.execute(
                update(ManualCloseTask)
                .where(
                    ManualCloseTask.id == task.id,
                    ManualCloseTask.status.in_(ACTIVE_TASK_STATUSES),
                )
                .values(
                    status=TASK_RETRY_WAIT,
                    next_retry_at=next_retry,
                    retryable_failure_count=retry_count,
                    wait_round_count=wait_count,
                    last_error_code=code,
                    last_error=error[:2000],
                    lease_owner=None,
                    lease_expires_at=None,
                    updated_at=now,
                    version=ManualCloseTask.version + 1,
                )
            )
            if not getattr(result, "rowcount", 0):
                return
            if current_leg is not None:
                values: dict[str, Any] = {
                    "next_retry_at": next_retry,
                    "last_error_code": code,
                    "last_error": error[:2000],
                    "updated_at": now,
                }
                if leg_to_retry:
                    values["status"] = "RETRY_WAIT"
                await session.execute(
                    update(ManualCloseLeg).where(ManualCloseLeg.id == current_leg.id).values(**values)
                )
            await session.flush()
        task.status = TASK_RETRY_WAIT
        task.next_retry_at = next_retry
        task.retryable_failure_count = retry_count
        task.wait_round_count = wait_count
        task.last_error_code = code
        task.last_error = error
        if current_leg is not None:
            current_leg.next_retry_at = next_retry
            current_leg.last_error_code = code
            current_leg.last_error = error
            if leg_to_retry:
                current_leg.status = "RETRY_WAIT"
        if leg_to_retry and current_leg is not None:
            await self._audit(
                "manual_close.task.transition",
                {
                    "task_id": task.task_id,
                    "account_id": task.account_id,
                    "contract": task.contract,
                    "leg_no": current_leg.leg_no,
                    "offset": current_leg.offset,
                    "from": leg_previous,
                    "to": "RETRY_WAIT",
                    "reason": kind,
                    "code": code,
                    "filled_quantity": _fmt(current_leg.filled_quantity),
                },
            )

        if risk_rule is not None:
            await self._persist_risk(
                risk_rule,
                {
                    "task_id": task.task_id,
                    "account_id": task.account_id,
                    "contract": task.contract,
                    "attempt_no": current_leg.current_attempt_no if current_leg else None,
                    "error": error,
                },
                severity=severity,
            )
        key = (task.id, code)
        if not self._throttled(key, now):
            return
        await self._audit(
            "manual_close.task.retry_wait",
            {
                "task_id": task.task_id,
                "account_id": task.account_id,
                "contract": task.contract,
                "kind": kind,
                "code": code,
                "error": error[:2000],
                "retryable_failure_count": retry_count,
                "wait_round_count": wait_count,
                "next_retry_at": next_retry.isoformat(),
                "deadline_at": task.deadline_at.isoformat() if task.deadline_at else None,
            },
        )
        self._logger.info(
            "人工平仓任务等待 task_id=%s kind=%s code=%s retry=%s wait=%s next=%s",
            task.task_id,
            kind,
            code,
            retry_count,
            wait_count,
            next_retry.isoformat(),
        )
