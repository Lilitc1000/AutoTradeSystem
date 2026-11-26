"""F-10 人工平仓任务执行器（F10-B）：领取/租约/attempt/重试/恢复。

本模块在 ``trade_gateway`` 进程内由独立协程驱动（``_manual_close_loop``），
不经过 ``trade.order`` 消费循环，因此不能阻塞订单消费/对账/保护单。执行器
只减仓，直连 ``session.executor``（保护单先例），但比保护单多三道闸：

1. 任务/leg/attempt 三层状态机 + 任务租约（崩溃后按 ``lease_expires_at``
   恢复，不重复报单）；
2. attempt 未决唯一约束（PUBLISHING/SUBMITTED/UNKNOWN）+ 出口显式
   ``claim_order_idempotency`` 占位，同 attempt 重投不产生第二笔委托；
3. 每次报单前**实时**查询柜台持仓并裁剪请求量；禁止使用创建时的 Redis
   快照或本地 trades（对账失败 B 口径：只减仓 + 实时持仓成功即放行）。

预算（用户裁决）：真实失败（RETRYABLE）最多 5 次；总时限 30 分钟（含
WAIT）；到任一上限转 MANUAL_REQUIRED。任务/attempt/审计/风控都落库；失败
结果只保留 ``contract + remaining`` 供前端 toast，不新增任务 UI API，也不
新增 SSE 频道（前端按 F10-C 设计查询终态）。本模块**不调用任何交易所撤单
接口**；同一 scope 的 ``ARMED`` 保护单仅置 ``CANCELLED``（DB 状态，见
``_cancel_protectives_in_session``），交易所挂单不动。

F-10 P1（ownership 释放）：任务完成（``COMPLETED``）必须以**实时柜台持仓**
确认 flat 为前提；确认 flat 后在同一事务内释放与任务 ``account_id + symbol +
contract + position_direction`` 完全一致、且 ``released_at IS NULL``、
``rolling_plan_id IS NULL``、``reserved_qty=0`` 的活动
``StrategyPositionOwnership``（``remaining_qty/reserved_qty=0``、
``released_at``、``release_reason=FLAT``）并写 ``strategy.ownership.released``
审计，同一事务内把同 scope 的 ``ARMED`` 保护单置 ``CANCELLED`` 并写
``protective.auto_cancel`` 审计（只改 DB 状态、不调交易所撤单；scope 存在
非终态 ``RollPlan`` 或行 ``roll_plan_id`` 非空时跳过）。不跨账号/品种/合约/
方向、不平不释放，无活动行 no-op；换月执行中的 ownership 由
``roll_executor`` 迁移，纯占位行（C5）不得提前释放。绝不能仅凭本地投影/任务
filled 猜测 flat（那会释放真实持仓的归属）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.instrument_registry import get_instrument
from ...common.settings import settings
from ...common.types import ZERO, Price, Quantity
from ..domain.model.instrument import SHFE_LIKE_EXCHANGES
from ..domain.model.order import Direction, Offset, OrderStatus, PriceType
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    ROLL_PLAN_TERMINAL_STATUSES,
    AuditLog,
    ManualCloseAttempt,
    ManualCloseLeg,
    ManualCloseTask,
    Order,
    ProtectiveOrder,
    RiskEvent,
    RollPlan,
    StrategyPositionOwnership,
    TradeAccount,
)
from .dtos import OrderCommand, Tick
from .manual_close_service import (
    ACTIVE_TASK_STATUSES,
    PLAN_PLANNED,
    PLAN_UNPLANNED,
    TASK_COMPLETED,
    TASK_MANUAL_REQUIRED,
    TASK_PENDING,
    TASK_RETRY_WAIT,
    TASK_RUNNING,
    leg_signal_id,
)
from .order_projection import (
    RESERVATION_REASON,
    claim_order_idempotency,
    command_reservation_record,
    reject_order_reservation,
)

logger = logging.getLogger(__name__)

__all__ = ["ManualCloseRunner", "RealtimePosition"]

# attempt 未决状态：与 migration 部分唯一索引严格一致。PARTIAL 是已解析的
# 部分成交态（允许为剩余量创建下一 attempt），不参与“未决”互斥。
ATTEMPT_UNRESOLVED_STATUSES = ("PUBLISHING", "SUBMITTED", "UNKNOWN")
FINAL_ORDER_STATUSES = (
    OrderStatus.FILLED.value,
    OrderStatus.CANCELLED.value,
    OrderStatus.REJECTED.value,
)
RESULT_SOURCE_BROKER = "BROKER_REALTIME"
RESULT_SOURCE_DERIVED = "DERIVED"

# INV-F10-24 撤单来源：零成交 CANCELLED 只有“执行器自身追价撤单”允许重试；
# 用户撤单与外部终端/柜台撤单（不可辨识）一律视为接管、不重报。
CANCEL_SOURCE_SYSTEM = "SYSTEM_USER"
CANCEL_SOURCE_EXECUTOR = "EXECUTOR_CHASE"
CANCEL_SOURCE_EXTERNAL = "EXTERNAL_UNKNOWN"
CANCEL_AUDIT_REQUEST = "order.cancel.request"
CANCEL_AUDIT_EXECUTOR = "order.cancel.executor"

# 行情快照最大年龄（与保护单一致）：MARKET 语义必须拿新鲜 tick 追价，
# 过期行情不报单，按 WAIT 处理。
TICK_MAX_AGE_SECONDS = 120.0
# 执行后等待订单投影追上执行器结果的窗口（秒）；超时保持 UNKNOWN 不新报。
LEDGER_WAIT_SECONDS = 2.0
LEDGER_POLL_SECONDS = 0.2
# 同一任务同一原因的审计/日志限频（设计 §11.3）。
AUDIT_THROTTLE_SECONDS = 30.0
OVERLAP_LOG_THROTTLE_SECONDS = 60.0
# attempt 订单查询的 created_at 容差：attempt 行与占位订单行来自同一 Python
# 时钟，正常情况下 order.created_at >= attempt.created_at；但恢复/事务刷写
# 边界可能相差毫秒，严格等号会漏掉本 attempt 的订单并误判零成交。容差只
# 覆盖时钟/事务边界，不改变跨 attempt 隔离（其他 attempt 主键另行排除）。
ATTEMPT_ORDER_TIME_TOLERANCE_SECONDS = 2.0

# 稳定错误码（落 task.last_error_code / 审计 detail）。
ERR_SESSION_NOT_READY = "SESSION_NOT_READY"
ERR_ACCOUNT_INACTIVE = "ACCOUNT_INACTIVE"
ERR_POSITION_QUERY = "POSITION_QUERY_FAILED"
ERR_TICK_UNAVAILABLE = "TICK_UNAVAILABLE"
ERR_SUBMIT_FAILED = "SUBMIT_FAILED"
ERR_ORDER_REJECTED = "ORDER_REJECTED"
ERR_ORDER_UNKNOWN = "ORDER_UNKNOWN"
ERR_BUCKET_EMPTY = "CLOSE_BUCKET_EMPTY"
ERR_DEADLINE = "DEADLINE_EXCEEDED"
ERR_SUPERSEDED = "SUPERSEDED_BY_EXTERNAL_CANCEL"
ERR_OVERLAP = "POSITION_OVERLAP"
ERR_LEDGER_UNVERIFIED = "LEDGER_UNVERIFIED"
ERR_RETRY_EXHAUSTED = "RETRY_EXHAUSTED"

RISK_MANUAL_REQUIRED = "MANUAL_CLOSE_MANUAL_REQUIRED"
RISK_TIMEOUT = "MANUAL_CLOSE_TIMEOUT"
RISK_PARTIAL = "MANUAL_CLOSE_PARTIAL"
RISK_OVERLAP = "MANUAL_CLOSE_OVERLAP"
RISK_SUPERSEDED = "MANUAL_CLOSE_SUPERSEDED"
RISK_UNVERIFIED = "MANUAL_CLOSE_UNVERIFIED"
RISK_SNAPSHOT_STALE = "MANUAL_CLOSE_SNAPSHOT_STALE"

# F-10 P1：任务完成且实时柜台持仓 flat 时释放 ownership 的审计/原因。
AUDIT_OWNERSHIP_RELEASED = "strategy.ownership.released"
OWNERSHIP_RELEASE_REASON_FLAT = "FLAT"

# F-10 P1：持仓归零后同 scope（账号+合约+方向）ARMED 保护单随完成撤销。
# 只改 DB 状态，不调用交易所撤单（与 auto_cancel_orders=False 语义并行）。
AUDIT_PROTECTIVE_AUTO_CANCEL = "protective.auto_cancel"
AUTO_CANCEL_REASON_FLAT = "MANUAL_CLOSE_FLAT"
AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS = "ROLL_IN_PROGRESS"
AUTO_CANCEL_SKIP_ROLL_ROW = "ROLL_ROW"
# Q2：未成交 OPEN 挂单本批只探测不处置；>0 时记 P1 风险事件。
RISK_PENDING_OPEN = "MANUAL_CLOSE_PENDING_OPEN"
PENDING_OPEN_PROBE_LIMIT = 20


class CompletionRequiresRealtimePosition(RuntimeError):
    """任务完成前拿不到实时柜台持仓（禁止按本地投影猜 flat 后释放 ownership）。"""


@dataclass(frozen=True)
class RealtimePosition:
    """实时柜台持仓（按合约 + 持仓方向汇总今昨仓）。"""

    total: Decimal
    today: Decimal
    yesterday: Decimal


def _fmt(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.normalize(), "f")


def _dec(value: Any) -> Decimal:
    if value in (None, ""):
        return ZERO
    return Decimal(str(value))


def _position_direction(payload: dict[str, Any]) -> str:
    raw = str(payload.get("PosiDirection") or payload.get("Direction") or "2").upper()
    return "SHORT" if raw in {"3", "SHORT", "SELL", "S"} else "LONG"


def _sum_realtime_position(
    rows: list[Any], contract: str, position_direction: str
) -> RealtimePosition:
    today = ZERO
    yesterday = ZERO
    total = ZERO
    for item in rows:
        if not isinstance(item, dict):
            continue
        if str(item.get("InstrumentID", "")) != contract:
            continue
        if _position_direction(item) != position_direction:
            continue
        total += _dec(item.get("Position"))
        today += _dec(item.get("TodayPosition"))
        yesterday += _dec(item.get("YdPosition"))
    return RealtimePosition(total=total, today=today, yesterday=yesterday)


def _backoff(sequence: tuple[int, ...], round_no: int) -> float:
    """退避秒数（±20% 抖动）；round_no 从 1 起。"""
    base = float(sequence[min(max(round_no - 1, 0), len(sequence) - 1)])
    return max(base * random.uniform(0.8, 1.2), 0.5)


class ManualCloseRunner:
    """人工平仓任务执行器（每轮领取并推进一个任务）。

    ``sessions`` 是 trade_gateway 的 ``account_id → GatewaySession`` 映射；
    测试可传同形 fake（只需 ``active`` / ``gateway.ready`` /
    ``gateway.position_snapshot()`` / ``executor.execute()`` /
    ``executor.has_submitted()``）。
    """

    def __init__(
        self,
        sessions: Mapping[int, Any],
        *,
        tick_provider: Callable[[str, int | None], Tick | None],
        lease_owner: str | None = None,
        clock: Callable[[], datetime] | None = None,
        on_filled: Callable[[int], Awaitable[Any]] | None = None,
        logger_: logging.Logger | None = None,
    ) -> None:
        self._sessions = sessions
        self._tick_provider = tick_provider
        self._lease_owner = lease_owner or f"trade-gateway-{os.getpid()}"
        self._clock = clock or (lambda: datetime.now(UTC))
        self._on_filled = on_filled
        self._logger = logger_ or logger
        self._audit_at: dict[tuple[int, str], float] = {}

    # ---------------------------------------------------------------- 入口

    async def run_once(self) -> int:
        """领取并推进一个到期任务；返回本轮领取数（0/1）。"""
        now = self._clock()
        task_pk = await self._claim(now)
        if task_pk is None:
            return 0
        try:
            await self._advance(task_pk, now)
        except Exception as exc:  # noqa: BLE001 - 单任务异常不能拖垮网关
            self._logger.exception("人工平仓任务推进异常 task_pk=%s: %s", task_pk, exc)
            # 异常保持上抛（不吞），但 deadline 到点后必须转 MANUAL_REQUIRED：
            # `_defer` 把 next_retry_at 截断到 deadline_at，过点后 `_claim`
            # 立即重领，异常路径会热重试且永远走不到 `_advance` 的 deadline 分支。
            try:
                if await self._escalate_deadline(task_pk, self._clock()):
                    return 1
            except Exception:  # noqa: BLE001 - 兜底失败仍按原路径 defer
                self._logger.exception("人工平仓 deadline 兜底失败 task_pk=%s", task_pk)
            try:
                await self._defer_by_pk(
                    task_pk,
                    kind="WAIT",
                    code=ERR_SESSION_NOT_READY,
                    error=f"执行器内部异常: {exc}",
                    now=self._clock(),
                )
            except Exception:  # noqa: BLE001 - 数据库不可用时等租约过期
                self._logger.exception("人工平仓任务异常落库失败 task_pk=%s", task_pk)
        return 1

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
            error=(
                f"超过总时限 {settings.manual_close_deadline_minutes} 分钟，"
                "已停止自动重试"
            ),
            now=now,
            position=position,
            risk_rule=RISK_TIMEOUT,
            severity="P1",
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
        async with database.session() as session:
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
        async with database.session() as session:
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
                error=(
                    f"超过总时限 {settings.manual_close_deadline_minutes} 分钟，"
                    "已停止自动重试"
                ),
                now=now,
                position=position,
                risk_rule=RISK_TIMEOUT,
                severity="P1",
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
                    severity="P1",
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
                await self._handle_outcome(
                    task, legs, leg, outcome, position=position, now=now
                )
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
        async with database.session() as session:
            task = (
                await session.execute(
                    select(ManualCloseTask).where(ManualCloseTask.id == task_pk)
                )
            ).scalar_one()
            legs = await self._load_legs_with(session, task_pk)
        return task, legs

    async def _load_legs(self, task_pk: int) -> list[ManualCloseLeg]:
        async with database.session() as session:
            return await self._load_legs_with(session, task_pk)

    @staticmethod
    async def _load_legs_with(session: AsyncSession, task_pk: int) -> list[ManualCloseLeg]:
        return list(
            (
                await session.execute(
                    select(ManualCloseLeg)
                    .where(ManualCloseLeg.task_id == task_pk)
                    .order_by(ManualCloseLeg.leg_no)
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
        async with database.session() as session:
            active = (
                await session.execute(
                    select(TradeAccount.is_active).where(TradeAccount.id == account_id)
                )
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

    async def _query_position(
        self, session: Any, contract: str, position_direction: str
    ) -> RealtimePosition | None:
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
                ts = ts.astimezone().replace(tzinfo=None)
            if abs((datetime.now() - ts).total_seconds()) > TICK_MAX_AGE_SECONDS:
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        return tick

    async def _note_snapshot_checked(self, task_pk: int, now: datetime) -> None:
        async with database.session() as session:
            await session.execute(
                update(ManualCloseTask)
                .where(
                    ManualCloseTask.id == task_pk,
                    ManualCloseTask.status == TASK_RUNNING,
                )
                .values(broker_snapshot_checked_at=now, updated_at=now)
            )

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
        async with database.session() as session:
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
        async with database.session() as session:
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

    async def _refresh_fills(
        self, task: ManualCloseTask, legs: list[ManualCloseLeg], now: datetime
    ) -> bool:
        """按订单投影汇总各 leg 累计成交（含迟到成交）；不超计划。"""
        if not legs:
            return False
        changed = False
        async with database.session() as session:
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
                target = "FILLED" if filled >= leg.planned_quantity else (
                    "PARTIAL" if filled > ZERO else leg.status
                )
                status_change = (
                    previous not in ("FILLED", "CANCELLED", "MANUAL_REQUIRED")
                    and target != previous
                )
                if filled != leg.filled_quantity or status_change:
                    # task/legs 来自已关闭的读取 session（detached）：直接
                    # 修改对象不会被本 session flush，必须显式 UPDATE。
                    values: dict[str, Any] = {
                        "filled_quantity": filled,
                        "updated_at": now,
                    }
                    if status_change:
                        values["status"] = target
                    await session.execute(
                        update(ManualCloseLeg)
                        .where(ManualCloseLeg.id == leg.id)
                        .values(**values)
                    )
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
        planned_done = (
            task.total_planned > ZERO and task.total_filled >= task.total_planned
        )
        broker_empty = position is not None and position.total <= ZERO and not inflight
        if pending and not planned_done and not broker_empty:
            return False
        if position is None:
            # F-10 P1：完成前必须由实时柜台持仓确认 flat；本地投影/任务 filled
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

    def _build_plans(
        self, task: ManualCloseTask, position: RealtimePosition
    ) -> list[tuple[Offset, Decimal]]:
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

    async def _plan(
        self, task: ManualCloseTask, position: RealtimePosition, now: datetime
    ) -> list[ManualCloseLeg]:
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
        async with database.session() as session:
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
            async with database.session() as session:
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
                    await session.execute(
                        select(ManualCloseTask.total_planned).where(
                            ManualCloseTask.id == task.id
                        )
                    )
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

    async def _unresolved_attempt(self, leg: ManualCloseLeg) -> ManualCloseAttempt | None:
        async with database.session() as session:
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
        created_after = attempt.created_at - timedelta(
            seconds=ATTEMPT_ORDER_TIME_TOLERANCE_SECONDS
        )
        async with database.session() as session:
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
        接管。兼容快照对账的 ``order.cancelled_from_broker_snapshot`` 不在
        此查询中，归入外部未知（不可辨识 → 视为接管）。
        """
        order_ids = [order.order_id for order in orders]
        if not order_ids:
            return CANCEL_SOURCE_EXTERNAL
        async with database.session() as session:
            rows = (
                await session.execute(
                    select(AuditLog.detail["order_id"].astext, AuditLog.action).where(
                        AuditLog.action.in_(
                            (CANCEL_AUDIT_REQUEST, CANCEL_AUDIT_EXECUTOR)
                        ),
                        AuditLog.detail["order_id"].astext.in_(order_ids),
                    )
                )
            ).all()
        actions_by_order: dict[str, set[str]] = {order_id: set() for order_id in order_ids}
        for order_id, action in rows:
            actions_by_order.setdefault(str(order_id), set()).add(str(action))
        if any(
            CANCEL_AUDIT_REQUEST in actions for actions in actions_by_order.values()
        ):
            return CANCEL_SOURCE_SYSTEM
        if any(
            CANCEL_AUDIT_EXECUTOR not in actions
            for actions in actions_by_order.values()
        ):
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
        unresolved = [
            order for order in orders if str(order.status) not in FINAL_ORDER_STATUSES
        ]
        if unresolved:
            async with database.session() as session:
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
        cancelled_orders = [
            order
            for order in orders
            if str(order.status) == OrderStatus.CANCELLED.value
        ]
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
                    severity="P2",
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
                error=(
                    f"部分成交 {_fmt(leg.filled_quantity)}/{_fmt(leg.planned_quantity)} 手，"
                    "剩余等待下一 attempt"
                ),
                now=now,
                risk_rule=RISK_PARTIAL,
                severity="P2",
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
        async with database.session() as session:
            attempt_row = (
                await session.execute(
                    select(ManualCloseAttempt)
                    .where(ManualCloseAttempt.id == attempt.id)
                    .with_for_update()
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
                severity="P1",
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
                severity="P1",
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
            limit_price=(
                Price(task.limit_price) if task.limit_price is not None else None
            ),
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
            async with database.session() as db_session:
                # 取消任务/租约丢失与提交竞态（F10-B 复审）：写 attempt/leg/task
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
            self._logger.exception(
                "人工平仓 attempt 落库失败 task_id=%s leg=%s", task.task_id, leg.leg_no
            )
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
            except Exception:  # noqa: BLE001 - DB 仍不可用时由下一轮按未决解析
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
            if order is not None and order.status == OrderStatus.PENDING.value and (
                order.order_ref is None and order.reject_reason == RESERVATION_REASON
            ):
                # 上次占位后未提交柜台（崩溃窗口）：置 REJECTED 后由下一
                # attempt 用新键报价，不重复使用已占位键。
                try:
                    await reject_order_reservation(order_id, "manual close attempt restart")
                except Exception:  # noqa: BLE001 - 对账按占位标记跳过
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
                await self._handle_outcome(
                    task, [leg], leg, outcome, position=None, now=now
                )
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
            except Exception:  # noqa: BLE001 - 对账按占位标记跳过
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
            async with database.session() as db_session:
                await db_session.execute(
                    update(ManualCloseAttempt)
                    .where(ManualCloseAttempt.id == attempt.id)
                    .values(submitted_at=attempt.submitted_at or now)
                )
            attempt.submitted_at = attempt.submitted_at or now

        if execute_error is not None or not await self._wait_ledger(
            command.signal_id or "",
            created_after=attempt.created_at
            - timedelta(seconds=ATTEMPT_ORDER_TIME_TOLERANCE_SECONDS),
            minimum=filled,
        ):
            # 结果未知/投影未追平：保持未决，不新报、不计失败次数。
            async with database.session() as db_session:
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
                    f"执行结果未知: {execute_error}"
                    if execute_error is not None
                    else "订单/成交投影未追平执行结果"
                ),
                now=now,
            )
            return

        # 以订单投影为准解析本次 attempt（不信任执行器自报成交量）；同时
        # 查一次实时柜台持仓，供终态 result_remaining 使用（WF10-15）。
        position = await self._query_position(
            gateway_session, task.contract, task.position_direction
        )
        outcome = await self._resolve_attempt(
            task,
            leg,
            attempt,
            position=position,
            now=now,
        )
        if (
            outcome in ("FILLED", "PARTIAL")
            and self._on_filled is not None
            and task.account_id is not None
        ):
            try:
                await self._on_filled(int(task.account_id))
            except Exception:  # noqa: BLE001 - 快照失败不得影响任务推进
                self._logger.exception(
                    "人工平仓成交后即时快照失败 account_id=%s", task.account_id
                )
        if outcome == "FILLED":
            legs = await self._load_legs(task.id)
            await self._maybe_complete(task, legs, position=position, now=now)
        elif outcome != "SUPERSEDED":
            await self._handle_outcome(
                task, [leg], leg, outcome, position=position, now=now
            )

    async def _order_by_key(self, idempotency_key: str) -> Order | None:
        async with database.session() as session:
            return (
                await session.execute(
                    select(Order).where(Order.idempotency_key == idempotency_key)
                )
            ).scalar_one_or_none()

    async def _wait_ledger(
        self, signal_id: str, *, created_after: datetime, minimum: Decimal
    ) -> bool:
        """等待订单投影覆盖执行器成交量（最多 LEDGER_WAIT_SECONDS）。"""
        if minimum <= ZERO:
            return True
        deadline = asyncio.get_running_loop().time() + LEDGER_WAIT_SECONDS
        while True:
            async with database.session() as session:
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

    async def _overlap(
        self, task: ManualCloseTask, legs: list[ManualCloseLeg], now: datetime
    ) -> bool:
        """保护单执行中/其他减仓委托在途时让路（避免并发超平）。

        只把 TRIGGERED/EXECUTING 保护单视为“正在减仓”；ARMED 仅是待命，
        长期存在时不应让任务永久 WAIT。任务自身的 signal 不参与判断。
        """
        own_signals = {leg_signal_id(task.task_id, leg.leg_no) for leg in legs}
        async with database.session() as session:
            protective = (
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
            ).scalars().first()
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
            inflight = list(
                (
                    await session.execute(select(Order.order_id).where(*conditions))
                ).scalars()
            )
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
            severity="P2",
        )
        return True

    # ---------------------------------------------------------------- 延迟/终态

    async def _defer_by_pk(
        self, task_pk: int, *, kind: str, code: str, error: str, now: datetime
    ) -> None:
        async with database.session() as session:
            task = (
                await session.execute(
                    select(ManualCloseTask).where(ManualCloseTask.id == task_pk)
                )
            ).scalar_one()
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
        severity: str = "P2",
    ) -> None:
        """推迟到下一次重试；WAIT 不计数，RETRYABLE 计数并受 5 次上限。"""
        retry_count = int(task.retryable_failure_count)
        wait_count = int(task.wait_round_count)
        if kind == "RETRYABLE":
            retry_count += 1
            if retry_count >= settings.manual_close_max_retryable_failures:
                # 达到上限不再进入 RETRY_WAIT，但第 N 次失败必须落库：终态
                # UPDATE 若只写终态字段会让计数停在 N-1（第 5 次丢计数）。
                async with database.session() as session:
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
                    error=(
                        f"真实失败达到 {settings.manual_close_max_retryable_failures} 次，"
                        f"最后一次: {error}"
                    ),
                    now=now,
                    position=None,
                    risk_rule=RISK_MANUAL_REQUIRED,
                    severity="P1",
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
        async with database.session() as session:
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
                    update(ManualCloseLeg)
                    .where(ManualCloseLeg.id == current_leg.id)
                    .values(**values)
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
        severity: str = "P1",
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
                raise CompletionRequiresRealtimePosition(
                    f"任务完成缺少实时柜台持仓 task_id={task.task_id}"
                )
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
        async with database.session() as session:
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
            if (
                status == TASK_COMPLETED
                and position is not None
                and position.total <= ZERO
            ):
                # F-10 P1：持仓归零与保护单撤销同一事务（INV-P1-2）。异常上抛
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
            if (
                status == TASK_COMPLETED
                and position is not None
                and position.total <= ZERO
            ):
                # 与任务终态同一事务：任务 COMPLETED 与 ownership 释放/审计
                # 要么一起提交，要么一起回滚（异常上抛由 run_once 转 WAIT）。
                ownership_details = await self._release_ownership_in_session(
                    session, task, now
                )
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
        if (
            status == TASK_COMPLETED
            and position is not None
            and position.total <= ZERO
        ):
            # Q2：同 scope 未成交 OPEN 挂单本批只读探测，不处置。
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
            "protective_auto_cancel_ids": [
                item["protective_id"] for item in protective_cancel_details
            ][:20],
            "protective_auto_cancel_skipped": protective_cancel_skipped,
            "pending_open_orders": pending_open_orders,
        }
        action = (
            "manual_close.task.completed"
            if status == TASK_COMPLETED
            else "manual_close.task.manual_required"
        )
        await self._audit(action, detail)
        await self._audit("manual_close.task.result", detail)
        if pending_open_orders:
            await self._persist_risk(RISK_PENDING_OPEN, detail, severity="P1")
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
                "人工平仓完成释放 ownership task_id=%s account_id=%s symbol=%s "
                "contract=%s direction=%s rows=%s",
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

        匹配条件（缺一不可）：``account_id`` + ``contract`` 字符串完全相等 +
        ``position_direction`` + ``status='ARMED'`` + ``roll_plan_id IS NULL``。
        一条条件 UPDATE 原子生效且自带幂等；``RETURNING`` 只取审计所需列。

        - INV-P1-1：禁止品种级/``symbol`` 级/“合约总持仓为 0”判据；异账号、
          异合约（含月份）、异方向的行不得命中。
        - INV-P1-3：只改 ``status``/``updated_at``，不写 ``error``（前端会按
          ``row.error`` 显示失败红标）、不调交易所撤单。
        - INV-P1-5：scope 存在非终态 ``RollPlan`` 时整体跳过；``roll_plan_id``
          非空的行由条件更新排除并计入 skipped，避免换月新建的保护单被撤。

        返回 ``(逐单审计 detail 列表, skipped 列表)``；0 行时返回空列表（无
        noop 审计，INV-P1-4）。
        """
        if task.account_id is None:
            return [], []
        account_id = int(task.account_id)
        roll_plan_id = (
            await session.execute(
                select(RollPlan.plan_id)
                .where(
                    RollPlan.account_id == account_id,
                    RollPlan.direction == task.position_direction,
                    RollPlan.status.not_in(ROLL_PLAN_TERMINAL_STATUSES),
                    or_(
                        RollPlan.old_contract == task.contract,
                        RollPlan.new_contract == task.contract,
                    ),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if roll_plan_id is not None:
            self._logger.info(
                "人工平仓完成跳过保护单撤销（换月进行中） task_id=%s "
                "account_id=%s contract=%s direction=%s roll_plan_id=%s",
                task.task_id,
                account_id,
                task.contract,
                task.position_direction,
                roll_plan_id,
            )
            return [], [
                {
                    "reason": AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS,
                    "roll_plan_id": str(roll_plan_id),
                }
            ]
        skipped: list[dict[str, Any]] = [
            {
                "protective_id": str(protective_id),
                "reason": AUTO_CANCEL_SKIP_ROLL_ROW,
            }
            for protective_id in (
                await session.execute(
                    select(ProtectiveOrder.protective_id).where(
                        ProtectiveOrder.account_id == account_id,
                        ProtectiveOrder.contract == task.contract,
                        ProtectiveOrder.position_direction == task.position_direction,
                        ProtectiveOrder.status == "ARMED",
                        ProtectiveOrder.roll_plan_id.is_not(None),
                    )
                )
            ).scalars()
        ]
        rows = (
            await session.execute(
                update(ProtectiveOrder)
                .where(
                    ProtectiveOrder.account_id == account_id,
                    ProtectiveOrder.contract == task.contract,
                    ProtectiveOrder.position_direction == task.position_direction,
                    ProtectiveOrder.status == "ARMED",
                    ProtectiveOrder.roll_plan_id.is_(None),
                )
                .values(status="CANCELLED", updated_at=now)
                .returning(
                    ProtectiveOrder.protective_id,
                    ProtectiveOrder.symbol,
                    ProtectiveOrder.oco_group,
                    ProtectiveOrder.roll_plan_id,
                    ProtectiveOrder.instance_id,
                    ProtectiveOrder.kind,
                    ProtectiveOrder.quantity,
                )
            )
        ).all()
        details: list[dict[str, Any]] = [
            {
                "protective_id": str(row.protective_id),
                "account_id": account_id,
                "symbol": row.symbol,
                "contract": task.contract,
                "position_direction": task.position_direction,
                "before_status": "ARMED",
                "after_status": "CANCELLED",
                "reason": AUTO_CANCEL_REASON_FLAT,
                "manual_close_task_id": task.task_id,
                "oco_group": row.oco_group,
                "roll_plan_id": row.roll_plan_id,
                "instance_id": row.instance_id,
                "kind": row.kind,
                "quantity": _fmt(Decimal(row.quantity)),
            }
            for row in rows
        ]
        if details:
            self._logger.info(
                "人工平仓完成撤销保护单 task_id=%s account_id=%s contract=%s "
                "direction=%s cancelled=%s skipped=%s",
                task.task_id,
                account_id,
                task.contract,
                task.position_direction,
                len(details),
                len(skipped),
            )
        return details, skipped

    async def _pending_open_order_ids(self, task: ManualCloseTask) -> list[str]:
        """只读探测同 scope 的未成交开仓委托（Q2：本批不处置，仅留痕）。"""
        if task.account_id is None:
            return []
        open_direction = (
            Direction.LONG.value
            if task.position_direction == "LONG"
            else Direction.SHORT.value
        )
        try:
            async with database.session() as session:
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
        except SQLAlchemyError as exc:  # noqa: BLE001 - 只读观测失败不得阻断完成
            self._logger.warning(
                "人工平仓探测未成交开仓委托失败 task_id=%s: %s", task.task_id, exc
            )
            return []

    def _throttled(self, key: tuple[int, str], now: datetime) -> bool:
        stamp = now.timestamp()
        previous = self._audit_at.get(key)
        if previous is not None and stamp - previous < AUDIT_THROTTLE_SECONDS:
            return False
        self._audit_at[key] = stamp
        return True

    async def _audit(self, action: str, detail: dict[str, Any]) -> None:
        try:
            async with database.session() as session:
                session.add(AuditLog(action=action, actor=self._lease_owner, detail=detail))
                await session.flush()
        except SQLAlchemyError as exc:  # noqa: BLE001 - 审计失败只记录
            self._logger.error("人工平仓审计写入失败 action=%s: %s", action, exc)

    async def _persist_risk(
        self, rule: str, detail: dict[str, Any], *, severity: str
    ) -> None:
        try:
            async with database.session() as session:
                session.add(
                    RiskEvent(
                        rule=rule,
                        severity=severity,
                        instance_id="manual-close",
                        detail=detail,
                    )
                )
                await session.flush()
        except SQLAlchemyError as exc:  # noqa: BLE001 - 风险事件失败只记录
            self._logger.error("人工平仓风险事件写入失败 rule=%s: %s", rule, exc)
