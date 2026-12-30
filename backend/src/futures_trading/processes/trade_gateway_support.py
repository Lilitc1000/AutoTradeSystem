"""trade_gateway 账号会话/作用域总线/账号路由等支持类（LF6 拆分，行为不变）。

这些类只服务 TradeGateway 的账号隔离与路由；F-09/INV-MA 门控逻辑逐字迁移，
不改变 fail-closed、epoch 对齐与 retained 语义。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from ..trading.application.execution.lock_guard import ensure_no_locked_position
from ..trading.application.execution.outbox_consumer_support import (
    FINISHED_ORDER_STATUSES,
    is_reduce_only,
)
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import Order


@dataclass
class GatewaySession:
    """一个执行账号的独立 CTP 交易会话（active 或 retained）。

    W-MA-B：``retained`` 会话虽不再是 active，仍必须在线执行减仓/撤单/保护/
    对账；只有运行态判定为 false（无任何敞口）后才进入 300s drain 窗口。
    """

    account_id: int
    owner_id: int | None
    user_id: str
    gateway: Any
    executor: Any
    reconciled: bool = False
    settlement_day: str | None = None
    requested_symbols: set[str] = field(default_factory=set)
    active: bool = True
    # 非 active 但有敞口：不接新开仓，减仓/撤单/保护/对账放行（INV-MA-2/3）。
    retained: bool = False
    retained_reasons: tuple[str, ...] = ()
    retained_since: float | None = None
    # 仅在 retained=false 后开始计时（无敞口账号的延迟成交回报窗口）。
    deactivated_at: float | None = None
    # 与 gateway.session_epoch 对齐的代数；不一致说明 worker 重启/断线，
    # 旧 reconciled=true 立即失效。
    epoch: int = 0
    # 重连后的柜台同步（订单/成交/持仓补拉 + 应用修复）是否完成。
    # 保护单依赖本地投影（有 instance_id）时必须等它为 True 才能判定持仓，
    # 否则重连窗口会把 ARMED 误标 REJECTED（P0）。
    resync_complete: bool = False
    # 本轮 resync 从何时开始失败（monotonic）；成功清零。用于在
    # 保护单被无限延后时按阈值写风险事件，而不是静默等待。
    resync_failed_since: float | None = None
    # 限频：等待同步日志 / 停滞告警（monotonic 时间戳）。
    next_resync_wait_log_at: float = 0.0
    resync_stall_alert_at: float = 0.0
    # 周期对账日志节流（只影响日志，不影响 reconciled/阻断/Redis/DB 写入）：
    # - reconcile_log_day：最近一次输出汇总的交易日（柜台 TradingDay 优先，
    #   缺失时回退北京自然日）；跨日重置全部日志状态；
    # - reconcile_log_ok：上一次对账日志状态（None=本交易日尚未输出），
    #   用于“成功只输出首轮 + 失败恢复时输出一次”；
    # - reconcile_fail_signature：上次已输出的失败签名（diff 稳定串），
    #   相同差异不重复；恢复成功或跨日清空；
    # - reconcile_warn_signature：上次已输出的今昨仓诊断签名；
    # - legacy_skip_logged：本交易日是否已提示过 legacy 历史成交跳过。
    reconcile_log_day: str = ""
    reconcile_log_ok: bool | None = None
    reconcile_fail_signature: str | None = None
    reconcile_warn_signature: str | None = None
    legacy_skip_logged: bool = False


class _ScopedBus:
    """给 CtpTradeGateway 的成交回报补 account_id（同进程多账号隔离）。

    F-11：`trade.fill` 在发布全局频道（内部消费者：FillWriter、
    strategy_core 仍订阅全局）的同时，双写账号作用域频道
    `trade.fill.acct.<account_id>` 供 SSE 使用。不改全局频道语义。
    """

    def __init__(self, bus: MessageBus, account_id: int) -> None:
        self._bus = bus
        self._account_id = account_id

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        if channel != "trade.fill":
            await self._bus.publish(channel, payload)
            return
        payload = {**payload, "account_id": self._account_id}
        await self._bus.publish(channel, payload)
        await self._bus.publish(f"{channel}.acct.{self._account_id}", payload)


async def _ensure_not_locked(command: Any) -> None:
    """策略单入口的锁仓拦截（决策 B；手动入口在 manual_order.py 单独拦）。"""
    await ensure_no_locked_position(
        account_id=getattr(command, "account_id", None),
        contract=str(getattr(command, "contract", "")),
        direction=getattr(command, "direction", ""),
        offset=getattr(command, "offset", ""),
    )


class _AccountRouter:
    """按 order.account_id 把指令路由到对应账号的 ExecutionService。"""

    def __init__(
        self,
        sessions: dict[int, GatewaySession],
        prepare: Callable[[str, int | None], Awaitable[None]],
        *,
        refresh: Callable[[GatewaySession], Awaitable[None]] | None = None,
        lock_check: Callable[[Any], Awaitable[None]] | None = None,
    ) -> None:
        self._sessions = sessions
        self._prepare = prepare
        self._refresh = refresh
        self._lock_check = lock_check

    def _session_for(self, account_id: Any, *, reduce_only: bool = False) -> GatewaySession:
        """撤单/报单共用的账号会话门控（未激活/同步未完成一律 fail-closed）。

        W-MA-B（INV-MA-2/3）：retained 会话只拒绝 OPEN；平仓/平今/平昨、撤单、
        保护单触发、人工平仓走 ``reduce_only=True`` 放行。主动停用（未 retained）
        的会话一律拒绝。

        F-09 决策 B：``reconciled=False`` 时只阻断新开仓；只减仓动作
        （平仓/平今/平昨、撤单）在 ``resync_complete=True`` 时放行，避免对账
        差异导致无法降风险。账号未激活、epoch 不一致、resync 未完成仍一律
        拒绝——不得借“只减仓”绕过同步与账号门控。
        """
        if account_id is None:
            raise RuntimeError("订单缺少 account_id，已拒绝（F-3 账号隔离）")
        session = self._sessions.get(int(account_id))
        if session is None:
            raise RuntimeError(f"交易账号 {account_id} 未激活或未连接")
        if not session.active:
            if not bool(getattr(session, "retained", False)):
                raise RuntimeError(f"交易账号 {account_id} 已停用，拒绝新报单")
            if not reduce_only:
                raise RuntimeError(f"交易账号 {account_id} 已非激活账号，拒绝新开仓（retained）")
        # worker 重启/断线后 session.reconciled 不能沿用旧 true。
        # 先对齐会话代数，再检查对账结果（reconcile 完成前一律拒绝）。
        gateway = getattr(session, "gateway", None)
        gateway_epoch = getattr(gateway, "session_epoch", None)
        if gateway_epoch is not None and int(session.epoch) != int(gateway_epoch):
            session.reconciled = False
            session.resync_complete = False
            raise RuntimeError(
                f"交易账号 {account_id} 会话已重建（epoch {session.epoch}→{gateway_epoch}），等待重新对账"
            )
        if not session.reconciled and not reduce_only:
            raise RuntimeError(f"交易账号 {account_id} 对账未通过，拒绝报单")
        # resync 未完成时即使残留/并发写入了 reconciled=True 也不得放行。
        # P2：字段缺失按 False（fail-closed），不得因旧对象/替身缺少字段而放行。
        # F-09：只减仓动作可以跳过 reconciled，但不能跳过 resync 门控。
        if not bool(getattr(session, "resync_complete", False)):
            raise RuntimeError(f"交易账号 {account_id} 重启同步未完成，拒绝报单")
        return session

    def ensure_ready(self, command: Any) -> None:
        """出口暂态门控：复用报单会话门控但不执行。

        抛异常表示账号未激活/未连接/对账/resync 未完成——outbox 分支据此
        保持 PUBLISHED 等 dispatcher 重发，不写 orders/outbox 终态。
        """
        self._session_for(
            getattr(command, "account_id", None),
            reduce_only=is_reduce_only(command),
        )

    def has_submitted(self, command: Any) -> bool:
        """F-82：该指令是否已真正提交到 OrderPort（用于占位行终态判定）。"""
        account_id = getattr(command, "account_id", None)
        if account_id in (None, ""):
            return False
        session = self._sessions.get(int(account_id))
        if session is None:
            return False
        executor = getattr(session, "executor", None)
        checker = getattr(executor, "has_submitted", None)
        return bool(checker(command.idempotency_key)) if callable(checker) else False

    async def execute(self, command: Any) -> Any:
        session = self._session_for(
            getattr(command, "account_id", None),
            reduce_only=is_reduce_only(command),
        )
        # 执行（含后续可能发生的撤单）前从 DB 刷新活动订单三件套，
        # 不依赖纯内存 _order_refs（重启后仍能撤单）。
        if self._refresh is not None:
            await self._refresh(session)
        if self._lock_check is not None:
            await self._lock_check(command)
        await self._prepare(command.symbol, getattr(command, "account_id", None))
        return await session.executor.execute(command)

    async def cancel(
        self,
        order_id: str,
        account_id: int | None,
        *,
        actor: str = "",
        reason: str | None = None,
        attempt_key: str | None = None,
    ) -> dict[str, Any]:
        """按订单账号路由撤单：只调 ExecutionService.cancel → 三件套撤单。"""
        async with database.session() as db_session:
            row = (await db_session.execute(select(Order).where(Order.order_id == order_id))).scalar_one_or_none()
        if row is None:
            raise RuntimeError(f"订单 {order_id} 不存在")
        order_account = int(row.account_id) if row.account_id is not None else None
        if account_id is not None and order_account is not None and int(account_id) != order_account:
            raise RuntimeError(f"订单 {order_id} 不属于交易账号 {account_id}")
        if order_account is None:
            raise RuntimeError(f"订单 {order_id} 缺少 account_id，无法路由撤单")
        target = int(account_id) if account_id is not None else order_account
        # F-09 决策 B：撤单是降风险动作，对账未通过（但 resync 已完成）也放行。
        session = self._session_for(target, reduce_only=True)
        status = str(row.status).upper()
        if status in FINISHED_ORDER_STATUSES:
            # API 已做 409；消费侧竞态（下单/撤单期间成交）也明确返回终态，不报错。
            return {
                "status": status,
                "already_terminal": True,
                "order_id": order_id,
                "account_id": target,
            }
        # 撤单前从 DB 恢复该账号活动订单三件套（重启后仍能撤单）。
        if self._refresh is not None:
            await self._refresh(session)
        # 真实撤单必须先记录 CANCEL 尝试（guard 永不阻断；记录失败也放行）。
        # 同步 ExecutionService.cancel 保持现有签名；真实执行器提供异步 cancel_guarded。
        guarded_cancel = getattr(session.executor, "cancel_guarded", None)
        if callable(guarded_cancel):
            await guarded_cancel(
                order_id,
                attempt_key=attempt_key,
                account_id=target,
                source="outbox_cancel",
                actor=actor,
                reason=reason,
            )
        else:
            session.executor.cancel(order_id)
        return {
            "status": "CANCEL_REQUESTED",
            "already_terminal": False,
            "order_id": order_id,
            "account_id": target,
            "order_ref": row.order_ref,
            "front_id": row.front_id,
            "session_id": row.session_id,
            "actor": actor,
            "reason": reason,
        }
