"""``LiveIntentBook`` 的成交/ownership/外部平仓 mixin。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal

from .....common.types import ZERO
from .strategy_live_external_close import ExternalCloseFillsMixin
from .strategy_live_runtime_types import (
    TERMINAL_INTENT_STATUSES,
    LateFill,
    LiveIntent,
    OwnershipView,
    _BookEntry,
    _ExternalCloseLedger,
    _OwnershipState,
)


class _IntentFillsBase:
    _entries: dict[str, _BookEntry]
    _ownership: dict[str, _OwnershipState]
    _filled_qty: dict[str, Decimal]
    _late_fills: list[LateFill]
    _active: dict[tuple[str, str], str]
    _external_close: _ExternalCloseLedger
    _order_ack_at: dict[str, datetime]
    _emit: Callable[..., None]
    _set_status: Callable[..., LiveIntent]
    _live: bool
    cancel: Callable[..., LiveIntent | None]
    _released_ownership: list[OwnershipView]
    account_id: int | None
    execution_timeframe: str


class LiveIntentFillsMixin(ExternalCloseFillsMixin, _IntentFillsBase):
    def apply_fill(
        self,
        intent_key: str,
        *,
        ts: datetime,
        quantity: Decimal | None = None,
        complete: bool = True,
        late: bool = False,
        order_id: str | None = None,
    ) -> LiveIntent | None:
        """成交回执：按累计成交量幂等更新 intent/ownership；CLOSE 到 0 释放。

        ``late=True``（intent 已终态后的迟到成交）只回填 ownership，不改终态，
        并登记 ``LateFill`` 供调用方写审计/风险；累计水位单调去重。
        """
        entry = self._entries.get(intent_key)
        if entry is None:
            return None
        intent = entry.intent
        if intent.status in TERMINAL_INTENT_STATUSES:
            late = True
        elif intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return intent
        if not late:
            self._order_ack_at[entry.intent.intent_key] = ts
        cumulative = Decimal(quantity) if quantity is not None else intent.quantity
        if cumulative <= 0:
            return intent
        previous = self._filled_qty.get(intent_key, ZERO)
        delta = cumulative - previous
        if delta < ZERO:
            delta = ZERO
        if delta <= 0:
            return intent
        terminal = (not late) and (complete or cumulative >= intent.quantity)
        price_source = "gateway_fill" if self._live else "sandbox_fill"
        applied = self._apply_ownership_delta(
            intent,
            delta=delta,
            ts=ts,
            late=late,
            price_source=price_source,
        )
        self._filled_qty[intent_key] = max(previous + applied, cumulative) if late else previous + delta
        if applied > 0:
            if not late:
                intent = self._set_status(intent, "EXECUTED" if terminal else "EXECUTING")
            self._emit(
                "INTENT_EXECUTED",
                ts=ts,
                bar_close_ts=ts,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                severity="WARNING" if late else "INFO",
                payload={
                    "action": intent.action,
                    "quantity": str(applied),
                    "cumulative_quantity": str(cumulative),
                    "execution_price_source": price_source,
                    "late_fill": late,
                    "order_id": order_id,
                },
                reason=("intent 终态后的迟到成交已回填 ownership，需对账确认" if late else intent.reason),
                intent=intent,
            )
        if late:
            self._late_fills.append(
                LateFill(
                    intent_key=intent_key,
                    order_id=order_id,
                    action=intent.action,
                    symbol=intent.symbol,
                    delta=delta,
                    cumulative=cumulative,
                    ts=ts,
                )
            )
        if terminal:
            self._active.pop((intent.symbol, intent.rule_id), None)
        return self._entries[intent_key].intent

    def _apply_ownership_delta(
        self,
        intent: LiveIntent,
        *,
        delta: Decimal,
        ts: datetime,
        late: bool,
        price_source: str,
    ) -> Decimal:
        """按新增成交更新 ownership；迟到冲突不覆盖、不制造负持仓。"""
        if intent.action == "OPEN":
            ownership = self._ownership.get(intent.symbol)
            if ownership is not None and ownership.rule_id != intent.rule_id:
                self._emit(
                    "LATE_FILL_OWNERSHIP_CONFLICT",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    severity="ERROR",
                    payload={
                        "owner_rule": ownership.rule_id,
                        "quantity": str(delta),
                    },
                    reason="迟到成交的开仓归属与现有 owner 冲突，未覆盖，需人工对账",
                    intent=intent,
                )
                return ZERO
            if ownership is None:
                self._ownership[intent.symbol] = _OwnershipState(
                    symbol=intent.symbol,
                    contract=intent.contract,
                    rule_id=intent.rule_id,
                    direction=intent.direction,
                    opened_qty=delta,
                    remaining_qty=delta,
                    acquired_at=ts,
                )
                self._emit(
                    "OWNERSHIP_ACQUIRED",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    payload={
                        "contract": intent.contract,
                        "direction": intent.direction,
                        "quantity": str(delta),
                        "execution_price_source": price_source,
                    },
                    reason=intent.reason,
                    intent=intent,
                )
            else:
                ownership.opened_qty += delta
                ownership.remaining_qty += delta
            return delta
        ownership = self._ownership.get(intent.symbol)
        if ownership is None or ownership.rule_id != intent.rule_id:
            if late:
                self._emit(
                    "LATE_FILL_POSITION_MISSING",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    severity="ERROR",
                    payload={"quantity": str(delta)},
                    reason="迟到平仓成交到达时已无本规则归属，需人工对账",
                    intent=intent,
                )
                return ZERO
            self.cancel(intent.intent_key, "NO_POSITION", ts)
            return ZERO
        close_qty = min(delta, ownership.remaining_qty)
        if close_qty <= ZERO:
            if late:
                self._emit(
                    "LATE_FILL_POSITION_MISSING",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    severity="ERROR",
                    payload={"quantity": str(delta)},
                    reason="迟到平仓成交量超出剩余归属，需人工对账",
                    intent=intent,
                )
            return ZERO
        ownership.remaining_qty -= close_qty
        if ownership.remaining_qty <= ZERO:
            ownership.remaining_qty = ZERO
            self._released_ownership.append(
                OwnershipView(
                    symbol=ownership.symbol,
                    contract=ownership.contract,
                    rule_id=ownership.rule_id,
                    direction=ownership.direction,
                    opened_qty=ownership.opened_qty,
                    remaining_qty=ZERO,
                    acquired_at=ownership.acquired_at,
                )
            )
            self._ownership.pop(intent.symbol, None)
            self._emit(
                "OWNERSHIP_RELEASED",
                ts=ts,
                bar_close_ts=ts,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                payload={"release_reason": "FLAT", "contract": intent.contract},
                reason="平到 0 释放归属",
                intent=intent,
            )
        return close_qty

    def _external_close_binding(self) -> tuple[int | None, str]:
        return self.account_id, self.execution_timeframe

    def _external_close_ownership(self, key: str) -> _OwnershipState | None:
        return self._ownership.get(key)

    def _drop_external_close_ownership(self, key: str) -> None:
        self._ownership.pop(key, None)
