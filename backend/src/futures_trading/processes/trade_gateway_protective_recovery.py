"""trade_gateway 保护单恢复 mixin：崩溃恢复、rearm 退避与残留撤单确认。

从 ``processes/trade_gateway.py`` 拆出（LF7-A）。只迁移定义，方法体逐字
保留：resync 后按本单口径恢复 TRIGGERED/EXECUTING、rearm 冷却、残留活动
订单撤销确认、成交投影等待，以及策略/手动保护单的持仓判定。不定义
``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from decimal import Decimal
from typing import Any
from uuid import uuid4

from ..common.risk_severity import RiskSeverity
from ..trading.application.execution.outbox_consumer_support import FINISHED_ORDER_STATUSES
from ..trading.application.execution.reconciliation import position_direction
from ..trading.application.risk_protection import (
    list_residual_protective_orders,
    list_stuck_protective_orders,
    mark_triggered_result,
    protective_closed_quantity,
    protective_order_statuses,
    protective_parent_remaining,
    rearm_protective,
)
from .trade_gateway_helpers import (
    PROTECTIVE_CANCEL_CONFIRM_SECONDS,
    PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS,
    PROTECTIVE_REARM_COOLDOWN_SECONDS,
)
from .trade_gateway_margin import _instance_position
from .trade_gateway_support import GatewaySession

logger = logging.getLogger(__package__ + ".trade_gateway")


class _ProtectiveRecoveryBase:
    logger: logging.Logger
    _protective_rearm_attempts: dict[int, int]
    _protective_rearm_after: dict[int, float]
    _persist_risk_event: Callable[..., Coroutine[Any, Any, None]]
    _session_resynced: Callable[..., bool]
    _note_resync_wait: Callable[..., Coroutine[Any, Any, None]]


class ProtectiveRecoveryMixin(_ProtectiveRecoveryBase):
    async def _recover_protective_orders(self, session: GatewaySession) -> None:
        """恢复崩溃后停在 TRIGGERED/EXECUTING 的保护单。

        触发抢占（ARMED→TRIGGERED）或置 EXECUTING 后进程崩溃时，保护单不再
        出现在 ARMED 扫描中。resync 完成后按**本单口径**恢复：
        - 无持仓 → FILLED（明确终态，记录 error）；
        - 本单剩余 = 父单累计成交量 - 本单已平量，再与当前持仓取小；
        - 无父单/查询不可信/成交投影不完整 → 保持原状态 + P0 风险事件，
          绝不按账户/实例总持仓直接 rearm（多组订单会超量）；
        - rearm 前清理残留活动订单，撤单确认不了同样不自动 rearm。
        """
        try:
            rows = await list_stuck_protective_orders(session.account_id)
        except Exception as exc:  # noqa: BLE001 - 恢复失败不阻断已完成的 resync
            self.logger.warning("账号 %s 恢复保护单查询失败: %s", session.account_id, exc)
            return
        for row in rows:
            try:
                position = await self._protective_position(session, row)
                if position is None:
                    await self._persist_risk_event(
                        "PROTECTIVE_RECOVERY_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": session.account_id,
                            "contract": row.contract,
                            "status": row.status,
                            "reason": "持仓/成交查询不可信，保持原状态，不自动 rearm",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    self.logger.error(
                        "保护单 %s 崩溃恢复：持仓数据不可信，保持 %s，不自动 rearm",
                        row.protective_id,
                        row.status,
                    )
                    continue
                total = position[0]
                if total <= 0:
                    await mark_triggered_result(
                        row.id,
                        status="FILLED",
                        error=f"重启恢复：保护单曾处于 {row.status}，对账后无持仓",
                    )
                    self.logger.warning(
                        "保护单 %s 崩溃恢复：无持仓，置 FILLED（原状态 %s）",
                        row.protective_id,
                        row.status,
                    )
                    continue
                remaining, reason = await protective_parent_remaining(row.protective_id, row.parent_order_id)
                if remaining is None:
                    await self._persist_risk_event(
                        "PROTECTIVE_RECOVERY_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": session.account_id,
                            "contract": row.contract,
                            "status": row.status,
                            "parent_order_id": row.parent_order_id,
                            "reason": reason or "无法确认本单成交量",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    self.logger.error(
                        "保护单 %s 崩溃恢复：本单剩余量不可信（%s），保持 %s 不自动 rearm",
                        row.protective_id,
                        reason,
                        row.status,
                    )
                    continue
                if remaining <= 0:
                    # 父单已全部平仓：若仍有残留活动订单，必须先撤掉，避免
                    # 它继续成交误平其它保护单。确认不了则不终结保护单。
                    cleared, why = await self._cancel_residual_protective_orders(session, row)
                    if not cleared:
                        await self._persist_risk_event(
                            "PROTECTIVE_RECOVERY_BLOCKED",
                            {
                                "protective_id": row.protective_id,
                                "account_id": session.account_id,
                                "contract": row.contract,
                                "status": row.status,
                                "reason": why,
                            },
                            severity=RiskSeverity.CRITICAL,
                            instance_id=row.instance_id,
                        )
                        self.logger.error(
                            "保护单 %s 崩溃恢复：本单已无剩余量但%s，保持 %s",
                            row.protective_id,
                            why,
                            row.status,
                        )
                        continue
                    await mark_triggered_result(
                        row.id,
                        status="FILLED",
                        error=(f"重启恢复：父单累计成交量已全部平仓（原状态 {row.status}）"),
                    )
                    self.logger.warning(
                        "保护单 %s 崩溃恢复：本单已无剩余量，置 FILLED（原状态 %s）",
                        row.protective_id,
                        row.status,
                    )
                    continue
                cleared, why = await self._cancel_residual_protective_orders(session, row)
                if not cleared:
                    await self._persist_risk_event(
                        "PROTECTIVE_RECOVERY_BLOCKED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": session.account_id,
                            "contract": row.contract,
                            "status": row.status,
                            "reason": why,
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    self.logger.error(
                        "保护单 %s 崩溃恢复：%s，保持 %s 不自动 rearm",
                        row.protective_id,
                        why,
                        row.status,
                    )
                    continue
                # 撤单确认期间可能产生迟到成交：重新按本单口径计算并复核持仓。
                latest, latest_reason = await protective_parent_remaining(row.protective_id, row.parent_order_id)
                position_after = await self._protective_position(session, row)
                if latest is None or position_after is None:
                    await self._persist_risk_event(
                        "PROTECTIVE_RECOVERY_UNVERIFIED",
                        {
                            "protective_id": row.protective_id,
                            "account_id": session.account_id,
                            "contract": row.contract,
                            "status": row.status,
                            "reason": latest_reason or "撤单后持仓/成交复核查询失败",
                        },
                        severity=RiskSeverity.CRITICAL,
                        instance_id=row.instance_id,
                    )
                    continue
                total_after = position_after[0]
                if total_after <= 0:
                    await mark_triggered_result(
                        row.id,
                        status="FILLED",
                        error=f"重启恢复：撤单确认后已无持仓（原状态 {row.status}）",
                    )
                    continue
                if latest <= 0:
                    await mark_triggered_result(
                        row.id,
                        status="FILLED",
                        error=f"重启恢复：父单累计成交量已全部平仓（原状态 {row.status}）",
                    )
                    continue
                rearmed = latest if latest < total_after else total_after
                await rearm_protective(
                    row.id,
                    quantity=rearmed,
                    error=(
                        f"重启恢复：原状态 {row.status}，父单剩余 {latest} 手，"
                        f"当前持仓 {total_after} 手，重新武装 {rearmed} 手"
                    ),
                )
                self._note_protective_rearm(row.id, success=True)
                self.logger.warning(
                    "保护单 %s 崩溃恢复：原状态 %s，本单剩余 %s 手，持仓 %s 手，重新 ARMED %s 手",
                    row.protective_id,
                    row.status,
                    latest,
                    total_after,
                    rearmed,
                )
            except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它
                self.logger.warning("保护单 %s 崩溃恢复失败: %s", row.protective_id, exc)
                await self._persist_risk_event(
                    "PROTECTIVE_RECOVERY_FAILED",
                    {"protective_id": row.protective_id, "error": str(exc)},
                    severity=RiskSeverity.CRITICAL,
                    instance_id=row.instance_id,
                )

    def _protective_rearm_allowed(self, row_id: int) -> bool:
        until = self._protective_rearm_after.get(row_id)
        return until is None or time.monotonic() >= until

    def _note_protective_rearm(self, row_id: int, *, success: bool) -> int:
        """记录 rearm 成败；失败时指数退避，避免每秒重复触发。"""
        if success:
            self._protective_rearm_attempts.pop(row_id, None)
            self._protective_rearm_after.pop(row_id, None)
            return 0
        count = self._protective_rearm_attempts.get(row_id, 0) + 1
        self._protective_rearm_attempts[row_id] = count
        delay = min(PROTECTIVE_REARM_COOLDOWN_SECONDS * (2 ** (count - 1)), 60.0)
        self._protective_rearm_after[row_id] = time.monotonic() + delay
        return count

    async def _cancel_residual_protective_orders(self, session: GatewaySession, row: Any) -> tuple[bool, str]:
        """撤掉本保护单残留活动订单并等待终态；返回 (是否可安全 rearm, 原因)。"""
        try:
            residual = await list_residual_protective_orders(row.protective_id)
        except Exception as exc:  # noqa: BLE001 - 查询失败不得继续 rearm
            return False, f"残留活动订单查询失败: {exc}"
        if not residual:
            return True, ""
        guarded_cancel = getattr(session.executor, "cancel_guarded", None)
        cancel = getattr(session.executor, "cancel", None)
        if not callable(guarded_cancel) and not callable(cancel):
            return False, f"执行器不支持撤单，残留活动订单 {len(residual)} 笔"
        for order in residual:
            if not order.order_ref:
                return False, f"残留订单 {order.order_id} 缺少 OrderRef，无法撤单"
            try:
                if callable(guarded_cancel):
                    await guarded_cancel(
                        order.order_id,
                        attempt_key=f"protective_recovery:{order.order_id}:{uuid4().hex[:12]}",
                        source="protective_recovery",
                        actor="trade_gateway",
                        reason="protective_rearm_residual_cancel",
                    )
                else:
                    if not callable(cancel):
                        return False, f"执行器不支持撤单，残留活动订单 {len(residual)} 笔"
                    cancel(order.order_id)
            except Exception as exc:  # noqa: BLE001 - 撤单失败即不能确认
                return False, f"撤单失败 {order.order_id}: {exc}"
        pending = {str(order.order_id) for order in residual}
        query = getattr(session.executor, "query", None)
        deadline = time.monotonic() + PROTECTIVE_CANCEL_CONFIRM_SECONDS
        while pending:
            try:
                statuses = await protective_order_statuses(sorted(pending))
            except Exception as exc:  # noqa: BLE001 - 无法确认撤单结果
                return False, f"撤单状态确认失败: {exc}"
            for order_id in list(pending):
                status = statuses.get(order_id)
                if query is not None:
                    try:
                        current = query(order_id)
                    except Exception:  # noqa: BLE001 - 以 DB 投影为准
                        current = None
                    if current is not None:
                        status = str(current.status)
                if status in FINISHED_ORDER_STATUSES:
                    pending.discard(order_id)
            if not pending:
                return True, ""
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.1)
        return False, f"撤单未确认，残留活动订单 {sorted(pending)}"

    async def _wait_protective_closed_quantity(
        self,
        protective_id: str,
        *,
        before: Decimal,
        minimum: Decimal,
    ) -> Decimal | None:
        """等待成交投影落库到至少 ``minimum`` 增量；返回最新已平量。

        返回 None 表示查询失败，调用方不得自行猜测成交量。
        """
        deadline = time.monotonic() + PROTECTIVE_FILL_PROJECTION_WAIT_SECONDS
        while True:
            try:
                closed = await protective_closed_quantity(protective_id)
            except Exception as exc:  # noqa: BLE001 - 查询失败必须上抛给调用方
                self.logger.warning("保护单 %s 成交投影查询失败: %s", protective_id, exc)
                return None
            if closed - before >= minimum:
                return closed
            if time.monotonic() >= deadline:
                return closed
            await asyncio.sleep(0.05)

    async def _protective_position(self, session: GatewaySession, row: Any) -> tuple[Decimal, Decimal, Decimal] | None:
        """判定保护单对应持仓；None 表示数据不可信，本轮延后（不得标 REJECTED）。"""
        if row.instance_id:
            # 策略实例保护单依赖本地 trades 投影：重连后先等 resync 补拉完成，
            # 否则本地 0 持仓会把 ARMED 误标 REJECTED（P0）。
            if not self._session_resynced(session):
                await self._note_resync_wait(session, row)
                return None
            try:
                return await _instance_position(row.instance_id, row.contract, row.position_direction)
            except Exception as exc:  # noqa: BLE001 - 查询失败延后，不误判无持仓
                self.logger.warning("保护单 %s 本地持仓读取失败，本轮延后: %s", row.protective_id, exc)
                return None
        # 手动保护单以柜台持仓快照为准；CTP 持仓查询可能短暂滞后（TickTrader
        # 也会先显示 0），重试几次再判定无持仓。查询异常则延后。
        wanted = "LONG" if row.position_direction == "LONG" else "SHORT"
        for attempt in range(3):
            try:
                positions = await asyncio.to_thread(session.gateway.position_snapshot)
            except Exception as exc:  # noqa: BLE001 - 查询失败延后，不误判无持仓
                self.logger.warning(
                    "保护单 %s 柜台持仓查询失败（第 %d 次），本轮延后: %s",
                    row.protective_id,
                    attempt + 1,
                    exc,
                )
                if attempt < 2:
                    await asyncio.sleep(0.5)
                continue
            relevant = [
                item
                for item in positions
                if str(item.get("InstrumentID", "")) == row.contract and position_direction(item) == wanted
            ]
            total = sum((Decimal(str(item.get("Position", "0") or 0)) for item in relevant), Decimal("0"))
            today = sum(
                (Decimal(str(item.get("TodayPosition", "0") or 0)) for item in relevant),
                Decimal("0"),
            )
            yesterday = sum(
                (Decimal(str(item.get("YdPosition", "0") or 0)) for item in relevant),
                Decimal("0"),
            )
            if total > 0 or attempt == 2:
                return total, today, yesterday
            await asyncio.sleep(0.5)
        return None
