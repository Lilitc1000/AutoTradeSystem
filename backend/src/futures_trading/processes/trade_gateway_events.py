"""trade_gateway 事件/订单投影 mixin：订单记录队列、审计与限频日志。

从 ``processes/trade_gateway.py`` 拆出（LF7-E）。只迁移定义，方法体逐字
保留：订单生命周期投影队列消费、活动订单三件套恢复、超量/撤单审计、
风险事件落库与同一 key 日志限频。不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from sqlalchemy import select

from ..common.risk_severity import RiskSeverity
from ..trading.application.execution.order_projection import persist_order_record
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import AuditLog, Order, RiskEvent
from .trade_gateway_helpers import PROTECTIVE_LOG_INTERVAL_SECONDS
from .trade_gateway_support import GatewaySession

logger = logging.getLogger(__package__ + ".trade_gateway")


class _EventsBase:
    logger: logging.Logger
    _stopping: bool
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
            try:
                await persist_order_record(record)
            except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮出口
                self.logger.warning("订单投影落库失败 order_id=%s: %s", record.get("order_id"), exc)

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
