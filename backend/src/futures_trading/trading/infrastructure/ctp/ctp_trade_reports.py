"""CTP 交易回报处理：委托/成交/资金/错误回调 → 域状态机与订单投影。

本 mixin 只做父进程侧的消息分发与状态推进；worker 子进程上报协议见 worker.py。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from decimal import Decimal
from queue import Empty
from typing import Any

from ....common.types import Quantity
from ...domain.model.order import Order, OrderStatus
from . import mapping
from .ctp_adapter_types import _is_benign_cancel_error
from .worker import (
    ACCOUNT,
    ACTION_ERROR,
    AUTH_ERROR,
    DISCONNECTED,
    ORDER,
    ORDER_ERROR,
    ORDER_SNAPSHOT,
    POSITION,
    READY,
    TRADE,
    TRADE_SNAPSHOT,
)

# 与原 adapters 同一日志通道，保持 caplog/运维过滤不变。
logger = logging.getLogger("futures_trading.trading.infrastructure.ctp.adapters")


class CtpTradeReportMixin:
    """交易回报处理簇；主类提供会话状态、订单映射与投影写点。"""

    bus: Any
    config: Any
    _mp_queue: Any
    _queue: asyncio.Queue[dict[str, Any] | None]
    _front_id: int
    _session_id: int
    _ready: threading.Event
    _ready_once: bool
    session_epoch: int
    _failure_streak: int
    _on_session_reset: Callable[[], None] | None
    _pending_cancel: set[str]
    _protective: dict[str, dict[str, Any]]
    _last_position_report: dict[str, Any] | None
    _record_sink: Callable[[dict[str, Any]], None] | None
    _orders: dict[str, Order]
    _order_refs: dict[str, str]
    _order_meta: dict[str, dict[str, Any]]
    _account: dict[str, Any]
    _balance: Decimal
    _account_waiter: threading.Event
    _handle_auth_error: Callable[[dict[str, Any]], None]
    _match_order: Callable[..., Order | None]

    def _emit_order_record(
        self,
        order: Order,
        payload: dict[str, Any] | None = None,
        *,
        reject_reason: str | None = None,
    ) -> None:
        """向订单投影写点发送当前订单快照（不抛异常，避免影响交易主链）。"""
        if self._record_sink is None:
            return
        payload = payload or {}
        meta = self._order_meta.get(order.order_id, {})
        try:
            front_id = int(payload.get("FrontID") or meta.get("front_id") or self._front_id or 0)
            session_id = int(payload.get("SessionID") or meta.get("session_id") or self._session_id or 0)
            order_ref = str(
                payload.get("OrderRef") or meta.get("order_ref") or self._order_refs.get(order.order_id) or ""
            )
            protective = self._protective.get(order.order_id, {})
            # 柜台报单时间/交易日原样透传（不做日期拼接/时区转换）；
            # 成交/提交投影没有这两个字段时保持 None，由 upsert 只补齐不覆盖。
            broker_insert_time = str(payload.get("InsertTime") or payload.get("OrderInsertTime") or "").strip() or None
            broker_trading_day = str(payload.get("TradingDay") or "").strip() or None
            self._record_sink(
                {
                    "order_id": order.order_id,
                    "order_ref": order_ref or None,
                    "front_id": front_id or None,
                    "session_id": session_id or None,
                    "instance_id": order.instance_id,
                    "signal_id": order.signal_id,
                    "contract": order.contract,
                    "symbol": order.symbol,
                    "direction": str(order.direction),
                    "offset": str(order.offset),
                    "quantity": str(order.quantity),
                    "price_type": str(order.price_type),
                    "limit_price": (str(order.limit_price) if order.limit_price is not None else None),
                    "status": str(order.status),
                    "filled_quantity": str(order.filled_quantity),
                    "avg_fill_price": (str(order.avg_fill_price) if order.avg_fill_price is not None else None),
                    "reject_reason": reject_reason or order.reject_reason,
                    "stop_loss_price": (
                        str(protective.get("stop_loss_price"))
                        if protective.get("stop_loss_price") is not None
                        else None
                    ),
                    "take_profit_price": (
                        str(protective.get("take_profit_price"))
                        if protective.get("take_profit_price") is not None
                        else None
                    ),
                    "trailing_mode": protective.get("trailing_mode") or "NONE",
                    "trail_distance": (
                        str(protective.get("trail_distance")) if protective.get("trail_distance") is not None else None
                    ),
                    "broker_insert_time": broker_insert_time,
                    "broker_trading_day": broker_trading_day,
                }
            )
        except Exception:
            logger.exception("订单投影回报失败: %s", order.order_id)

    def _apply_status(
        self,
        order: Order,
        status: OrderStatus,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """按状态机合法路径推进；非法迁移（本地已过期）忽略。

        快照拒单同样优先用 StatusMsg，缺失时落状态码占位原因。
        """
        try:
            if status is OrderStatus.SUBMITTED and order.status is OrderStatus.PENDING:
                order.submit()
            elif status is OrderStatus.CANCELLED and not order.is_final:
                order.cancel()
            elif status is OrderStatus.REJECTED and not order.is_final:
                order.reject(mapping.reject_reason_from_ctp(payload or {}))
        except Exception:  # noqa: BLE001 - 非法迁移不致命（状态机已记录原因）
            return
        finally:
            if order.is_final:
                self._pending_cancel.discard(order.order_id)

    async def _consume(self) -> None:
        """父进程侧：处理 worker 回报（委托/成交/资金）+ 发布 fill。

        用协程轮询（同 CtpMarketData），避免阻塞线程挂住事件循环。
        """
        assert self._mp_queue is not None
        while True:
            try:
                item = self._mp_queue.get_nowait()
            except Empty:
                try:
                    inner = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    await asyncio.sleep(0.05)
                    continue
                if inner is None:
                    return
                await self.bus.publish("trade.fill", inner)
                continue
            if isinstance(item, dict):
                try:
                    await self._handle_report(item)
                except Exception:  # 单条回报异常不杀死消费协程
                    logger.exception("回报处理异常: %s", item.get("type"))

    async def _handle_report(self, item: dict[str, Any]) -> None:
        """分发 worker 上报消息。"""
        kind = item.get("type")
        if kind == ORDER:
            self._on_order(item.get("data") or {})
        elif kind == ORDER_ERROR:
            self._on_order_error(
                item.get("data") or {},
                item.get("error_id"),
                item.get("error_msg"),
                item.get("source"),
            )
        elif kind == ACTION_ERROR:
            self._on_action_error(
                item.get("data") or {},
                item.get("error_id"),
                item.get("error_msg"),
                item.get("source"),
            )
        elif kind == TRADE:
            await self._on_trade(item.get("data") or {})
        elif kind == ACCOUNT:
            self._on_account(item.get("data") or {})
        elif kind == POSITION:
            # 查询响应本应走独立 _query_queue；若实时路径收到（旧 worker/
            # 异常），缓存并告警而不是静默丢弃。
            self._last_position_report = dict(item.get("data") or {})
            logger.warning("实时回报通道收到 POSITION，已缓存（查询应走独立队列）")
        elif kind == ORDER_SNAPSHOT:
            logger.warning("实时回报通道收到 ORDER_SNAPSHOT，查询应走独立队列，已忽略")
        elif kind == TRADE_SNAPSHOT:
            logger.warning("实时回报通道收到 TRADE_SNAPSHOT，查询应走独立队列，已忽略")
        elif kind == READY:
            # worker 崩溃重启后会话号会变化；撤单三件套必须用新会话的
            # FrontID/SessionID（旧订单从 DB 恢复的会话值仍保留在 meta）。
            self._front_id = int(item.get("front_id") or self._front_id or 0)
            self._session_id = int(item.get("session_id") or self._session_id or 0)
            self._ready.set()
            self._ready_once = True
            self._failure_streak = 0
            self.session_epoch += 1
            logger.info(
                "CTP 交易 worker 登录就绪（td，父进程消费，FrontID=%s SessionID=%s epoch=%s）",
                self._front_id,
                self._session_id,
                self.session_epoch,
            )
            if self._on_session_reset is not None:
                # 首次 start 的 READY 由 _drain_until_ready 消费，不会走到这里；
                # 此处所有 READY 都是重启/重连/首次超时后迟到，均需上层重新同步。
                try:
                    self._on_session_reset()
                except Exception:
                    logger.exception("会话重建回调失败")
        elif kind == AUTH_ERROR:
            # F-114：认证/登录失败/就绪超时先 fail-closed，worker 随后退出，
            # 由 _supervise 重建；期间上层按 epoch 变化重新同步。
            self._handle_auth_error(item)
        elif kind == DISCONNECTED:
            # 断线即刻失效：清 ready + 递增 epoch，上层在重连 READY 前
            # 不能沿用旧 reconciled=true 放行新单。
            self._ready.clear()
            self.session_epoch += 1
            logger.warning(
                "CTP 交易连接断开 reason=%s（epoch=%s，等待重连）",
                item.get("reason"),
                self.session_epoch,
            )

    def _on_order_error(
        self,
        payload: dict[str, Any],
        error_id: Any = None,
        error_msg: Any = None,
        source: str | None = None,
    ) -> None:
        """报单错误回调（OnRspOrderInsert/OnErrRtnOrderInsert/OnRspError）→ 拒单投影。

        这些回调不经过 OnRtnOrder：若丢弃，柜台同步拒单在本地永远显示
        PENDING/SUBMITTED（盲区）。source 只进日志，不改变拒单原因/状态机。
        """
        order = self._match_order(
            str(payload.get("OrderRef", "")),
            int(payload.get("FrontID") or 0) or None,
            int(payload.get("SessionID") or 0) or None,
        )
        reason = mapping.ctp_error_reason("CTP 报单错误", error_id, error_msg)
        if order is None:
            logger.warning("收到无法匹配的报单错误回报（source=%s）：%s data=%s", source, reason, payload)
            return
        if not order.is_final:
            try:
                order.reject(reason)
            except Exception:  # noqa: BLE001 - 状态机已过期仍需落原因
                order.reject_reason = reason
            self._emit_order_record(order, reject_reason=reason)
        elif order.status is OrderStatus.REJECTED and mapping.is_placeholder_reject_reason(order.reject_reason):
            # OnRtnOrder 先到且 StatusMsg 为空时只落了占位原因；
            # 随后到达的真实 ErrorID/ErrorMsg 必须替换占位，不能因终态丢弃。
            order.reject_reason = reason
            self._emit_order_record(order, reject_reason=reason)
            logger.warning(
                "订单 %s 已拒单，补齐真实拒单原因（source=%s）：%s",
                order.order_id,
                source,
                reason,
            )
        else:
            logger.warning("订单 %s 已终态仍收到报单错误（source=%s）：%s", order.order_id, source, reason)
            self._emit_order_record(order)
        logger.warning("订单 %s 报单被拒（source=%s）：%s", order.order_id, source, reason)

    def _on_action_error(
        self,
        payload: dict[str, Any],
        error_id: Any = None,
        error_msg: Any = None,
        source: str | None = None,
    ) -> None:
        """撤单错误回调（OnRspOrderAction/OnErrRtnOrderAction）→ 告警 + 投影。

        撤单失败不改变订单原状态，但必须留下 reject_reason 并刷新投影，
        避免“撤单没成功”在本地不可见。

        ErrorID=26（及“已全成交/已撤销/不可撤”等等价结果）不是拒单，
        只记录日志并刷新投影，绝不写 reject_reason；真正拒单错误才写。
        source 只进日志（区分 OnRspOrderAction/OnErrRtnOrderAction），不改变状态机。
        """
        order = self._match_order(
            str(payload.get("OrderRef", "")),
            int(payload.get("FrontID") or 0) or None,
            int(payload.get("SessionID") or 0) or None,
        )
        reason = mapping.ctp_error_reason("CTP 撤单错误", error_id, error_msg)
        if order is None:
            logger.warning("收到无法匹配的撤单错误回报（source=%s）：%s data=%s", source, reason, payload)
            return
        if _is_benign_cancel_error(error_id, error_msg):
            logger.info(
                "订单 %s 撤单结果为已终结/不可撤（source=%s ErrorID=%s %s），状态保持 %s，不写 reject_reason",
                order.order_id,
                source,
                error_id,
                error_msg,
                order.status.value,
            )
            self._emit_order_record(order)
            return
        if not order.is_final:
            order.reject_reason = reason
            self._pending_cancel.discard(order.order_id)
            self._emit_order_record(order, reject_reason=reason)
        logger.warning("订单 %s 撤单失败（source=%s）：%s", order.order_id, source, reason)

    def _on_order(self, payload: dict[str, Any]) -> None:
        """委托回报 → 域订单状态机 + 订单投影（原在 spi 回调线程内，现移到父进程）。"""
        order_ref = str(payload.get("OrderRef", ""))
        order = self._match_order(
            order_ref,
            int(payload.get("FrontID") or 0) or None,
            int(payload.get("SessionID") or 0) or None,
        )
        if order is None:
            return
        raw_status = str(payload.get("OrderStatus", ""))
        # CTP OrderStatus=3（未成交不在队列）/5（未知）是过渡回报，
        # mapping 已将其映射为 SUBMITTED，不能再无条件 return——否则
        # 柜台 3/3（已接受）时本地永远停在 PENDING，周期对账报状态不一致。
        # 3/5 绝不能置 CANCELLED；真正撤单只认 OrderStatus=4。
        status = mapping.ctp_to_order_status(
            raw_status,
            str(payload.get("OrderSubmitStatus", "0")),
            pending_cancel=order.order_id in self._pending_cancel,
        )
        if status is OrderStatus.SUBMITTED and order.status is OrderStatus.PENDING:
            order.submit()
        elif status is OrderStatus.CANCELLED and not order.is_final:
            order.cancel()
        elif status is OrderStatus.REJECTED:
            # StatusMsg 为空也要落可读占位原因；若先前的空/占位
            # 原因收到带 StatusMsg 的回报，则升级为真实原因。
            reason = mapping.reject_reason_from_ctp(payload)
            if not order.is_final:
                order.reject(reason)
            elif order.status is OrderStatus.REJECTED and mapping.is_placeholder_reject_reason(order.reject_reason):
                order.reject_reason = reason
        if order.is_final:
            self._pending_cancel.discard(order.order_id)
        self._emit_order_record(order, payload)

    def _apply_trade_fill(self, order: Order, fill: dict[str, Any]) -> None:
        """把成交应用到订单状态机；失败只告警，绝不阻断成交发布/落库。

        竞态：撤单回报可能先于成交回报到达（order 已 CANCELLED），旧实现
        ``partial_fill`` 抛异常后整条 fill 丢失。成交落库与状态机解耦后，
        FillWriter 仍能按 trade_id 幂等落库并修正订单累计量（P1）。
        """
        try:
            qty = Decimal(str(fill.get("quantity", "0")))
            price = Decimal(str(fill.get("price", "0")))
            if qty > 0:
                order.partial_fill(Quantity(qty), price)
        except Exception as exc:  # noqa: BLE001 - 状态机异常不能吞掉成交
            logger.warning(
                "成交应用订单状态机失败（成交仍需落库）order_id=%s trade_id=%s: %s",
                order.order_id,
                fill.get("trade_id"),
                exc,
            )

    async def _on_trade(self, payload: dict[str, Any]) -> None:
        """成交回报 → 域订单部分成交（本笔量）+ 订单投影 + fill 发布。"""
        fill = mapping.ctp_trade_to_fill(payload)
        order = self._match_order(str(fill.get("order_ref", "")))
        if order is None:
            return
        self._apply_trade_fill(order, fill)
        self._emit_order_record(order)
        await self.bus.publish(
            "trade.fill",
            {
                "order_id": order.order_id,
                "status": str(order.status),
                "filled_quantity": str(order.filled_quantity),
                "avg_fill_price": str(order.avg_fill_price),
                "instance_id": order.instance_id,
                # R-23.4：补全合约/品种/开平/方向/本笔量，供策略运行时识别
                # 未登记 order_id 的手动/外部平仓；随后 **fill 覆盖（值一致）。
                "contract": str(fill.get("contract") or order.contract),
                "symbol": order.symbol,
                "direction": str(fill.get("direction") or order.direction),
                "offset": str(fill.get("offset") or order.offset),
                "quantity": str(fill.get("quantity", order.quantity)),
                "trade_id": str(fill.get("trade_id") or ""),
                "stop_loss_price": (
                    str(self._protective.get(order.order_id, {}).get("stop_loss_price"))
                    if self._protective.get(order.order_id, {}).get("stop_loss_price") is not None
                    else None
                ),
                "take_profit_price": (
                    str(self._protective.get(order.order_id, {}).get("take_profit_price"))
                    if self._protective.get(order.order_id, {}).get("take_profit_price") is not None
                    else None
                ),
                "trailing_mode": self._protective.get(order.order_id, {}).get("trailing_mode", "NONE"),
                "trail_distance": (
                    str(self._protective.get(order.order_id, {}).get("trail_distance"))
                    if self._protective.get(order.order_id, {}).get("trail_distance") is not None
                    else None
                ),
                **fill,
                # 账号隔离：FillWriter 要求成交必须带 account_id，
                # 缺失即 fail-closed 拒绝落库；这里以会话账号为准。
                "account_id": self.config.account_id,
            },
        )

    def _on_account(self, payload: dict[str, Any]) -> None:
        """资金快照回报（balance_snapshot 等待它）。

        Balance 缺失时保留上次已知值，不用 Available 冒充客户权益。
        """
        self._account = dict(payload)
        balance = payload.get("Balance")
        if balance not in (None, ""):
            self._balance = Decimal(str(balance))
        self._account_waiter.set()
