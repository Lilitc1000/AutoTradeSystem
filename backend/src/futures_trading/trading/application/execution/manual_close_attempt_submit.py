"""``ManualCloseRunner`` 的 attempt 提交/等待/落库 mixin（async + DB）。

从 ``manual_close_runner`` 原样搬出方法体：attempt 幂等键、出口占位、
提交异常分类、UNKNOWN 保持与订单投影等待语义不变（钱包/事务顺序逐字保留）。
mixin 不定义 ``__init__`` / ``super()``；依赖属性与跨 mixin 方法在
``_ManualCloseRunnerBase`` 类级声明。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError

from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.risk_severity import RiskSeverity

from ....common.market_data_dto import Tick
from ....common.order_dto import OrderCommand
from ....common.types import ZERO, Price, Quantity
from ...domain.model.order import OrderStatus
from ...infrastructure.persistence.models import AuditLog, ManualCloseAttempt, ManualCloseLeg, ManualCloseTask
from .manual_close_runner_types import (
    ATTEMPT_ORDER_TIME_TOLERANCE_SECONDS,
    ERR_ORDER_REJECTED,
    ERR_ORDER_UNKNOWN,
    ERR_SUBMIT_FAILED,
    LEDGER_POLL_SECONDS,
    LEDGER_WAIT_SECONDS,
    RISK_MANUAL_REQUIRED,
    _fmt,
    _ManualCloseRunnerBase,
)
from .manual_close_service import TASK_MANUAL_REQUIRED, TASK_RUNNING, leg_signal_id
from .order_projection import (
    RESERVATION_REASON,
    claim_order_idempotency,
    command_reservation_record,
    reject_order_reservation,
)


class AttemptSubmitMixin(_ManualCloseRunnerBase):
    async def _submit_attempt(
        self,
        task: ManualCloseTask,
        leg: ManualCloseLeg,
        lots: Decimal,
        *,
        tick: Tick | None,
        now: datetime,
    ) -> None:
        try:
            direction = Direction(task.close_direction)
            offset = Offset(leg.offset)
            price_type = PriceType(task.price_type)
        except ValueError as exc:
            await self._finish(
                task,
                [leg],
                TASK_MANUAL_REQUIRED,
                code="INVALID_CLOSE_PARAMETER",
                error=f"平仓参数非法: {exc}",
                now=now,
                position=None,
                risk_rule=RISK_MANUAL_REQUIRED,
                severity=RiskSeverity.HIGH,
            )
            return
        # INV-F10-09：执行器入口断言，任何非减仓 offset 不得进入。
        if offset == Offset.OPEN:
            await self._finish(
                task,
                [leg],
                TASK_MANUAL_REQUIRED,
                code="INVALID_CLOSE_OFFSET",
                error="执行器只允许 CLOSE/CLOSE_TODAY/CLOSE_YESTERDAY",
                now=now,
                position=None,
                risk_rule=RISK_MANUAL_REQUIRED,
                severity=RiskSeverity.HIGH,
            )
            return

        attempt_no = int(leg.current_attempt_no) + 1
        signal_id = leg_signal_id(task.task_id, leg.leg_no)
        command = OrderCommand(
            instance_id="manual",
            contract=task.contract,
            symbol=task.symbol,
            direction=direction,
            offset=offset,
            quantity=Quantity(lots),
            price_type=price_type,
            limit_price=(Price(task.limit_price) if task.limit_price is not None else None),
            signal_id=signal_id,
            account_id=task.account_id,
            round_id=f"a{attempt_no}",
        )
        # 与 command_reservation_record / adapters.submit 的 order_id 公式一致。
        order_id = f"{command.instance_id}-{command.idempotency_key}"
        attempt = ManualCloseAttempt(
            task_id=task.id,
            leg_id=leg.id,
            attempt_no=attempt_no,
            idempotency_key=command.idempotency_key,
            signal_id=signal_id,
            round_id=f"a{attempt_no}",
            order_id=order_id,
            status="PUBLISHING",
            requested_quantity=lots,
            filled_quantity=ZERO,
        )
        try:
            async with self._db().session() as db_session:
                # 取消任务/租约丢失与提交竞态（复审）：写 attempt/leg/task
                # 前必须原子确认任务仍由当前 runner 持有。条件 UPDATE 失败即
                # 放弃本轮，绝不创建新 attempt 或向柜台报单。
                claimed = await db_session.execute(
                    update(ManualCloseTask)
                    .where(
                        ManualCloseTask.id == task.id,
                        ManualCloseTask.status == TASK_RUNNING,
                        ManualCloseTask.lease_owner == self._lease_owner,
                    )
                    .values(
                        attempt_count=ManualCloseTask.attempt_count + 1,
                        updated_at=now,
                        version=ManualCloseTask.version + 1,
                    )
                )
                if not getattr(claimed, "rowcount", 0):
                    self._logger.info(
                        "人工平仓任务已取消/租约丢失，放弃新 attempt task_id=%s leg=%s",
                        task.task_id,
                        leg.leg_no,
                    )
                    return
                db_session.add(attempt)
                await db_session.flush()
                await db_session.execute(
                    update(ManualCloseLeg)
                    .where(ManualCloseLeg.id == leg.id)
                    .values(
                        current_attempt_no=attempt_no,
                        last_signal_id=signal_id,
                        last_order_id=order_id,
                        status="SUBMITTING",
                        updated_at=now,
                    )
                )
                db_session.add(
                    AuditLog(
                        action="manual_close.task.attempt",
                        actor=self._lease_owner,
                        detail={
                            "task_id": task.task_id,
                            "account_id": task.account_id,
                            "contract": task.contract,
                            "leg_no": leg.leg_no,
                            "attempt_no": attempt_no,
                            "signal_id": signal_id,
                            "round_id": f"a{attempt_no}",
                            "idempotency_key": command.idempotency_key,
                            "order_id": order_id,
                            "planned_quantity": _fmt(leg.planned_quantity),
                            "remaining_quantity": _fmt(lots),
                            "price_type": task.price_type,
                            "tick_ts": tick.ts.isoformat() if tick is not None else None,
                        },
                    )
                )
        except SQLAlchemyError:
            # 未决唯一约束冲突/DB 不可用：不得先下柜台，等下一轮解析。
            self._logger.exception("人工平仓 attempt 落库失败 task_id=%s leg=%s", task.task_id, leg.leg_no)
            await self._defer(
                task,
                [leg],
                kind="WAIT",
                code=ERR_ORDER_UNKNOWN,
                error="attempt 落库失败，未报单",
                now=now,
            )
            return
        task.attempt_count += 1

        leg.current_attempt_no = attempt_no
        leg.last_signal_id = signal_id
        leg.status = "SUBMITTING"
        leg.updated_at = now

        # 出口显式占位（绕过 trade.order 消费循环时唯一约束不会自动生效）。
        try:
            reserved = await claim_order_idempotency(command_reservation_record(command))
        except Exception as exc:  # noqa: BLE001 - DB 不可用必须 fail-closed，不下单
            self._logger.error(
                "人工平仓占位失败（未报单）task_id=%s key=%s: %s",
                task.task_id,
                command.idempotency_key,
                exc,
            )
            try:
                await self._mark_attempt_resolved(
                    attempt,
                    "REJECTED",
                    ZERO,
                    now,
                    error_code=ERR_ORDER_UNKNOWN,
                    error=f"出口占位异常，未报单: {exc}",
                )
            except Exception:
                self._logger.exception("占位异常后 attempt 置终态失败")
            await self._defer(
                task,
                [leg],
                kind="WAIT",
                code=ERR_ORDER_UNKNOWN,
                error="出口占位失败，未报单",
                now=now,
            )
            return
        if not reserved:
            order = await self._order_by_key(command.idempotency_key)
            if (
                order is not None
                and order.status == OrderStatus.PENDING.value
                and (order.order_ref is None and order.reject_reason == RESERVATION_REASON)
            ):
                # 上次占位后未提交柜台（崩溃窗口）：置 REJECTED 后由下一
                # attempt 用新键报价，不重复使用已占位键。
                try:
                    await reject_order_reservation(order_id, "manual close attempt restart")
                except Exception:
                    self._logger.exception("置 REJECTED 失败 order_id=%s", order_id)
                await self._mark_attempt_resolved(
                    attempt,
                    "REJECTED",
                    ZERO,
                    now,
                    error_code=ERR_ORDER_REJECTED,
                    error="占位行未提交柜台",
                )
                await self._defer(
                    task,
                    [leg],
                    kind="RETRYABLE",
                    code=ERR_ORDER_REJECTED,
                    error="占位行未提交柜台，进入下一 attempt",
                    now=now,
                )
                return
            # 同键已有委托（上一轮重投/崩溃）：按订单现状解析，不盲报。
            outcome = await self._resolve_attempt(
                task,
                leg,
                attempt,
                position=None,
                now=now,
            )
            if outcome == "FILLED":
                legs = await self._load_legs(task.id)
                await self._maybe_complete(task, legs, position=None, now=now)
            elif outcome != "SUPERSEDED":
                await self._handle_outcome(task, [leg], leg, outcome, position=None, now=now)
            return

        gateway_session, code, reason = await self._session_for(task)
        if gateway_session is None:
            await reject_order_reservation(order_id, "session unavailable")
            await self._mark_attempt_resolved(
                attempt,
                "REJECTED",
                ZERO,
                now,
                error_code=code,
                error=reason,
            )
            await self._defer(task, [leg], kind="WAIT", code=code, error=reason, now=now)
            return

        filled = ZERO
        execute_error: Exception | None = None
        try:
            result = await gateway_session.executor.execute(command, tick=tick)
            filled = Decimal(str(result.filled))
        except Exception as exc:  # noqa: BLE001 - 提交异常必须分类，不得拖垮网关
            execute_error = exc
            self._logger.warning(
                "人工平仓执行异常 task_id=%s attempt=%s key=%s: %s",
                task.task_id,
                attempt_no,
                command.idempotency_key,
                exc,
            )

        submitted = False
        checker = getattr(gateway_session.executor, "has_submitted", None)
        if callable(checker):
            try:
                submitted = bool(checker(command.idempotency_key))
            except Exception:  # noqa: BLE001 - 判定失败按已提交处理更安全
                submitted = True
        if execute_error is not None and not submitted:
            try:
                await reject_order_reservation(order_id, f"submit failed: {execute_error}")
            except Exception:
                self._logger.exception("占位行置 REJECTED 失败 order_id=%s", order_id)
            await self._mark_attempt_resolved(
                attempt,
                "REJECTED",
                ZERO,
                now,
                error_code=ERR_SUBMIT_FAILED,
                error=str(execute_error),
            )
            await self._defer(
                task,
                [leg],
                kind="RETRYABLE",
                code=ERR_SUBMIT_FAILED,
                error=f"执行器提交异常: {execute_error}",
                now=now,
            )
            return

        if submitted or execute_error is None:
            # 已交给 OrderPort 或执行返回成功：记录提交时刻供恢复审计；
            # 订单是否终态仍以投影为准（_resolve_attempt）。
            async with self._db().session() as db_session:
                await db_session.execute(
                    update(ManualCloseAttempt)
                    .where(ManualCloseAttempt.id == attempt.id)
                    .values(submitted_at=attempt.submitted_at or now)
                )
            attempt.submitted_at = attempt.submitted_at or now

        if execute_error is not None or not await self._wait_ledger(
            command.signal_id or "",
            created_after=attempt.created_at - timedelta(seconds=ATTEMPT_ORDER_TIME_TOLERANCE_SECONDS),
            minimum=filled,
        ):
            # 结果未知/投影未追平：保持未决，不新报、不计失败次数。
            async with self._db().session() as db_session:
                await db_session.execute(
                    update(ManualCloseAttempt)
                    .where(ManualCloseAttempt.id == attempt.id)
                    .values(
                        status="UNKNOWN",
                        error_code=ERR_ORDER_UNKNOWN,
                        error=str(execute_error) if execute_error else None,
                    )
                )
            attempt.status = "UNKNOWN"
            attempt.error_code = ERR_ORDER_UNKNOWN
            attempt.error = str(execute_error) if execute_error else None
            await self._defer(
                task,
                [leg],
                kind="UNKNOWN",
                code=ERR_ORDER_UNKNOWN,
                error=(
                    f"执行结果未知: {execute_error}" if execute_error is not None else "订单/成交投影未追平执行结果"
                ),
                now=now,
            )
            return

        # 以订单投影为准解析本次 attempt（不信任执行器自报成交量）；同时
        # 查一次实时柜台持仓，供终态 result_remaining 使用（WF10-15）。
        position = await self._query_position(gateway_session, task.contract, task.position_direction)
        outcome = await self._resolve_attempt(
            task,
            leg,
            attempt,
            position=position,
            now=now,
        )
        if outcome in ("FILLED", "PARTIAL") and self._on_filled is not None and task.account_id is not None:
            try:
                await self._on_filled(int(task.account_id))
            except Exception:
                self._logger.exception("人工平仓成交后即时快照失败 account_id=%s", task.account_id)
        if outcome == "FILLED":
            legs = await self._load_legs(task.id)
            await self._maybe_complete(task, legs, position=position, now=now)
        elif outcome != "SUPERSEDED":
            await self._handle_outcome(task, [leg], leg, outcome, position=position, now=now)

    async def _wait_ledger(self, signal_id: str, *, created_after: datetime, minimum: Decimal) -> bool:
        """等待订单投影覆盖执行器成交量（最多 LEDGER_WAIT_SECONDS）。"""
        if minimum <= ZERO:
            return True
        deadline = asyncio.get_running_loop().time() + LEDGER_WAIT_SECONDS
        while True:
            async with self._db().session() as session:
                orders = await self._orders_for_signals(
                    session,
                    account_id=None,
                    signal_ids=[signal_id],
                    created_after=created_after,
                )
            total = sum((Decimal(order.filled_quantity) for order in orders), ZERO)
            if total >= minimum:
                return True
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(LEDGER_POLL_SECONDS)

    # ---------------------------------------------------------------- 重叠/让路
