"""F-10 人工平仓任务执行器（执行器）：领取/租约/attempt/重试/恢复。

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
新增 SSE 频道（前端按设计查询终态）。本模块**不调用任何交易所撤单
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

本模块是 ``ManualCloseRunner`` 的 facade：``__init__`` / ``run_once`` /
``_db`` / ``_flat_sweep`` 与组合声明留在此处，租约/成交/规划/attempt/重试/
收尾/审计方法按职责拆到同目录 mixin，行为与事务边界逐字不变。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from ....common.market_data_dto import Tick
from ...infrastructure.persistence.database import Database, database
from ..risk_protection import cancel_flat_armed_protectives
from .manual_close_attempt_read import AttemptReadMixin
from .manual_close_attempt_submit import AttemptSubmitMixin
from .manual_close_claim import ClaimMixin
from .manual_close_events import EventsMixin
from .manual_close_fills import FillsMixin
from .manual_close_finish import FinishMixin
from .manual_close_plan import PlanMixin
from .manual_close_retry import RetryMixin
from .manual_close_runner_types import (
    ATTEMPT_ORDER_TIME_TOLERANCE_SECONDS as ATTEMPT_ORDER_TIME_TOLERANCE_SECONDS,
)
from .manual_close_runner_types import (
    ATTEMPT_UNRESOLVED_STATUSES as ATTEMPT_UNRESOLVED_STATUSES,
)
from .manual_close_runner_types import (
    AUDIT_OWNERSHIP_RELEASED as AUDIT_OWNERSHIP_RELEASED,
)
from .manual_close_runner_types import (
    AUDIT_PROTECTIVE_AUTO_CANCEL as AUDIT_PROTECTIVE_AUTO_CANCEL,
)
from .manual_close_runner_types import (
    AUDIT_THROTTLE_SECONDS as AUDIT_THROTTLE_SECONDS,
)
from .manual_close_runner_types import (
    AUTO_CANCEL_REASON_FLAT as AUTO_CANCEL_REASON_FLAT,
)
from .manual_close_runner_types import (
    AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS as AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS,
)
from .manual_close_runner_types import (
    CANCEL_AUDIT_EXECUTOR as CANCEL_AUDIT_EXECUTOR,
)
from .manual_close_runner_types import (
    CANCEL_AUDIT_REQUEST as CANCEL_AUDIT_REQUEST,
)
from .manual_close_runner_types import (
    CANCEL_SOURCE_EXECUTOR as CANCEL_SOURCE_EXECUTOR,
)
from .manual_close_runner_types import (
    CANCEL_SOURCE_EXTERNAL as CANCEL_SOURCE_EXTERNAL,
)
from .manual_close_runner_types import (
    CANCEL_SOURCE_SYSTEM as CANCEL_SOURCE_SYSTEM,
)
from .manual_close_runner_types import (
    ERR_ACCOUNT_INACTIVE as ERR_ACCOUNT_INACTIVE,
)
from .manual_close_runner_types import (
    ERR_BUCKET_EMPTY as ERR_BUCKET_EMPTY,
)
from .manual_close_runner_types import (
    ERR_DEADLINE as ERR_DEADLINE,
)
from .manual_close_runner_types import (
    ERR_LEDGER_UNVERIFIED as ERR_LEDGER_UNVERIFIED,
)
from .manual_close_runner_types import (
    ERR_ORDER_REJECTED as ERR_ORDER_REJECTED,
)
from .manual_close_runner_types import (
    ERR_ORDER_UNKNOWN as ERR_ORDER_UNKNOWN,
)
from .manual_close_runner_types import (
    ERR_OVERLAP as ERR_OVERLAP,
)
from .manual_close_runner_types import (
    ERR_POSITION_QUERY as ERR_POSITION_QUERY,
)
from .manual_close_runner_types import (
    ERR_RETRY_EXHAUSTED as ERR_RETRY_EXHAUSTED,
)
from .manual_close_runner_types import (
    ERR_SESSION_NOT_READY,
)
from .manual_close_runner_types import (
    ERR_SUBMIT_FAILED as ERR_SUBMIT_FAILED,
)
from .manual_close_runner_types import (
    ERR_SUPERSEDED as ERR_SUPERSEDED,
)
from .manual_close_runner_types import (
    ERR_TICK_UNAVAILABLE as ERR_TICK_UNAVAILABLE,
)
from .manual_close_runner_types import (
    FINAL_ORDER_STATUSES as FINAL_ORDER_STATUSES,
)
from .manual_close_runner_types import (
    LEDGER_POLL_SECONDS as LEDGER_POLL_SECONDS,
)
from .manual_close_runner_types import (
    LEDGER_WAIT_SECONDS as LEDGER_WAIT_SECONDS,
)
from .manual_close_runner_types import (
    OVERLAP_LOG_THROTTLE_SECONDS as OVERLAP_LOG_THROTTLE_SECONDS,
)
from .manual_close_runner_types import (
    OWNERSHIP_RELEASE_REASON_FLAT as OWNERSHIP_RELEASE_REASON_FLAT,
)
from .manual_close_runner_types import (
    PENDING_OPEN_PROBE_LIMIT as PENDING_OPEN_PROBE_LIMIT,
)
from .manual_close_runner_types import (
    RESULT_SOURCE_BROKER as RESULT_SOURCE_BROKER,
)
from .manual_close_runner_types import (
    RESULT_SOURCE_DERIVED as RESULT_SOURCE_DERIVED,
)
from .manual_close_runner_types import (
    RISK_MANUAL_REQUIRED as RISK_MANUAL_REQUIRED,
)
from .manual_close_runner_types import (
    RISK_OVERLAP as RISK_OVERLAP,
)
from .manual_close_runner_types import (
    RISK_PARTIAL as RISK_PARTIAL,
)
from .manual_close_runner_types import (
    RISK_PENDING_OPEN as RISK_PENDING_OPEN,
)
from .manual_close_runner_types import (
    RISK_SNAPSHOT_STALE as RISK_SNAPSHOT_STALE,
)
from .manual_close_runner_types import (
    RISK_SUPERSEDED as RISK_SUPERSEDED,
)
from .manual_close_runner_types import (
    RISK_TIMEOUT as RISK_TIMEOUT,
)
from .manual_close_runner_types import (
    RISK_UNVERIFIED as RISK_UNVERIFIED,
)
from .manual_close_runner_types import (
    TICK_MAX_AGE_SECONDS as TICK_MAX_AGE_SECONDS,
)
from .manual_close_runner_types import (
    CompletionRequiresRealtimePosition as CompletionRequiresRealtimePosition,
)
from .manual_close_runner_types import (
    RealtimePosition as RealtimePosition,
)
from .manual_close_service import leg_signal_id as leg_signal_id

logger = logging.getLogger(__name__)

__all__ = ["ManualCloseRunner", "RealtimePosition"]


class ManualCloseRunner(
    ClaimMixin,
    FillsMixin,
    PlanMixin,
    AttemptReadMixin,
    AttemptSubmitMixin,
    RetryMixin,
    FinishMixin,
    EventsMixin,
):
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
        except Exception as exc:
            self._logger.exception("人工平仓任务推进异常 task_pk=%s: %s", task_pk, exc)
            # 异常保持上抛（不吞），但 deadline 到点后必须转 MANUAL_REQUIRED：
            # `_defer` 把 next_retry_at 截断到 deadline_at，过点后 `_claim`
            # 立即重领，异常路径会热重试且永远走不到 `_advance` 的 deadline 分支。
            try:
                if await self._escalate_deadline(task_pk, self._clock()):
                    return 1
            except Exception:
                self._logger.exception("人工平仓 deadline 兜底失败 task_pk=%s", task_pk)
            try:
                await self._defer_by_pk(
                    task_pk,
                    kind="WAIT",
                    code=ERR_SESSION_NOT_READY,
                    error=f"执行器内部异常: {exc}",
                    now=self._clock(),
                )
            except Exception:
                self._logger.exception("人工平仓任务异常落库失败 task_pk=%s", task_pk)
        return 1

    def _db(self) -> Database:
        """运行时数据库入口：保留主模块全局，测试可 monkeypatch ``database``。"""
        return database

    def _flat_sweep(self) -> Callable[..., Awaitable[Any]]:
        """保护单 flat sweep helper：保留主模块全局，测试可 monkeypatch。"""
        return cancel_flat_armed_protectives
