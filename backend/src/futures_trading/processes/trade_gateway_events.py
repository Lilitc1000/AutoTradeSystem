"""trade_gateway 事件/订单投影 mixin：订单记录队列、审计与限频日志。

从 ``processes/trade_gateway.py`` 拆出（LF7-E）。只迁移定义，方法体逐字
保留：订单生命周期投影队列消费、活动订单三件套恢复、超量/撤单审计、
风险事件落库与同一 key 日志限频、真实柜台拒单回执与风险/审计。不定义
``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ..common.risk_severity import RiskSeverity
from ..trading.application.execution import order_projection
from ..trading.application.execution.outbox_consumer_support import safe_publish_status
from ..trading.infrastructure.ctp.mapping import sanitize_ctp_text
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import AuditLog, Order, OrderOutbox, RiskEvent
from .trade_gateway_helpers import PROTECTIVE_LOG_INTERVAL_SECONDS
from .trade_gateway_support import GatewaySession

logger = logging.getLogger(__package__ + ".trade_gateway")

BROKER_REJECTED_RULE = "BROKER_REJECTED"
BROKER_REJECTED_AUDIT_ACTION = "order.broker_rejected"
BROKER_REJECTED_ERROR_CODE = "BROKER_REJECTED"
# 柜台拒单原因前缀：OnRtnOrder/快照占位与报单错误回调（本地原因不在此列）。
_CTP_REJECT_PREFIXES = ("CTP 拒单", "CTP 报单错误")
# 订单投影/通知/风险落库的预期失败类别：数据库、查询/通知超时与字段解析。
_REJECT_EVENT_FAILURES = (KeyError, OSError, RuntimeError, SQLAlchemyError, TypeError, ValueError)


class _EventsBase:
    logger: logging.Logger
    _stopping: bool
    _bus: Any
    _broker_reject_notified: set[str]
    _cancel_notified: set[str]
    _order_record_queue: asyncio.Queue[dict[str, Any]] | None
    _log_throttled_at: dict[str, float]


class EventsMixin(_EventsBase):
    def _record_order_projection(self, record: dict[str, Any]) -> None:
        """CtpTradeGateway 的订单记录回调 → 单写点队列（事件循环内调用）。"""
        if self._order_record_queue is not None:
            self._order_record_queue.put_nowait(record)

    def _record_overfill_event(self, detail: dict[str, Any]) -> None:
        """执行器发现超量时写 P0 风险事件（异步落库，不阻塞交易返回）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self._persist_overfill(detail), name="execution-overfill")

    async def _record_executor_cancel(self, order_id: str) -> None:
        """记录执行器自身追价撤单（INV-F10-24 来源辨识）。

        与用户 API 撤单的 ``order.cancel.request`` 区分：人工平仓 runner 只有
        看到 ``order.cancel.executor`` 才把零成交 CANCELLED 当作“执行器自身
        撤单”允许重试；两者都没有时按外部未知接管处理，不重报。
        标记失败只告警，runner 会保守转人工。
        """
        try:
            async with database.session() as session:
                session.add(
                    AuditLog(
                        action="order.cancel.executor",
                        actor="trade_gateway",
                        detail={"order_id": order_id, "source": "EXECUTOR_CHASE"},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 标记失败不得影响撤单/追单
            self.logger.warning("执行器撤单标记落库失败 order_id=%s: %s", order_id, exc)

    async def _persist_overfill(self, detail: dict[str, Any]) -> None:
        try:
            async with database.session() as session:
                session.add(
                    RiskEvent(
                        rule="ORDER_OVERFILL",
                        severity=RiskSeverity.CRITICAL,
                        instance_id=str(detail.get("instance_id") or "") or None,
                        detail={key: str(value) for key, value in detail.items()},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 风险事件失败不影响交易
            self.logger.warning("执行超量风险事件落库失败: %s", exc)

    async def _audit_account_runtime(self, account_id: int, action: str, detail: dict[str, Any]) -> None:
        """账号 active/retained 状态审计；落库失败只告警，不影响会话同步。"""
        try:
            async with database.session() as session:
                session.add(
                    AuditLog(
                        action=action,
                        actor="trade_gateway",
                        detail={"account_id": account_id, **detail},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 审计失败不得拖垮交易会话
            self.logger.warning("账号运行态审计落库失败 %s/%s: %s", action, account_id, exc)

    async def _persist_risk_event(
        self,
        rule: str,
        detail: dict[str, Any],
        *,
        severity: RiskSeverity = RiskSeverity.HIGH,
        instance_id: str | None = None,
    ) -> None:
        """写保护单/同步类风险事件；落库失败只告警，不影响交易链路。"""
        try:
            async with database.session() as session:
                session.add(
                    RiskEvent(
                        rule=rule,
                        severity=severity,
                        instance_id=str(instance_id) if instance_id else None,
                        detail={key: str(value) for key, value in detail.items()},
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 风险事件失败不影响交易
            self.logger.warning("风险事件落库失败 %s: %s", rule, exc)

    def _log_throttled(self, key: str, message: str, *args: Any, level: int = 20) -> None:
        """同一 key 的日志至少间隔 PROTECTIVE_LOG_INTERVAL_SECONDS。"""
        now = time.monotonic()
        last = self._log_throttled_at.get(key, 0.0)
        if now - last < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._log_throttled_at[key] = now
        self.logger.log(level, message, *args)

    async def _consume_order_records(self) -> None:
        """订单生命周期投影消费者（提交/挂单/成交/撤单/拒单落 PG orders）。"""
        queue = self._order_record_queue
        if queue is None:
            return
        while not self._stopping:
            record = await queue.get()
            await self._process_order_record(record)

    async def _process_order_record(self, record: dict[str, Any]) -> None:
        """单条订单记录：先落投影，成功后再识别真实柜台拒单（互不阻断）。"""
        try:
            await order_projection.persist_order_record(record)
        except _REJECT_EVENT_FAILURES as exc:
            self.logger.warning("订单投影落库失败 order_id=%s: %s", record.get("order_id"), exc)
            return
        try:
            await self._notify_broker_reject(record)
        except _REJECT_EVENT_FAILURES as exc:
            self.logger.warning("柜台拒单通知处理失败 order_id=%s: %s", record.get("order_id"), exc)
        try:
            await self._notify_order_cancelled(record)
        except _REJECT_EVENT_FAILURES as exc:
            self.logger.warning("订单撤销通知处理失败 order_id=%s: %s", record.get("order_id"), exc)

    async def _notify_broker_reject(self, record: dict[str, Any]) -> None:
        """真实柜台拒单 → 账号作用域回执 + BROKER_REJECTED 风险/审计。

        以落库后的订单行为准（有 order_ref 或明确 CTP 拒单原因）；本地
        reservation/guard 拒绝不重复提示。同 order_id 只通知一次；风险/审计
        落库失败只告警，不得阻断状态发布。
        """
        if str(record.get("status") or "").upper() != "REJECTED":
            return
        order_id = str(record.get("order_id") or "").strip()
        if not order_id:
            return
        async with database.session() as db_session:
            row = (await db_session.execute(select(Order).where(Order.order_id == order_id))).scalar_one_or_none()
        if row is None or str(row.status or "").upper() != "REJECTED":
            return
        if order_id in self._broker_reject_notified:
            return
        reason = sanitize_ctp_text(row.reject_reason or record.get("reject_reason"))
        order_ref = str(row.order_ref or record.get("order_ref") or "").strip()
        if reason == order_projection.RESERVATION_REASON or reason.startswith(
            order_projection.RESERVATION_REJECTED_PREFIX
        ):
            return
        if not order_ref and not reason.startswith(_CTP_REJECT_PREFIXES):
            return
        self._broker_reject_notified.add(order_id)

        msg = f"柜台拒绝报单：{reason or '柜台未提供原因'}；请核对限价/交易时段/资金/持仓后重新下单"
        account_id = int(row.account_id) if row.account_id is not None else None
        detail = {
            "account_id": account_id,
            "order_id": row.order_id,
            "instance_id": row.instance_id,
            "signal_id": row.signal_id,
            "contract": row.contract,
            "order_ref": order_ref or None,
            "reject_reason": reason or None,
        }
        try:
            await self._persist_broker_reject_events(row, detail)
        except _REJECT_EVENT_FAILURES as exc:
            self.logger.warning("柜台拒单风险/审计落库失败 order_id=%s: %s", order_id, exc)

        payload: dict[str, Any] = {
            "status": "REJECTED",
            "error_code": BROKER_REJECTED_ERROR_CODE,
            "code": BROKER_REJECTED_ERROR_CODE,
            "result_code": BROKER_REJECTED_ERROR_CODE,
            "instance_id": row.instance_id,
            "signal_id": row.signal_id,
            "account_id": account_id,
            "contract": row.contract,
            "order_id": row.order_id,
            "msg": msg,
            "error": msg,
            "reject_reason": reason or None,
        }
        self.logger.warning("真实柜台拒单 order_id=%s account_id=%s", row.order_id, account_id)
        await safe_publish_status(self._bus, payload, self.logger)

    async def _notify_order_cancelled(self, record: dict[str, Any]) -> None:
        """订单终态 CANCELLED → 发布 trade.order.status，供策略 intent 收敛。

        策略单被用户/系统撤单且未成交时，没有 trade.fill 可收敛 intent；
        CTP 订单回报落库后必须把带 order_id 的 CANCELLED 回执发给策略。
        同一 order_id 只通知一次；其它终态（FILLED 由成交链、REJECTED 由拒单链）
        不在此重复发布。
        """
        if str(record.get("status") or "").upper() != "CANCELLED":
            return
        order_id = str(record.get("order_id") or "").strip()
        if not order_id or order_id in self._cancel_notified:
            return
        async with database.session() as db_session:
            row = (await db_session.execute(select(Order).where(Order.order_id == order_id))).scalar_one_or_none()
        if row is None or str(row.status or "").upper() != "CANCELLED":
            return
        self._cancel_notified.add(order_id)
        account_id = int(row.account_id) if row.account_id is not None else None
        payload: dict[str, Any] = {
            "status": "CANCELLED",
            "contract": row.contract,
            "symbol": row.symbol,
            "instance_id": row.instance_id,
            "signal_id": row.signal_id,
            "account_id": account_id,
            "order_id": row.order_id,
            "filled": str(row.filled_quantity),
            "filled_quantity": str(row.filled_quantity),
            "requested": str(row.quantity),
            "msg": "订单已撤销",
        }
        await safe_publish_status(self._bus, payload, self.logger)

    async def _persist_broker_reject_events(self, row: Order, detail: dict[str, Any]) -> None:
        """同一事务写 BROKER_REJECTED 风险事件与 order.broker_rejected 审计。"""
        async with database.session() as db_session:
            db_session.add(
                RiskEvent(
                    rule=BROKER_REJECTED_RULE,
                    severity=RiskSeverity.HIGH,
                    instance_id=row.instance_id or None,
                    detail=detail,
                )
            )
            db_session.add(
                AuditLog(
                    action=BROKER_REJECTED_AUDIT_ACTION,
                    actor="trade_gateway",
                    detail=detail,
                )
            )

    async def _notify_expired_outbox(self, row: OrderOutbox) -> None:
        """人工单 outbox 到期且确认无订单行时发布 ORDER_EXPIRED 回执。

        PUBLISHED 行可能在 ACK 写回前已报入柜台；到期通知前必须查 orders，
        已有订单行（占位/已报/成交/本地拒绝）或查库失败时跳过，避免把
        “可能已报入”误报成“本次未报入柜台”诱发重复下单。
        """
        if str(row.command_type or "ORDER") != "ORDER":
            return
        if str(row.source or "") != "MANUAL" or str(row.instance_id or "") != "manual":
            return
        self.logger.warning(
            "人工单 outbox 到期，核对订单行 outbox_id=%s order_id=%s signal_id=%s",
            row.outbox_id,
            row.order_id,
            row.signal_id,
        )
        if row.account_id is None or not row.signal_id:
            return
        try:
            async with database.session() as db_session:
                existing_order = (
                    await db_session.execute(select(Order.id).where(Order.order_id == row.order_id).limit(1))
                ).scalar_one_or_none()
        except (OSError, RuntimeError, SQLAlchemyError) as exc:
            self.logger.warning(
                "人工单 outbox 到期但无法核对订单行，跳过 ORDER_EXPIRED 回执 outbox_id=%s order_id=%s: %s",
                row.outbox_id,
                row.order_id,
                exc,
            )
            return
        if existing_order is not None:
            self.logger.warning(
                "人工单 outbox 到期但已存在订单行，跳过 ORDER_EXPIRED 回执 outbox_id=%s order_id=%s",
                row.outbox_id,
                row.order_id,
            )
            return
        self.logger.warning(
            "人工单 outbox 到期且无订单行，发布 ORDER_EXPIRED 回执 outbox_id=%s order_id=%s",
            row.outbox_id,
            row.order_id,
        )
        await safe_publish_status(
            self._bus,
            {
                "contract": row.contract,
                "symbol": row.symbol,
                "instance_id": row.instance_id,
                "signal_id": row.signal_id,
                "account_id": row.account_id,
                "idempotency_key": row.idempotency_key,
                "order_id": row.order_id,
                "outbox_id": row.outbox_id,
                "batch_id": row.batch_id,
                "outbox_status": "EXPIRED",
                "status": "REJECTED",
                "error_code": "ORDER_EXPIRED",
                "code": "ORDER_EXPIRED",
                "result_code": "ORDER_EXPIRED",
                "msg": "拒绝执行：指令已过期（未在有效期内送达交易出口）",
                "error": "指令已超过 expires_at",
            },
            self.logger,
        )

    async def _refresh_session_orders(self, session: GatewaySession) -> None:
        """从 PG 恢复该账号活动订单的三件套映射（撤单前不再依赖纯内存）。"""
        async with database.session() as db_session:
            rows = (
                (
                    await db_session.execute(
                        select(Order).where(
                            Order.account_id == session.account_id,
                            Order.status.in_(("PENDING", "SUBMITTED", "PARTIAL")),
                            Order.order_ref.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
        payloads = [
            {
                "order_id": row.order_id,
                "idempotency_key": row.idempotency_key,
                "account_id": row.account_id,
                "instance_id": row.instance_id,
                "signal_id": row.signal_id,
                "contract": row.contract,
                "symbol": row.symbol,
                "direction": row.direction,
                "offset": row.offset,
                "quantity": str(row.quantity),
                "price_type": row.price_type,
                "limit_price": str(row.limit_price) if row.limit_price is not None else None,
                "status": row.status,
                "filled_quantity": str(row.filled_quantity),
                "avg_fill_price": (str(row.avg_fill_price) if row.avg_fill_price is not None else None),
                "reject_reason": row.reject_reason,
                "order_ref": row.order_ref,
                "front_id": row.front_id,
                "session_id": row.session_id,
                # 保护单参数随活动订单一起恢复，重启后成交仍能建 OCO。
                "stop_loss_price": (str(row.stop_loss_price) if row.stop_loss_price is not None else None),
                "take_profit_price": (str(row.take_profit_price) if row.take_profit_price is not None else None),
                "trailing_mode": row.trailing_mode,
                "trail_distance": (str(row.trail_distance) if row.trail_distance is not None else None),
            }
            for row in rows
        ]
        restore = getattr(session.gateway, "restore_orders", None)
        if restore is not None:
            restore(payloads)
