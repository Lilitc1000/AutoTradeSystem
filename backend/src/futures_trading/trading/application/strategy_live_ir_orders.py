"""``IrLiveRuntime`` 的订单身份/终态/过期/拒单 mixin（G-01-E3-A4）。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from ...common.types import ZERO
from .strategy_ir_runtime import IrIntent
from .strategy_live_runtime_types import (
    TERMINAL_INTENT_STATUSES,
    LateFill,
    LiveIntent,
    _OrderLegs,
)


class _IrOrdersBase:
    instance_id: str
    _intent_objects: dict[str, IrIntent]
    _intent_records: dict[str, LiveIntent]
    _intent_revisions: dict[str, int]
    _order_legs: dict[str, _OrderLegs]
    _order_intent: dict[str, str]
    _order_ack_at: dict[str, datetime]
    _late_fills: list[LateFill]
    _emit: Callable[..., None]
    _drop_pending: Callable[..., None]
    _order_ids_text: Callable[..., str | None]
    apply_execution_fill: Callable[..., LiveIntent | None]
    apply_execution_reject: Callable[..., LiveIntent | None]


class IrOrdersMixin(_IrOrdersBase):
    # ---- C2 订单回执（order_id 维度）----
    def attach_order(
        self, intent_key: str, order_id: str, *, ts: datetime
    ) -> LiveIntent | None:
        """登记 ``order_id → intent``（发布后立即调用，先落库再等回执）。"""
        intent = self._intent_objects.get(intent_key)
        if intent is None:
            return self._intent_records.get(intent_key)
        legs = self._order_legs.setdefault(intent_key, _OrderLegs())
        if legs.attach(order_id):
            self._order_intent[order_id] = intent_key
        self._order_ack_at[intent_key] = ts
        record = self._intent_records.get(intent_key)
        if record is not None:
            record = replace(record, order_ids=self._order_ids_text(intent_key))
            self._intent_records[intent_key] = record
            self._intent_revisions[intent_key] = (
                self._intent_revisions.get(intent_key, 0) + 1
            )
        return self._intent_records.get(intent_key)

    def order_intent_key(self, order_id: str) -> str | None:
        """``trade.fill.order_id`` → intent_key；未登记返回 None（不猜）。"""
        return self._order_intent.get(order_id)

    def apply_order_fill(
        self,
        intent_key: str,
        *,
        order_id: str,
        cumulative: Decimal,
        ts: datetime,
        complete: bool = False,
    ) -> LiveIntent | None:
        """按订单累计成交量回填；多腿报单先聚合到 intent 再应用。

        ``trade.fill.filled_quantity`` 是**该订单**累计量，而一个 intent 可能
        拆成平昨/平今两条订单；直接拿单腿累计当 intent 累计会少算另一腿。
        未登记的 order_id 不猜（返回原记录）。
        """
        legs = self._order_legs.get(intent_key)
        if legs is None or order_id not in legs.orders:
            return self._intent_records.get(intent_key)
        legs.set_filled(order_id, Decimal(cumulative))
        return self.apply_execution_fill(
            intent_key,
            quantity=legs.total(),
            ts=ts,
            complete=complete,
            order_id=order_id,
        )

    def apply_order_terminal(
        self,
        intent_key: str,
        *,
        status: str,
        cumulative: Decimal,
        ts: datetime,
        order_id: str | None = None,
        reason: str | None = None,
    ) -> LiveIntent | None:
        """订单终态回执：按腿记录终态，只有全部已下发腿终态才收敛 intent。

        单腿 CANCELLED/REJECTED 不再直接终结整个 intent（SHFE 平仓两腿可能
        一腿拒一腿成交）；无 ``order_id`` 的回执不按 intent 累计，只把
        EXECUTING 标 UNKNOWN，等待 ``trade.fill``/对账。``reason`` 仅用于
        全腿拒单收敛时保留柜台错误码（不改变状态机）。
        """
        normalized = str(status).upper()
        intent = self._intent_objects.get(intent_key)
        if intent is None:
            return self._intent_records.get(intent_key)
        legs = self._order_legs.get(intent_key)
        if not order_id or legs is None or order_id not in legs.orders:
            return self._mark_ack_without_order_id(intent, ts)
        if normalized == "FILLED" and Decimal(cumulative) <= ZERO:
            # FILLED 但缺累计成交量：不记该腿终态，避免把在途腿误判为
            # “全部终态且无仓”而提前终结；等 trade.fill/超时 UNKNOWN。
            return self._intent_records.get(intent_key)

        legs.set_filled(order_id, Decimal(cumulative))
        legs.mark_terminal(order_id, normalized)
        record = self.apply_execution_fill(
            intent_key,
            quantity=legs.total(),
            ts=ts,
            complete=False,
            order_id=order_id,
        )
        intent = self._intent_objects.get(intent_key)
        if intent is None or intent.status in TERMINAL_INTENT_STATUSES:
            # 累计量已满足或被并发回执终结：不再二次收敛。
            return record
        if not legs.all_terminal():
            # 还有腿在途：保持 EXECUTING/UNKNOWN，等下一腿终态。
            return record
        total = legs.total()
        if total >= intent.quantity:
            return record
        if total <= ZERO and legs.all_rejected():
            return self.apply_execution_reject(
                intent_key, reason=reason or "ORDER_REJECTED", ts=ts
            )
        return self._finish_unfilled(intent, "ORDER_CANCELLED", ts)

    def _mark_ack_without_order_id(
        self, intent: IrIntent, ts: datetime
    ) -> LiveIntent | None:
        """无 order_id 的状态回执：不累计成交，标 UNKNOWN 等待对账。"""
        if intent.status != "EXECUTING":
            return self._intent_records.get(intent.intent_key)
        intent.status = "UNKNOWN"
        self._emit(
            "INTENT_UNKNOWN",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            intent=intent,
            payload={
                "action": intent.action,
                "reason": "ORDER_STATUS_WITHOUT_ORDER_ID",
                "order_ids": self._order_ids_text(intent.intent_key),
            },
            reason="订单状态回执缺少 order_id，不按 intent 累计成交，等待 trade.fill/对账",
        )
        return self._intent_records.get(intent.intent_key)

    def drain_late_fills(self) -> list[LateFill]:
        """取出并清空迟到位回填记录（调用方写 audit/risk，不重复）。"""
        items = list(self._late_fills)
        self._late_fills.clear()
        return items

    def cancel_execution(
        self, intent_key: str, reason: str, *, ts: datetime
    ) -> LiveIntent | None:
        """报单前 fail-closed 取消（未发出任何订单）：EXECUTING → CANCELLED。"""
        intent = self._intent_objects.get(intent_key)
        if intent is None:
            return self._intent_records.get(intent_key)
        if intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return self._intent_records.get(intent_key)
        intent.status = "CANCELLED"
        self._drop_pending(intent)
        self._emit(
            "INTENT_CANCELLED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            intent=intent,
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
        )
        return self._intent_records.get(intent_key)

    def expire_order_acks(
        self, now: datetime, timeout_seconds: float
    ) -> tuple[LiveIntent, ...]:
        """EXECUTING 超过确认时限 → UNKNOWN（不再永久 EXECUTING）。

        LIMIT 挂单可能长期不成交；超时只把 intent 标为 UNKNOWN 并记录事件，
        不伪造成交、不释放 ownership。UNKNOWN 仍阻止重复开仓，迟到成交
        回执仍可推进为 EXECUTED。
        """
        expired: list[LiveIntent] = []
        for intent_key, intent in list(self._intent_objects.items()):
            if intent.status != "EXECUTING":
                continue
            since = self._order_ack_at.get(intent_key)
            if since is None or (now - since).total_seconds() < timeout_seconds:
                continue
            intent.status = "UNKNOWN"
            self._emit(
                "INTENT_UNKNOWN",
                ts=now,
                bar_close_ts=now,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                severity="WARNING",
                intent=intent,
                payload={
                    "action": intent.action,
                    "reason": "ORDER_ACK_TIMEOUT",
                    "timeout_seconds": timeout_seconds,
                    "order_ids": self._order_ids_text(intent_key),
                },
                reason="订单确认超时，状态置 UNKNOWN（等待迟到成交/人工核对）",
            )
            record = self._intent_records.get(intent_key)
            if record is not None:
                expired.append(record)
        return tuple(expired)

    def _finish_unfilled(
        self, intent: IrIntent, reason: str, ts: datetime
    ) -> LiveIntent | None:
        """部分成交/未成交订单被撤/拒后的终态：已成交部分保留，intent 终结。"""
        if intent.status in ("EXECUTED", "CANCELLED", "REJECTED", "SUPERSEDED"):
            return self._intent_records.get(intent.intent_key)
        intent.status = "CANCELLED"
        self._drop_pending(intent)
        self._emit(
            "INTENT_CANCELLED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            intent=intent,
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
        )
        return self._intent_records.get(intent.intent_key)

    def _order_ids_text(self, intent_key: str) -> str | None:
        legs = self._order_legs.get(intent_key)
        return ",".join(legs.orders) if legs and legs.orders else None

    def apply_execution_reject(
        self, intent_key: str, *, reason: str, ts: datetime
    ) -> LiveIntent | None:
        """柜台/风控拒绝：intent → REJECTED，写状态事件（不重试）。"""
        intent = self._intent_objects.get(intent_key)
        if intent is None:
            return self._intent_records.get(intent_key)
        if intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return self._intent_records.get(intent_key)
        intent.status = "REJECTED"
        self._drop_pending(intent)
        self._emit(
            "INTENT_REJECTED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            intent=intent,
            payload={
                "action": intent.action,
                "error_code": reason,
                "intent_key": intent.intent_key,
            },
            reason=reason,
        )
        return self._intent_records.get(intent_key)


