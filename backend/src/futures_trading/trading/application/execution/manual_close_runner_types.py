"""``ManualCloseRunner`` 的共享类型、模块级常量与纯函数 helper。

从 ``manual_close_runner`` 原样搬出，类/常量/函数定义不改；主模块、mixin
与测试统一从这里导入，避免把类型与常量留在运行时的 facade 模块。
``RealtimePosition`` 是 ``execution`` 包根与 lazy 表的公开名，权威定义在此。
"""

from __future__ import annotations

import logging
import random
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ....common.market_data_dto import Tick
from ....common.order_contract import Offset
from ....common.risk_severity import RiskSeverity
from ....common.types import ZERO
from ...domain.model.order import OrderStatus
from ...infrastructure.persistence.database import Database
from ...infrastructure.persistence.models import ManualCloseAttempt, ManualCloseLeg, ManualCloseTask, Order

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

# 任务完成且实时柜台持仓 flat 时释放 ownership 的审计/原因。
AUDIT_OWNERSHIP_RELEASED = "strategy.ownership.released"
OWNERSHIP_RELEASE_REASON_FLAT = "FLAT"

# 持仓归零后同 scope（账号+合约+方向）ARMED 保护单随完成撤销。
# 只改 DB 状态，不调用交易所撤单（与 auto_cancel_orders=False 语义并行）。
AUDIT_PROTECTIVE_AUTO_CANCEL = "protective.auto_cancel"
AUTO_CANCEL_REASON_FLAT = "MANUAL_CLOSE_FLAT"
AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS = "ROLL_IN_PROGRESS"
# 未成交 OPEN 挂单此处只探测不处置；>0 时记高风险事件。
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


def _sum_realtime_position(rows: list[Any], contract: str, position_direction: str) -> RealtimePosition:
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


