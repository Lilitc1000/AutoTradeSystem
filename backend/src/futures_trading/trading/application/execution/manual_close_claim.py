"""``ManualCloseRunner`` 的租约/领取/任务状态机 mixin（async + DB）。

从 ``manual_close_runner`` 原样搬出方法体：租约领取、恢复审计、推进顺序、
实时持仓查询与行情新鲜度判定不变。``run_once`` 是公开入口与异常兜底伞，
仍留主类。mixin 不定义 ``__init__`` / ``super()``；依赖属性与跨 mixin 方法
在 ``_ClaimBase`` 类级声明。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.order_contract import PriceType
from futures_trading.common.risk_severity import RiskSeverity

from ....common.beijing_time import to_cst
from ....common.market_data_dto import Tick
from ....common.settings import settings
from ....common.types import ZERO
from ...infrastructure.persistence.models import AuditLog, ManualCloseLeg, ManualCloseTask, TradeAccount
from .manual_close_runner_types import (
    ERR_ACCOUNT_INACTIVE,
    ERR_BUCKET_EMPTY,
    ERR_DEADLINE,
    ERR_OVERLAP,
    ERR_POSITION_QUERY,
    ERR_SESSION_NOT_READY,
    ERR_TICK_UNAVAILABLE,
    RISK_MANUAL_REQUIRED,
    RISK_TIMEOUT,
    TICK_MAX_AGE_SECONDS,
    RealtimePosition,
    _ManualCloseRunnerBase,
    _sum_realtime_position,
)
from .manual_close_service import (
    ACTIVE_TASK_STATUSES,
    PLAN_UNPLANNED,
    TASK_MANUAL_REQUIRED,
    TASK_PENDING,
    TASK_RETRY_WAIT,
    TASK_RUNNING,
)


class ClaimMixin(_ManualCloseRunnerBase):
    async def _escalate_deadline(self, task_pk: int, now: datetime) -> bool:
        """异常路径的 deadline 兜底：已到点则转 MANUAL_REQUIRED 并返回 True。

        `_advance` 抛错会跳出其「deadline 到点转人工」分支，而 `_defer` 又把
        ``next_retry_at`` 截断到 ``deadline_at``（过点即被 `_claim` 立即重领）：
        持续抛错就会热重试且永不转 ``MANUAL_REQUIRED``。这里在异常已记录之后
        补一次终态判定，不吞异常、不改 `_defer` 语义；任务已终态或已被其他
        worker 接管时 no-op。与 `_advance` 的 deadline 分支一致：不撤保护单。
        """
        task, legs = await self._load(task_pk)
        if task.status not in ACTIVE_TASK_STATUSES:
            return False
        if task.lease_owner != self._lease_owner:
            return False
        if task.deadline_at is None or now < task.deadline_at:
            return False
        position = await self._safe_position(task)
        await self._finish(
            task,
            legs,
            TASK_MANUAL_REQUIRED,
            code=ERR_DEADLINE,
            error=(f"超过总时限 {settings.manual_close_deadline_minutes} 分钟，已停止自动重试"),
            now=now,
            position=position,
            risk_rule=RISK_TIMEOUT,
            severity=RiskSeverity.HIGH,
        )
        return True

    # ---------------------------------------------------------------- 租约/领取

    async def _claim(self, now: datetime) -> int | None:
        """原子领取到期任务（PENDING/RETRY_WAIT 或租约过期的 RUNNING）。"""
        candidate = or_(
            ManualCloseTask.status.in_((TASK_PENDING, TASK_RETRY_WAIT)),
            and_(
                ManualCloseTask.status == TASK_RUNNING,
                or_(
                    ManualCloseTask.lease_expires_at.is_(None),
                    ManualCloseTask.lease_expires_at < now,
                ),
            ),
        )
        async with self._db().session() as session:
            row = (
                await session.execute(
                    select(ManualCloseTask)
                    .where(
                        candidate,
                        or_(
                            ManualCloseTask.next_retry_at.is_(None),
                            ManualCloseTask.next_retry_at <= now,
                        ),
                    )
                    .order_by(ManualCloseTask.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            recovering = row.status == TASK_RUNNING
            lease_expires = now + timedelta(seconds=settings.manual_close_lease_seconds)
            result = await session.execute(
                update(ManualCloseTask)
                .where(
                    ManualCloseTask.id == row.id,
                    candidate,
                    or_(
                        ManualCloseTask.next_retry_at.is_(None),
                        ManualCloseTask.next_retry_at <= now,
                    ),
                )
                .values(
                    status=TASK_RUNNING,
                    lease_owner=self._lease_owner,
                    lease_expires_at=lease_expires,
                    updated_at=now,
                    version=ManualCloseTask.version + 1,
                )
            )
            if not getattr(result, "rowcount", 0):
                return None
            if recovering:
                # 恢复审计（设计 §10“网关进程崩溃”）；首次领取不刷审计。
                session.add(
                    AuditLog(
                        action="manual_close.task.recovered",
                        actor=self._lease_owner,
                        detail={
                            "task_id": row.task_id,
                            "account_id": row.account_id,
                            "previous_status": row.status,
                            "plan_state": row.plan_state,
                            "attempt_count": row.attempt_count,
                            "lease_owner": self._lease_owner,
                            "lease_expires_at": lease_expires.isoformat(),
                        },
                    )
                )
                await session.flush()
            return int(row.id)

    async def _renew_lease(self, task_pk: int, now: datetime) -> bool:
        """续租并确认任务仍由当前 worker 持有（取消/被抢则停止推进）。"""
        lease_expires = now + timedelta(seconds=settings.manual_close_lease_seconds)
        async with self._db().session() as session:
            result = await session.execute(
                update(ManualCloseTask)
                .where(
                    ManualCloseTask.id == task_pk,
                    ManualCloseTask.status == TASK_RUNNING,
                    ManualCloseTask.lease_owner == self._lease_owner,
                )
                .values(lease_expires_at=lease_expires, updated_at=now)
            )
            return bool(getattr(result, "rowcount", 0))

    # ---------------------------------------------------------------- 推进

    async def _advance(self, task_pk: int, now: datetime) -> None:
        task, legs = await self._load(task_pk)
        if task.status != TASK_RUNNING:
            return
        if task.lease_owner != self._lease_owner:
            return

        # 迟到成交/投影可能已经完成任务；先汇总，再判断截止时间。
        await self._refresh_fills(task, legs, now)
        if await self._maybe_complete(task, legs, position=None, now=now):
            return
        if task.deadline_at is not None and now >= task.deadline_at:
            position = await self._safe_position(task)
            await self._finish(
                task,
                legs,
                TASK_MANUAL_REQUIRED,
                code=ERR_DEADLINE,
                error=(f"超过总时限 {settings.manual_close_deadline_minutes} 分钟，已停止自动重试"),
                now=now,
                position=position,
                risk_rule=RISK_TIMEOUT,
                severity=RiskSeverity.HIGH,
            )
            return

        session, wait_code, wait_reason = await self._session_for(task)
        if session is None:
            if wait_code == ERR_ACCOUNT_INACTIVE:
                await self._finish(
                    task,
                    legs,
                    TASK_MANUAL_REQUIRED,
                    code=wait_code,
                    error=wait_reason,
                    now=now,
                    position=None,
                    risk_rule=RISK_MANUAL_REQUIRED,
                    severity=RiskSeverity.HIGH,
                )
            else:
                await self._defer(task, legs, kind="WAIT", code=wait_code, error=wait_reason, now=now)
            return

        if not await self._renew_lease(task_pk, now):
            return

        position = await self._query_position(session, task.contract, task.position_direction)
        if position is None:
            await self._defer(
                task,
                legs,
                kind="WAIT",
                code=ERR_POSITION_QUERY,
                error="实时柜台持仓查询失败，未使用旧快照",
                now=now,
            )
            return
        await self._note_snapshot_checked(task_pk, now)

        if await self._maybe_complete(task, legs, position=position, now=now):
            return

        if task.plan_state == PLAN_UNPLANNED:
            legs = await self._plan(task, position, now)
            if not legs:
                return

        if await self._overlap(task, legs, now):
            await self._defer(
                task,
                legs,
                kind="WAIT",
                code=ERR_OVERLAP,
                error="保护单/其他减仓委托正在执行，等待其结束",
                now=now,
            )
            return

        leg = self._current_leg(legs)
        if leg is None:
            await self._maybe_complete(task, legs, position=position, now=now)
            return

        # 1) 先解析未决 attempt（重启/上一轮执行异常/在途订单）。
        unresolved = await self._unresolved_attempt(leg)
        if unresolved is not None:
            outcome = await self._resolve_attempt(
                task,
                leg,
                unresolved,
                position=position,
                now=now,
            )
            if outcome == "FILLED":
                legs = await self._load_legs(task.id)
                await self._maybe_complete(task, legs, position=position, now=now)
            elif outcome != "SUPERSEDED":
                await self._handle_outcome(task, legs, leg, outcome, position=position, now=now)
            return

        # 2) 裁剪本次计划量（不改桶：显式桶不足只裁剪，不擅自换桶）。
        lots = await self._trim_leg(task, leg, position, now)
        if lots is None:
            return
        if lots <= ZERO:
            # 该 leg 对应桶当前无可平量：显式桶不足不擅自换桶（设计 §5.3），
            # 通用 CLOSE 在总仓仍非 0 但对应桶为 0 时同理。等待不消耗真实
            # 失败次数，由 30 分钟总时限兜底转人工；下一轮重新查询柜台。
            await self._defer(
                task,
                legs,
                kind="WAIT",
                code=ERR_BUCKET_EMPTY,
                error=f"{leg.offset} 柜台可平量为 0，等待持仓恢复",
                now=now,
            )
            return

        # 3) MARKET 语义必须有新鲜行情；LIMIT 原价提交不依赖行情。
        tick = None
        if task.price_type == PriceType.MARKET.value:
            tick = self._fresh_tick(task.contract, task.account_id)
            if tick is None:
                await self._defer(
                    task,
                    legs,
                    kind="WAIT",
                    code=ERR_TICK_UNAVAILABLE,
                    error="MARKET 追价缺少新鲜行情，未报单",
                    now=now,
                )
                return

        await self._submit_attempt(task, leg, lots, tick=tick, now=now)

    # ---------------------------------------------------------------- 读取

    async def _load(self, task_pk: int) -> tuple[ManualCloseTask, list[ManualCloseLeg]]:
        async with self._db().session() as session:
            task = (await session.execute(select(ManualCloseTask).where(ManualCloseTask.id == task_pk))).scalar_one()
            legs = await self._load_legs_with(session, task_pk)
        return task, legs

    async def _load_legs(self, task_pk: int) -> list[ManualCloseLeg]:
        async with self._db().session() as session:
            return await self._load_legs_with(session, task_pk)

    @staticmethod
    async def _load_legs_with(session: AsyncSession, task_pk: int) -> list[ManualCloseLeg]:
        return list(
            (
                await session.execute(
                    select(ManualCloseLeg).where(ManualCloseLeg.task_id == task_pk).order_by(ManualCloseLeg.leg_no)
                )
            ).scalars()
        )

    @staticmethod
    def _current_leg(legs: list[ManualCloseLeg]) -> ManualCloseLeg | None:
        for leg in sorted(legs, key=lambda item: item.leg_no):
            if leg.status not in ("FILLED", "CANCELLED", "MANUAL_REQUIRED"):
                return leg
        return None

    async def _account_active(self, account_id: int) -> bool:
        async with self._db().session() as session:
            active = (
                await session.execute(select(TradeAccount.is_active).where(TradeAccount.id == account_id))
            ).scalar_one_or_none()
        return bool(active)

    async def _session_for(self, task: ManualCloseTask) -> tuple[Any | None, str, str]:
        """执行器门控：账号仍激活、会话 active、gateway.ready。

        F-10 B 口径**不要求** ``reconciled``/``resync_complete``（设计 §9.2），
        但只减仓、实时持仓查询成功、offset 合法是硬前提（见 _submit_attempt）。
        """
        if task.account_id is None:
            return None, ERR_ACCOUNT_INACTIVE, "任务缺少账号，无法执行"
        session = self._sessions.get(int(task.account_id))
        if session is None:
            if not await self._account_active(int(task.account_id)):
                return None, ERR_ACCOUNT_INACTIVE, "交易账号已停用或删除"
            return None, ERR_SESSION_NOT_READY, "交易账号会话未连接，等待网关就绪"
        if not bool(getattr(session, "active", False)):
            return None, ERR_ACCOUNT_INACTIVE, "交易账号已停用"
        if not bool(getattr(getattr(session, "gateway", None), "ready", False)):
            return None, ERR_SESSION_NOT_READY, "交易会话未就绪，等待重连"
        return session, "", ""

    async def _query_position(self, session: Any, contract: str, position_direction: str) -> RealtimePosition | None:
        """实时柜台持仓查询（失败返回 None，禁止回退 Redis/本地 trades）。"""
        try:
            rows = await asyncio.to_thread(session.gateway.position_snapshot)
        except Exception as exc:  # noqa: BLE001 - 查询失败按 WAIT，不得用旧快照
            self._logger.warning("人工平仓实时持仓查询失败 contract=%s: %s", contract, exc)
            return None
        return _sum_realtime_position(list(rows or []), contract, position_direction)

    async def _safe_position(self, task: ManualCloseTask) -> RealtimePosition | None:
        session, _code, _reason = await self._session_for(task)
        if session is None:
            return None
        return await self._query_position(session, task.contract, task.position_direction)

    def _fresh_tick(self, contract: str, account_id: int | None = None) -> Tick | None:
        try:
            tick = self._tick_provider(contract, account_id)
        except Exception:  # noqa: BLE001 - 行情异常不得报单
            return None
        if tick is None:
            return None
        try:
            ts = tick.ts
            if ts.tzinfo is not None:
                ts = to_cst(ts).replace(tzinfo=None)
            if abs((datetime.now() - ts).total_seconds()) > TICK_MAX_AGE_SECONDS:
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        return tick

    async def _note_snapshot_checked(self, task_pk: int, now: datetime) -> None:
        async with self._db().session() as session:
            await session.execute(
                update(ManualCloseTask)
                .where(
                    ManualCloseTask.id == task_pk,
                    ManualCloseTask.status == TASK_RUNNING,
                )
                .values(broker_snapshot_checked_at=now, updated_at=now)
            )
