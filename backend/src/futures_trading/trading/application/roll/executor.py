"""实盘换月执行器：驱动 ``roll_plans`` 状态机并落地成交。

边界（设计 §6.2/§7/§8/§9/§10/§11）：
- 只消费已落库的计划/腿，不生成新计划；所有订单经注入的 ``submit``
  （trade_gateway 的 ``_AccountRouter.execute``）走既有唯一交易出口。
- 执行时点：``WAITING_EXEC_BAR`` 等到事件后第一个可交易执行 bar 的 ``open``，
  **不在 16:30 收盘后立即下单**；错过目标 bar 只顺延，不补历史 bar。
- 顺序硬约束：撤旧保护 → 平旧全部成交 → 开新 → 价差重建保护 → ownership 迁移。
  旧腿未全成前绝不发开新单（INV-ROLL-3）。
- 失败复用普通开/平仓风险处理：有限重试（``max_attempts``），超限转
  ``MANUAL_REQUIRED`` 并恢复旧保护单；不无限市价追单。
- 幂等/重启：腿/订单/审计/风险事件均可重复执行；订单 ``signal_id`` 由
  ``plan_id`` 派生且 ≤32 字符；重启后先按腿已挂订单收敛成交，不重复下单。
- 账号隔离：计划/腿/订单/审计/风险事件全部带 ``account_id``。
- 此处不接成本模型：不伪造手续费/``roll_cost``（RC-D 负责）。

所有写库操作都重新打开事务，避免在下单等待期间长时间占用 DB 连接。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from ...domain.roll_policy import (
    ROLL_STATUS_MANUAL_REQUIRED,
    ROLL_STATUS_WAITING_EXEC_BAR,
)
from ...infrastructure.persistence.database import Database, database
from ...infrastructure.persistence.models import (
    RollLeg,
)
from .executor_close import CloseMixin
from .executor_open import OpenMixin
from .executor_orders import OrdersMixin
from .executor_ownership import OwnershipMixin
from .executor_persist import PersistMixin
from .executor_rebuild import RebuildMixin
from .executor_repository import (
    _active_plan_ids,
    _load_plan,
)
from .executor_types import (
    AUDIT_CANCELLED,
    AUDIT_COMPLETED,
    AUDIT_MANUAL_REQUIRED,
    AUDIT_OWNERSHIP_MIGRATED,
    AUDIT_PROTECTIVE_MIGRATED,
    AUDIT_PROTECTIVE_REBUILT,
    RISK_EXEC_BAR_MISSED,
    RISK_MANUAL_REQUIRED,
    RISK_OVERFILL,
    RISK_PARTIAL_STUCK,
    RISK_PROTECTIVE_REBUILD_FAILED,
    RISK_QUOTE_UNAVAILABLE,
    RISK_REDUCED,
    RISK_RETAINED,
    TERMINAL_STATUSES,
    RollAccountState,
    RollExecutionDeps,
    RollExecutionReport,
    _as_local,
    _default_in_window,
    _naive_local,
    order_signal_id,
)
from .executor_waiting import WaitingMixin

logger = logging.getLogger(__name__)


def _database() -> Database:
    """运行时数据库入口：保留主模块全局，测试可 monkeypatch ``database``。"""
    return database


class RollExecutor(
    WaitingMixin,
    CloseMixin,
    OpenMixin,
    RebuildMixin,
    OwnershipMixin,
    OrdersMixin,
    PersistMixin,
):
    """单进程（trade_gateway）内的换月执行器；无状态，可重复 run_once。"""

    def _db(self) -> Database:
        """运行时数据库入口：保留主模块全局，测试可 monkeypatch ``database``。"""
        return _database()

    def __init__(self, deps: RollExecutionDeps) -> None:
        self.deps = deps
        self._defer_log_at: dict[tuple[str, str], datetime] = {}
        # 单轮内记录开新腿的成交均价（重启后从 trades 聚合同口径）。
        # 开新腿累计成交量/成交额（跨多次 execute 调用，均价必须全轮加权）。
        self._fill_qty: dict[int, Decimal] = {}
        self._fill_notional: dict[int, Decimal] = {}
        self._instance_ids: dict[str, str | None] = {}
        # 每条腿关联的所有轮次订单状态（同一 signal 前缀、不同 round_id）。
        self._leg_order_status: dict[int, list[str]] = {}

    # ------------------------------------------------------------ 入口

    async def run_once(self) -> RollExecutionReport:
        report = RollExecutionReport()
        for plan_id in await _active_plan_ids(self._db()):
            try:
                await self._advance(plan_id, report)
            except Exception as exc:
                logger.exception("换月计划 %s 推进异常: %s", plan_id, exc)
                report.failed.append((plan_id, str(exc)))
                try:
                    await self._defer(plan_id, f"EXCEPTION:{type(exc).__name__}")
                except Exception:
                    logger.exception("换月计划 %s 延后记录失败", plan_id)
        return report

    async def _advance(self, plan_id: str, report: RollExecutionReport) -> None:
        for _ in range(8):
            plan, legs = await _load_plan(self._db(), plan_id)
            if plan is None or plan.status in TERMINAL_STATUSES:
                return
            if await self._reconcile_legs(plan, legs):
                return
            status = plan.status
            if status in ("DETECTED", "PRECHECK_OK"):
                await self._set_status(plan, ROLL_STATUS_WAITING_EXEC_BAR)
                continue
            handler: Callable[[Any, list[RollLeg]], Awaitable[bool]]
            if status == ROLL_STATUS_WAITING_EXEC_BAR:
                handler = self._handle_waiting
            elif status in ("PROTECTIVE_SUSPENDING",):
                handler = self._handle_protective
            elif status in ("CLOSE_SUBMITTED", "CLOSE_PARTIAL"):
                handler = self._handle_close
            elif status in ("CLOSE_FILLED", "OPEN_SUBMITTED", "OPEN_PARTIAL"):
                handler = self._handle_open
            elif status in ("OPEN_FILLED", "PROTECTIVE_REBUILDING"):
                handler = self._handle_rebuild
            elif status == "PROTECTIVE_REBUILT":
                handler = self._handle_finish
            else:
                logger.warning("换月计划 %s 处于未知状态 %s，跳过", plan_id, status)
                return
            progressed = await handler(plan, legs)
            final, _ = await _load_plan(self._db(), plan_id)
            if final is not None and final.status == "COMPLETED":
                if plan_id not in report.completed:
                    report.completed.append(plan_id)
            elif final is not None and final.status == ROLL_STATUS_MANUAL_REQUIRED and plan_id not in report.manual:
                report.manual.append(plan_id)
            if not progressed:
                return
            report.advanced.append(plan_id)

    # ------------------------------------------------------------ 执行窗口判定

    def _in_window(self, symbol: str, profile: str, now: datetime) -> bool:
        if self.deps.in_window is not None:
            return self.deps.in_window(symbol, profile, now)
        return _default_in_window(symbol, profile, now)


__all__ = [
    "AUDIT_CANCELLED",
    "AUDIT_COMPLETED",
    "AUDIT_MANUAL_REQUIRED",
    "AUDIT_OWNERSHIP_MIGRATED",
    "AUDIT_PROTECTIVE_MIGRATED",
    "AUDIT_PROTECTIVE_REBUILT",
    "RISK_EXEC_BAR_MISSED",
    "RISK_MANUAL_REQUIRED",
    "RISK_OVERFILL",
    "RISK_PARTIAL_STUCK",
    "RISK_PROTECTIVE_REBUILD_FAILED",
    "RISK_QUOTE_UNAVAILABLE",
    "RISK_REDUCED",
    "RISK_RETAINED",
    "RollAccountState",
    "RollExecutionDeps",
    "RollExecutionReport",
    "RollExecutor",
    "order_signal_id",
    "_as_local",
    "_naive_local",
]