class _ManualCloseRunnerBase:
    """``ManualCloseRunner`` 各 mixin 的类级依赖声明（仅签名，无实现）。

    多继承下同名成员若一处用 ``Callable`` 属性、另一处用方法，mypy 会判
    基类定义不一致；因此跨 mixin 方法统一用与实现一致的 stub 方法声明，
    属性亦集中在此。mixin 不定义 ``__init__`` / ``super()``。
    """

    _sessions: Mapping[int, Any]
    _tick_provider: Callable[[str, int | None], Tick | None]
    _lease_owner: str
    _clock: Callable[[], datetime]
    _on_filled: Callable[[int], Awaitable[Any]] | None
    _logger: logging.Logger
    _audit_at: dict[tuple[int, str], float]

    def _db(self) -> Database:
        raise NotImplementedError

    def _flat_sweep(self) -> Callable[..., Awaitable[Any]]:
        raise NotImplementedError

    async def _escalate_deadline(self, task_pk: int, now: datetime) -> bool:
        raise NotImplementedError

    async def _claim(self, now: datetime) -> int | None:
        raise NotImplementedError

    async def _renew_lease(self, task_pk: int, now: datetime) -> bool:
        raise NotImplementedError

    async def _advance(self, task_pk: int, now: datetime) -> None:
        raise NotImplementedError

    async def _load(self, task_pk: int) -> tuple[ManualCloseTask, list[ManualCloseLeg]]:
        raise NotImplementedError

    async def _load_legs(self, task_pk: int) -> list[ManualCloseLeg]:
        raise NotImplementedError

    @staticmethod
    async def _load_legs_with(session: AsyncSession, task_pk: int) -> list[ManualCloseLeg]:
        raise NotImplementedError

    @staticmethod
    def _current_leg(legs: list[ManualCloseLeg]) -> ManualCloseLeg | None:
        raise NotImplementedError

    async def _account_active(self, account_id: int) -> bool:
        raise NotImplementedError

    async def _session_for(self, task: ManualCloseTask) -> tuple[Any | None, str, str]:
        raise NotImplementedError

    async def _query_position(self, session: Any, contract: str, position_direction: str) -> RealtimePosition | None:
        raise NotImplementedError

    async def _safe_position(self, task: ManualCloseTask) -> RealtimePosition | None:
        raise NotImplementedError

    def _fresh_tick(self, contract: str, account_id: int | None = None) -> Tick | None:
        raise NotImplementedError

    async def _note_snapshot_checked(self, task_pk: int, now: datetime) -> None:
        raise NotImplementedError

    @staticmethod
    async def _orders_for_signals(
        session: AsyncSession,
        *,
        account_id: int | None,
        signal_ids: list[str],
        created_after: datetime | None = None,
    ) -> list[Order]:
        raise NotImplementedError

    async def _signal_orders(self, task: ManualCloseTask, signal_id: str) -> list[Order]:
        raise NotImplementedError

    async def _inflight_ids(self, task: ManualCloseTask, legs: list[ManualCloseLeg]) -> list[str]:
        raise NotImplementedError

    async def _refresh_fills(self, task: ManualCloseTask, legs: list[ManualCloseLeg], now: datetime) -> bool:
        raise NotImplementedError

    async def _maybe_complete(
        self,
        task: ManualCloseTask,
        legs: list[ManualCloseLeg],
        *,
        position: RealtimePosition | None,
        now: datetime,
    ) -> bool:
        raise NotImplementedError

    def _build_plans(self, task: ManualCloseTask, position: RealtimePosition) -> list[tuple[Offset, Decimal]]:
        raise NotImplementedError

    async def _plan(self, task: ManualCloseTask, position: RealtimePosition, now: datetime) -> list[ManualCloseLeg]:
        raise NotImplementedError

    async def _trim_leg(
        self, task: ManualCloseTask, leg: ManualCloseLeg, position: RealtimePosition, now: datetime
    ) -> Decimal | None:
        raise NotImplementedError

    async def _unresolved_attempt(self, leg: ManualCloseLeg) -> ManualCloseAttempt | None:
        raise NotImplementedError

    async def _attempt_orders(self, attempt: ManualCloseAttempt) -> list[Order]:
        raise NotImplementedError

    async def _cancel_source(self, orders: list[Order]) -> str:
        raise NotImplementedError

    async def _resolve_attempt(
        self,
        task: ManualCloseTask,
        leg: ManualCloseLeg,
        attempt: ManualCloseAttempt,
        *,
        position: RealtimePosition | None,
        now: datetime,
    ) -> str:
        raise NotImplementedError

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
        raise NotImplementedError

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
        raise NotImplementedError

    async def _submit_attempt(
        self,
        task: ManualCloseTask,
        leg: ManualCloseLeg,
        lots: Decimal,
        *,
        tick: Tick | None,
        now: datetime,
    ) -> None:
        raise NotImplementedError

    async def _order_by_key(self, idempotency_key: str) -> Order | None:
        raise NotImplementedError

    async def _wait_ledger(self, signal_id: str, *, created_after: datetime, minimum: Decimal) -> bool:
        raise NotImplementedError

    async def _overlap(self, task: ManualCloseTask, legs: list[ManualCloseLeg], now: datetime) -> bool:
        raise NotImplementedError

    async def _defer_by_pk(self, task_pk: int, *, kind: str, code: str, error: str, now: datetime) -> None:
        raise NotImplementedError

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
        raise NotImplementedError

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
        raise NotImplementedError

    async def _release_ownership_in_session(
        self, session: AsyncSession, task: ManualCloseTask, now: datetime
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def _cancel_protectives_in_session(
        self, session: AsyncSession, task: ManualCloseTask, now: datetime
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        raise NotImplementedError

    async def _pending_open_order_ids(self, task: ManualCloseTask) -> list[str]:
        raise NotImplementedError

    def _throttled(self, key: tuple[int, str], now: datetime) -> bool:
        raise NotImplementedError

    async def _audit(self, action: str, detail: dict[str, Any]) -> None:
        raise NotImplementedError

    async def _persist_risk(self, rule: str, detail: dict[str, Any], *, severity: RiskSeverity) -> None:
        raise NotImplementedError
