"""ExecutionService 的 Trade Guard 守护 mixin：提交记账与异步撤单入口。

从 ``executor.py`` 拆出以控制文件体量：异步真实出口的 guard 前置/状态回写、
确定性提交记账（F-82）与 ``cancel_guarded`` 撤单计数。宿主 ``ExecutionService``
提供 ``__init__`` 中的属性初始化与其余执行逻辑。
"""

from __future__ import annotations

import logging
from collections import deque

from ....common.order_dto import OrderCommand
from ...domain.model.order import Order
from ...domain.ports import OrderPort
from .trade_guard_policy import TradeGuardBlocked, TradeGuardPort

logger = logging.getLogger(__name__)


class GuardedExecutionMixin:
    """Trade Guard + 提交记账 mixin（宿主需初始化 orders/_trade_guard/_submitted_*）。"""

    orders: OrderPort
    _trade_guard: TradeGuardPort | None
    _submitted_keys: set[str]
    _submitted_queue: deque[str]

    # ---- 提交记账（F-82 出口占位终态判定）----

    def _remember_submit(self, command: OrderCommand) -> None:
        key = command.idempotency_key
        if key in self._submitted_keys:
            return
        if self._submitted_queue.maxlen and len(self._submitted_queue) >= self._submitted_queue.maxlen:
            self._submitted_keys.discard(self._submitted_queue[0])
        self._submitted_queue.append(key)
        self._submitted_keys.add(key)

    def has_submitted(self, idempotency_key: str) -> bool:
        """该幂等键是否已提交给 OrderPort（区分 submit 前/后的异常）。"""
        return idempotency_key in self._submitted_keys

    # ---- Trade Guard（异步真实出口；同步路径注入 guard 时 fail-closed）----

    def _reject_guarded_sync(self, operation: str) -> None:
        if self._trade_guard is not None:
            raise TradeGuardBlocked(
                "SYNC_PATH_GUARDED", f"交易保护：同步{operation}路径不可用，已拒绝", http_status=409
            )

    async def _guard_mark(
        self, attempt_id: str | None, *, submitted: bool, error: str = "", action: str = "ORDER"
    ) -> None:
        if attempt_id is None or self._trade_guard is None:
            return
        try:
            if submitted:
                await self._trade_guard.mark_submitted(attempt_id, action=action)
            else:
                await self._trade_guard.mark_unknown(attempt_id, error=error, action=action)
        except Exception:
            logger.exception("交易保护尝试状态更新失败 attempt_id=%s", attempt_id)

    async def _async_submit(self, command: OrderCommand, *, attempt_key: str | None = None) -> Order:
        attempt_id = (
            await self._trade_guard.before_order(command, attempt_key=attempt_key)
            if self._trade_guard is not None
            else None
        )
        try:
            order = self.orders.submit(command)
        except Exception as exc:
            await self._guard_mark(attempt_id, submitted=False, error=f"{type(exc).__name__}: {exc}", action="ORDER")
            raise
        self._remember_submit(command)
        await self._guard_mark(attempt_id, submitted=True, action="ORDER")
        return order

    async def cancel_guarded(
        self,
        order_id: str,
        *,
        attempt_key: str | None = None,
        account_id: int | None = None,
        source: str = "cancel",
        actor: str = "",
        reason: str | None = None,
    ) -> Order:
        """异步真实撤单：先记录 CANCEL 尝试（失败也放行），再 OrderPort.cancel。"""
        attempt_id: str | None = None
        if self._trade_guard is not None:
            try:
                attempt_id = await self._trade_guard.before_cancel(
                    order_id,
                    attempt_key=attempt_key,
                    account_id=account_id,
                    source=source,
                    actor=actor,
                    reason=reason,
                )
            except Exception:
                logger.exception("交易保护撤单前置钩子异常，继续撤单 order_id=%s", order_id)
        try:
            order = self.orders.cancel(order_id)
        except Exception as exc:
            await self._guard_mark(attempt_id, submitted=False, error=f"{type(exc).__name__}: {exc}", action="CANCEL")
            raise
        await self._guard_mark(attempt_id, submitted=True, action="CANCEL")
        return order
