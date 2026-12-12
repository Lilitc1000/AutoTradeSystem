"""``ManualCloseRunner`` 的完成收尾 mixin（async + DB）。

从 ``manual_close_runner`` 原样搬出方法体：任务终态、ownership 释放与保护单
撤销**同一事务**（INV-P1-2/3）、未成交 OPEN 只读探测语义不变。``_finish``
内事务开合位置与调用顺序逐字保留。mixin 不定义 ``__init__`` / ``super()``；
依赖属性与跨 mixin 方法在 ``_ManualCloseRunnerBase`` 类级声明。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.order_contract import Direction, Offset
from futures_trading.common.risk_severity import RiskSeverity

from ....common.types import ZERO
from ...domain.model.order import OrderStatus
from ...infrastructure.persistence.models import (
    AuditLog,
    ManualCloseLeg,
    ManualCloseTask,
    Order,
    StrategyPositionOwnership,
)
from .manual_close_runner_types import (
    AUDIT_OWNERSHIP_RELEASED,
    AUDIT_PROTECTIVE_AUTO_CANCEL,
    AUTO_CANCEL_REASON_FLAT,
    AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS,
    OWNERSHIP_RELEASE_REASON_FLAT,
    PENDING_OPEN_PROBE_LIMIT,
    RESULT_SOURCE_BROKER,
    RESULT_SOURCE_DERIVED,
    RISK_PENDING_OPEN,
    CompletionRequiresRealtimePosition,
    RealtimePosition,
    _fmt,
    _ManualCloseRunnerBase,
)
from .manual_close_service import ACTIVE_TASK_STATUSES, TASK_COMPLETED, TASK_MANUAL_REQUIRED


class FinishMixin(_ManualCloseRunnerBase):
    async def _finish(
        self,
        task: ManualCloseTask,
        legs: list[ManualCloseLeg],
        status: str,
        *,
        code: str,
        error: str | None,
        now: datetime,
        position: RealtimePosition | None,
        risk_rule: str | None = None,
        severity: RiskSeverity = RiskSeverity.HIGH,
    ) -> None:
        """任务终态：写 result_remaining/source、审计、风险事件。

        ``COMPLETED`` 必须以实时柜台持仓确认：仅当 ``position.total <= 0`` 时
        才在同一事务内撤销同 ``account_id+contract+position_direction`` 的
        ``ARMED`` 保护单并释放匹配的活动 ownership；拿不到实时持仓则
        抛 ``CompletionRequiresRealtimePosition``，让任务保持 RUNNING 等下一轮
        重试（不出现“已 COMPLETED 但 ownership 未释放且无错误”）。

        保护单撤销只改 ``status/updated_at``（不写 ``error``、不调交易所撤单）；
        ``auto_cancel_orders=False`` 仍表示“交易所挂单未撤”，两者语义独立。
        """
        if status == TASK_COMPLETED and position is None:
            position = await self._safe_position(task)
            if position is None:
                raise CompletionRequiresRealtimePosition(f"任务完成缺少实时柜台持仓 task_id={task.task_id}")
        if position is not None:
            remaining = position.total
            source = RESULT_SOURCE_BROKER
        else:
            remaining = max(Decimal(task.requested_quantity) - Decimal(task.total_filled), ZERO)
            source = RESULT_SOURCE_DERIVED
        inflight = await self._inflight_ids(task, legs)
        ownership_details: list[dict[str, Any]] = []
        protective_cancel_details: list[dict[str, Any]] = []
        protective_cancel_skipped: list[dict[str, Any]] = []
        async with self._db().session() as session:
            result = await session.execute(
                update(ManualCloseTask)
                .where(
                    ManualCloseTask.id == task.id,
                    ManualCloseTask.status.in_(ACTIVE_TASK_STATUSES),
                )
                .values(
                    status=status,
                    result_remaining=remaining,
                    result_remaining_source=source,
                    last_error_code=code,
                    last_error=(error[:2000] if error else None),
                    # 终态同样回写预算计数：_defer 达上限前已在内存累加，
                    # 这里确保第 N 次失败（含 RETRY_EXHAUSTED）落库。
                    retryable_failure_count=task.retryable_failure_count,
                    wait_round_count=task.wait_round_count,
                    next_retry_at=None,
                    lease_owner=None,
                    lease_expires_at=None,
                    completed_at=now if status == TASK_COMPLETED else None,
                    cancelled_at=None,
                    updated_at=now,
                    version=ManualCloseTask.version + 1,
                )
            )
            if not getattr(result, "rowcount", 0):
                return
            if status == TASK_COMPLETED and position is not None and position.total <= ZERO:
                # 持仓归零与保护单撤销同一事务（INV-P1-2）。异常上抛
                # 由 run_once 转 WAIT，任务保持 RUNNING 下轮重试，不出现
                # “COMPLETED + ARMED 残留”。
                (
                    protective_cancel_details,
                    protective_cancel_skipped,
                ) = await self._cancel_protectives_in_session(session, task, now)
                for protective_detail in protective_cancel_details:
                    session.add(
                        AuditLog(
                            action=AUDIT_PROTECTIVE_AUTO_CANCEL,
                            actor=task.actor,
                            detail=protective_detail,
                        )
                    )
            if status == TASK_MANUAL_REQUIRED:
                await session.execute(
                    update(ManualCloseLeg)
                    .where(
                        ManualCloseLeg.task_id == task.id,
                        ManualCloseLeg.status.in_(
                            ("PLANNED", "READY", "SUBMITTING", "ACTIVE", "PARTIAL", "RETRY_WAIT")
                        ),
                    )
                    .values(
                        status="MANUAL_REQUIRED",
                        next_retry_at=None,
                        last_error_code=code,
                        last_error=(error[:2000] if error else None),
                        updated_at=now,
                    )
                )
            if status == TASK_COMPLETED and position is not None and position.total <= ZERO:
                # 与任务终态同一事务：任务 COMPLETED 与 ownership 释放/审计
                # 要么一起提交，要么一起回滚（异常上抛由 run_once 转 WAIT）。
                ownership_details = await self._release_ownership_in_session(session, task, now)
                for detail in ownership_details:
                    session.add(
                        AuditLog(
                            action=AUDIT_OWNERSHIP_RELEASED,
                            actor=task.actor,
                            detail=detail,
                        )
                    )
            await session.flush()
        task.status = status
        task.result_remaining = remaining
        task.result_remaining_source = source
        task.last_error_code = code
        task.last_error = error
        task.next_retry_at = None
        task.lease_owner = None
        task.lease_expires_at = None
        if status == TASK_COMPLETED:
            task.completed_at = now

        pending_open_orders: list[str] = []
        if status == TASK_COMPLETED and position is not None and position.total <= ZERO:
            # Q2：同 scope 未成交 OPEN 挂单此处只读探测，不处置。
            pending_open_orders = await self._pending_open_order_ids(task)

        detail = {
            "task_id": task.task_id,
            "account_id": task.account_id,
            "owner_id": task.owner_id,
            "actor": task.actor,
            "contract": task.contract,
            "terminal_status": status,
            "code": code,
            "error": error,
            "requested_quantity": _fmt(task.requested_quantity),
            "total_planned": _fmt(task.total_planned),
            "total_filled": _fmt(task.total_filled),
            "retryable_failure_count": task.retryable_failure_count,
            "wait_round_count": task.wait_round_count,
            "remaining": _fmt(remaining),
            "remaining_source": source,
            "inflight_order_ids": inflight[:20],
            "auto_cancel_orders": False,
            "protective_auto_cancel_count": len(protective_cancel_details),
            "protective_auto_cancel_ids": [item["protective_id"] for item in protective_cancel_details][:20],
            "protective_auto_cancel_skipped": protective_cancel_skipped,
            "pending_open_orders": pending_open_orders,
        }
        action = "manual_close.task.completed" if status == TASK_COMPLETED else "manual_close.task.manual_required"
        await self._audit(action, detail)
        await self._audit("manual_close.task.result", detail)
        if pending_open_orders:
            await self._persist_risk(RISK_PENDING_OPEN, detail, severity=RiskSeverity.HIGH)
        if risk_rule is not None:
            await self._persist_risk(risk_rule, detail, severity=severity)
        self._logger.info(
            "人工平仓任务终态 task_id=%s status=%s code=%s filled=%s remaining=%s/%s",
            task.task_id,
            status,
            code,
            _fmt(task.total_filled),
            _fmt(remaining),
            source,
        )

    # ---------------------------------------------------------------- 审计/风控

    async def _release_ownership_in_session(
        self,
        session: AsyncSession,
        task: ManualCloseTask,
        now: datetime,
    ) -> list[dict[str, Any]]:
        """释放与任务完全匹配的活动 ownership（调用方负责提交事务）。

        匹配条件（缺一不可）：``account_id`` + ``symbol`` + ``contract`` +
        ``direction`` = 任务 ``position_direction``，且 ``released_at IS NULL``、
        ``rolling_plan_id IS NULL``、``reserved_qty=0``。

        - S-1：只按 ``account_id+symbol`` 释放会误平同品种另一合约/反方向持仓的
          归属，因此必须同时匹配 ``contract`` 与 ``direction``；
        - S-2：``rolling_plan_id`` 非空表示换月执行中，ownership 由
          ``roll_executor._migrate_ownership`` 迁移，此处按 ``FLAT`` 释放会让
          新合约失去归属；
        - C5：``reserved_qty>0`` 是发单前纯占位行，柜台尚不可见，不释放。

        ``SELECT ... FOR UPDATE`` 锁住命中行，避免与换月/策略占位并发读改写或
        重复审计；无活动行返回空列表（no-op）。返回每条释放行的审计 detail，
        供调用方把 ``AuditLog`` 写入同一事务。
        """
        if task.account_id is None:
            return []
        rows = list(
            (
                await session.execute(
                    select(StrategyPositionOwnership)
                    .where(
                        StrategyPositionOwnership.account_id == int(task.account_id),
                        StrategyPositionOwnership.symbol == task.symbol,
                        StrategyPositionOwnership.contract == task.contract,
                        StrategyPositionOwnership.direction == task.position_direction,
                        StrategyPositionOwnership.released_at.is_(None),
                        StrategyPositionOwnership.rolling_plan_id.is_(None),
                        StrategyPositionOwnership.reserved_qty == ZERO,
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        details: list[dict[str, Any]] = []
        for row in rows:
            old_remaining = Decimal(row.remaining_qty)
            old_reserved = Decimal(row.reserved_qty)
            row.remaining_qty = ZERO
            row.reserved_qty = ZERO
            row.released_at = now
            row.release_reason = OWNERSHIP_RELEASE_REASON_FLAT
            row.updated_at = now
            details.append(
                {
                    "task_id": task.task_id,
                    "account_id": task.account_id,
                    "symbol": task.symbol,
                    "contract": row.contract,
                    "direction": row.direction,
                    "task_contract": task.contract,
                    "task_position_direction": task.position_direction,
                    "instance_id": row.instance_id,
                    "old_remaining": _fmt(old_remaining),
                    "old_reserved": _fmt(old_reserved),
                    "reason": OWNERSHIP_RELEASE_REASON_FLAT,
                }
            )
        if details:
            self._logger.info(
                "人工平仓完成释放 ownership task_id=%s account_id=%s symbol=%s contract=%s direction=%s rows=%s",
                task.task_id,
                task.account_id,
                task.symbol,
                task.contract,
                task.position_direction,
                len(details),
            )
        return details

    async def _cancel_protectives_in_session(
        self,
        session: AsyncSession,
        task: ManualCloseTask,
        now: datetime,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """撤销与任务同 scope 的 ARMED 保护单（调用方负责提交事务）。

        实现与柜台 flat sweep 共用
        ``risk_protection.cancel_flat_armed_protectives``，仅通过参数
        保留既有边界：

        - ``target_scopes`` 限定 ``task.contract + task.position_direction``，
          不跨账号/品种/合约/方向；``active_scopes=()`` 因为调用方已用实时
          柜台持仓确认归零，只按 task scope 收敛，不把其它 scope 当 flat。
        - ``reason=MANUAL_CLOSE_FLAT``、``min_age_seconds=0``（立即撤销）、
          ``skip_all_roll_rows=True``（任何非空 ``roll_plan_id`` 行跳过），
          scope 命中非终态 ``RollPlan`` 时整体跳过（优先级与旧实现一致）。
        - ``write_audit=False``：逐单 ``AuditLog`` 仍由 ``_finish`` 同事务统一
          写（``actor=task.actor``），``audit_extra`` 带 ``manual_close_task_id``；
          ``source=None`` 保证审计 detail 不新增 source/snapshot_at 字段。
        - INV-P1-3：只改 ``status``/``updated_at``，不写 ``error``、不调交易所
          撤单；0 行时返回空列表（INV-P1-4）。

        返回 ``(逐单审计 detail 列表, skipped 列表)``；skipped 形状保持旧契约：
        非终态计划命中为 ``{"reason": "ROLL_IN_PROGRESS", "roll_plan_id": ...}``
        去重一条，``roll_plan_id`` 非空行为 ``{"protective_id": ..., "reason":
        "ROLL_ROW"}``。
        """
        if task.account_id is None:
            return [], []
        result = await self._flat_sweep()(
            session,
            account_id=int(task.account_id),
            active_scopes=(),
            target_scopes=((task.contract, task.position_direction),),
            source=None,
            now=now,
            reason=AUTO_CANCEL_REASON_FLAT,
            min_age_seconds=0.0,
            skip_all_roll_rows=True,
            write_audit=False,
            audit_extra={"manual_close_task_id": task.task_id},
        )
        details = result["cancelled"]
        # 旧契约 detail 的 contract/direction 取 task 值（条件匹配等价）；
        # scope 比较已由 helper 做 contract_key 归一，这里只归一展示字段。
        for item in details:
            item["contract"] = task.contract
            item["position_direction"] = task.position_direction
        skipped: list[dict[str, Any]] = []
        for item in result["skipped"]:
            if item["reason"] == AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS:
                normalized = {
                    "reason": item["reason"],
                    "roll_plan_id": item["roll_plan_id"],
                }
                if normalized not in skipped:
                    skipped.append(normalized)
            else:
                skipped.append(
                    {
                        "protective_id": item["protective_id"],
                        "reason": item["reason"],
                    }
                )
        if details:
            self._logger.info(
                "人工平仓完成撤销保护单 task_id=%s account_id=%s contract=%s direction=%s cancelled=%s skipped=%s",
                task.task_id,
                task.account_id,
                task.contract,
                task.position_direction,
                len(details),
                len(skipped),
            )
        return details, skipped

    async def _pending_open_order_ids(self, task: ManualCloseTask) -> list[str]:
        """只读探测同 scope 的未成交开仓委托（Q2：此处不处置，仅留痕）。"""
        if task.account_id is None:
            return []
        open_direction = Direction.LONG.value if task.position_direction == "LONG" else Direction.SHORT.value
        try:
            async with self._db().session() as session:
                rows = (
                    await session.execute(
                        select(Order.order_id)
                        .where(
                            Order.account_id == int(task.account_id),
                            Order.contract == task.contract,
                            Order.direction == open_direction,
                            Order.offset == Offset.OPEN.value,
                            Order.status.in_(
                                (
                                    OrderStatus.PENDING.value,
                                    OrderStatus.SUBMITTED.value,
                                    OrderStatus.PARTIAL.value,
                                )
                            ),
                        )
                        .order_by(Order.id)
                        .limit(PENDING_OPEN_PROBE_LIMIT)
                    )
                ).scalars()
                return [str(order_id) for order_id in rows]
        except SQLAlchemyError as exc:
            self._logger.warning("人工平仓探测未成交开仓委托失败 task_id=%s: %s", task.task_id, exc)
            return []
