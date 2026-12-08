"""``LiveIntentBook`` 的订单回执/撤单/迟到成交/恢复 mixin（G-01-E3-A2）。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from .....common.types import ZERO
from .strategy_live_runtime_types import (
    TERMINAL_INTENT_STATUSES,
    LateFill,
    LiveIntent,
    OwnershipView,
    _BookEntry,
    _OrderLegs,
    _OwnershipState,
)


class _IntentOrdersBase:
    _entries: dict[str, _BookEntry]
    _ownership: dict[str, _OwnershipState]
    _order_legs: dict[str, _OrderLegs]
    _order_intent: dict[str, str]
    _order_ack_at: dict[str, datetime]
    _late_fills: list[LateFill]
    _active: dict[tuple[str, str], str]
    _cancelled_reasons: dict[str, int]
    _emit: Callable[..., None]
    _set_status: Callable[..., LiveIntent]
    _touch: Callable[..., None]
    apply_fill: Callable[..., LiveIntent | None]
    _finish_unfilled: Callable[..., LiveIntent | None]
    apply_reject: Callable[..., LiveIntent | None]


class LiveIntentOrdersMixin(_IntentOrdersBase):
    # ---- C2 订单回执（order_id 维度）----
    def attach_order(
        self, intent_key: str, order_id: str, *, ts: datetime
    ) -> LiveIntent | None:
        """登记 ``order_id → intent``（发布后立即调用，先落库再等回执）。"""
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        legs = self._order_legs.setdefault(intent_key, _OrderLegs())
        if legs.attach(order_id):
            self._order_intent[order_id] = intent_key
        self._order_ack_at[intent_key] = ts
        intent = replace(entry.intent, order_ids=self._order_ids_text(intent_key))
        self._entries[intent_key] = replace(entry, intent=intent)
        self._touch(intent)
        return self._entries[intent_key].intent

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

        未登记的 order_id 不猜；intent 终态后仍按累计水位去重回填 ownership。
        """
        legs = self._order_legs.get(intent_key)
        if legs is None or order_id not in legs.orders:
            return self._entries[intent_key].intent if intent_key in self._entries else None
        legs.set_filled(order_id, Decimal(cumulative))
        late = (
            self._entries[intent_key].intent.status in TERMINAL_INTENT_STATUSES
        )
        return self.apply_fill(
            intent_key,
            ts=ts,
            quantity=legs.total(),
            complete=complete,
            late=late,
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

        单腿 CANCELLED/REJECTED 不终结整个 intent；无 ``order_id`` 的回执不
        按 intent 累计，只把 EXECUTING 标 UNKNOWN 等 ``trade.fill``/对账。
        ``reason`` 仅用于全腿拒单收敛时保留柜台错误码。
        """
        normalized = str(status).upper()
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        legs = self._order_legs.get(intent_key)
        if not order_id or legs is None or order_id not in legs.orders:
            return self._mark_ack_without_order_id(entry.intent, ts)
        if normalized == "FILLED" and Decimal(cumulative) <= ZERO:
            # FILLED 缺累计成交量：不记终态，避免提前误判“全部腿完成”。
            return entry.intent
        legs.set_filled(order_id, Decimal(cumulative))
        legs.mark_terminal(order_id, normalized)
        late = entry.intent.status in TERMINAL_INTENT_STATUSES
        record = self.apply_fill(
            intent_key,
            ts=ts,
            quantity=legs.total(),
            complete=False,
            late=late,
            order_id=order_id,
        )
        current = self._entries.get(intent_key)
        if current is None or current.intent.status in TERMINAL_INTENT_STATUSES:
            return record
        if not legs.all_terminal():
            return record
        total = legs.total()
        if total >= current.intent.quantity:
            return record
        if total <= ZERO and legs.all_rejected():
            return self.apply_reject(
                intent_key, reason or "ORDER_REJECTED", ts=ts
            )
        return self._finish_unfilled(intent_key, "ORDER_CANCELLED", ts)

    def _order_ids_text(self, intent_key: str) -> str | None:
        legs = self._order_legs.get(intent_key)
        return ",".join(legs.orders) if legs and legs.orders else None

    def _mark_ack_without_order_id(
        self, intent: LiveIntent, ts: datetime
    ) -> LiveIntent | None:
        """无 order_id 的状态回执：不累计成交，标 UNKNOWN 等待对账。"""
        if intent.status != "EXECUTING":
            return self._entries[intent.intent_key].intent
        intent = self._set_status(intent, "UNKNOWN")
        self._emit(
            "INTENT_UNKNOWN",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            payload={
                "action": intent.action,
                "reason": "ORDER_STATUS_WITHOUT_ORDER_ID",
                "order_ids": self._order_ids_text(intent.intent_key),
            },
            reason="订单状态回执缺少 order_id，不按 intent 累计成交，等待 trade.fill/对账",
            intent=intent,
        )
        return self._entries[intent.intent_key].intent

    def drain_late_fills(self) -> list[LateFill]:
        """取出并清空迟到位回填记录（调用方写 audit/risk，不重复）。"""
        items = list(self._late_fills)
        self._late_fills.clear()
        return items

    def cancel_execution(
        self, intent_key: str, reason: str, *, ts: datetime
    ) -> LiveIntent | None:
        """报单前 fail-closed 取消（未发出任何订单）：EXECUTING → CANCELLED。"""
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        if entry.intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return entry.intent
        intent = self._set_status(
            entry.intent, "CANCELLED", cancel_reason=reason
        )
        self._active.pop((intent.symbol, intent.rule_id), None)
        self._cancelled_reasons[reason] = self._cancelled_reasons.get(reason, 0) + 1
        self._emit(
            "INTENT_CANCELLED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
            intent=intent,
        )
        return self._entries[intent_key].intent

    def expire_order_acks(
        self, now: datetime, timeout_seconds: float
    ) -> tuple[LiveIntent, ...]:
        """EXECUTING 超过确认时限 → UNKNOWN（不再永久 EXECUTING）。"""
        expired: list[LiveIntent] = []
        for intent_key, entry in list(self._entries.items()):
            if entry.intent.status != "EXECUTING":
                continue
            since = self._order_ack_at.get(intent_key)
            if since is None or (now - since).total_seconds() < timeout_seconds:
                continue
            intent = self._set_status(entry.intent, "UNKNOWN")
            self._emit(
                "INTENT_UNKNOWN",
                ts=now,
                bar_close_ts=now,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                severity="WARNING",
                payload={
                    "action": intent.action,
                    "reason": "ORDER_ACK_TIMEOUT",
                    "timeout_seconds": timeout_seconds,
                    "order_ids": self._order_ids_text(intent_key),
                },
                reason="订单确认超时，状态置 UNKNOWN（等待迟到成交/人工核对）",
                intent=intent,
            )
            expired.append(self._entries[intent_key].intent)
        return tuple(expired)

    def _finish_unfilled(
        self, intent_key: str, reason: str, ts: datetime
    ) -> LiveIntent | None:
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        if entry.intent.status in ("EXECUTED", "CANCELLED", "REJECTED", "SUPERSEDED"):
            return entry.intent
        intent = self._set_status(
            entry.intent, "CANCELLED", cancel_reason=reason
        )
        self._active.pop((intent.symbol, intent.rule_id), None)
        self._cancelled_reasons[reason] = self._cancelled_reasons.get(reason, 0) + 1
        self._emit(
            "INTENT_CANCELLED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
            intent=intent,
        )
        return self._entries[intent_key].intent

    def apply_reject(self, intent_key: str, reason: str, *, ts: datetime) -> LiveIntent | None:
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        if entry.intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return entry.intent
        intent = self._set_status(entry.intent, "REJECTED", error_code=reason)
        self._active.pop((intent.symbol, intent.rule_id), None)
        self._emit(
            "INTENT_REJECTED",
            ts=ts,
            bar_close_ts=ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            payload={
                "action": intent.action,
                "error_code": reason,
                "intent_key": intent_key,
            },
            reason=reason,
            intent=intent,
        )
        return intent

    def cancel(self, intent_key: str, reason: str, event_ts: datetime) -> LiveIntent | None:
        entry = self._entries.get(intent_key)
        if entry is None or entry.intent.status != "PENDING":
            return entry.intent if entry is not None else None
        intent = self._set_status(
            entry.intent, "CANCELLED", cancel_reason=reason
        )
        self._active.pop((intent.symbol, intent.rule_id), None)
        self._cancelled_reasons[reason] = self._cancelled_reasons.get(reason, 0) + 1
        self._emit(
            "INTENT_CANCELLED",
            ts=event_ts,
            bar_close_ts=event_ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            severity="WARNING",
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
            intent=intent,
        )
        return intent

    def cancel_pending_opens(
        self,
        reason: str,
        event_ts: datetime,
        *,
        symbol: str | None = None,
        contract: str | None = None,
    ) -> list[LiveIntent]:
        """取消 PENDING OPEN（DRAINING/链路不可用）；CLOSE 保留。

        ``symbol/contract`` 非空时只取消该合约（行情 per 合约阻断）。
        """
        cancelled: list[LiveIntent] = []
        for entry in list(self._entries.values()):
            intent = entry.intent
            if intent.status != "PENDING" or intent.action != "OPEN":
                continue
            if symbol is not None and intent.symbol != symbol:
                continue
            if contract is not None and intent.contract != contract:
                continue
            result = self.cancel(intent.intent_key, reason, event_ts)
            if result is not None:
                cancelled.append(result)
        return cancelled

    def finalize(self) -> None:
        """replay 结束：未到窗口的 PENDING 一律取消，不跨 bar 保留。"""
        for entry in list(self._entries.values()):
            if entry.intent.status != "PENDING":
                continue
            reason = (
                "EXECUTION_WINDOW_MISSED"
                if entry.handed_at is not None
                else "EXECUTION_BAR_MISSING"
            )
            self.cancel(
                entry.intent.intent_key,
                reason,
                entry.intent.execution_open_ts,
            )

    def restore_ownership(self, views: Sequence[OwnershipView]) -> None:
        """恢复只用 ownership 只读投影；不恢复 intent/持仓/指标。"""
        self._ownership = {
            view.symbol: _OwnershipState(
                symbol=view.symbol,
                contract=view.contract,
                rule_id=view.rule_id,
                direction=view.direction,
                opened_qty=view.opened_qty,
                remaining_qty=view.remaining_qty,
                acquired_at=view.acquired_at,
            )
            for view in views
        }
