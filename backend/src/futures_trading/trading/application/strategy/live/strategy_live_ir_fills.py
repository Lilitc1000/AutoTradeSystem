"""``IrLiveRuntime`` 的成交回填/ownership/外部平仓 mixin（G-01-E3-A4）。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from .....common.types import ZERO
from .strategy_ir_runtime import IrIntent, IrOwnership
from .strategy_live_runtime_types import (
    TERMINAL_INTENT_STATUSES,
    LateFill,
    LiveIntent,
    OwnershipView,
    _ExternalCloseLedger,
    _OrderLegs,
)

if TYPE_CHECKING:
    from .strategy_live_runtime_types import LiveRuntimeSpec


class _IrFillsBase:
    spec: LiveRuntimeSpec
    instance_id: str
    _intent_objects: dict[str, IrIntent]
    _intent_records: dict[str, LiveIntent]
    _intent_revisions: dict[str, int]
    _executed_qty: dict[str, Decimal]
    _ownership: dict[str, IrOwnership]
    _execution_tf: str
    _released_ownership: list[OwnershipView]
    _order_legs: dict[str, _OrderLegs]
    _order_ack_at: dict[str, datetime]
    _late_fills: list[LateFill]
    _external_close: _ExternalCloseLedger
    _emit: Callable[..., None]
    _cancel: Callable[..., None]
    _drop_pending: Callable[..., None]
    _order_ids_text: Callable[..., str | None]


class IrFillsMixin(_IrFillsBase):
    def apply_execution_fill(
        self,
        intent_key: str,
        *,
        quantity: Decimal,
        ts: datetime,
        complete: bool = True,
        order_id: str | None = None,
    ) -> LiveIntent | None:
        """成交回执：按累计成交量幂等更新 intent 与 ownership。

        ``quantity`` 是订单累计成交量（trade.order.status.filled）；同一回执
        重投不会重复增加归属。OPEN 首次成交建立 ownership；CLOSE 平到 0
        立即释放（FLAT）。未完成成交保持 ``EXECUTING``，继续等待回执；
        ``UNKNOWN``（超时未确认）仍接受迟到成交回填，不丢失真实成交。

        **终态后迟到成交**（C2）：intent 已 EXECUTED/CANCELLED/REJECTED 时仍
        接受按 order_id 的回填（只改 ownership，不改 intent 终态），并记录
        ``LateFill`` 供调用方写审计/风险；``_executed_qty`` 单调去重，重复
        回执不会重复回填。
        """
        intent = self._intent_objects.get(intent_key)
        if intent is None:
            return self._intent_records.get(intent_key)
        late = intent.status in TERMINAL_INTENT_STATUSES
        if not late and intent.status not in ("PENDING", "EXECUTING", "UNKNOWN"):
            return self._intent_records.get(intent_key)
        if not late:
            self._order_ack_at[intent_key] = ts
        cumulative = Decimal(quantity)
        if cumulative < ZERO:
            return self._intent_records.get(intent_key)
        previous = self._executed_qty.get(intent_key, ZERO)
        delta = cumulative - previous
        if delta < ZERO:
            delta = ZERO
        terminal = (not late) and (complete or cumulative >= intent.quantity)
        if not late:
            intent.status = "EXECUTED" if terminal else "EXECUTING"
        if delta > ZERO:
            applied = self._apply_ownership_delta(
                intent, delta=delta, ts=ts, late=late
            )
            # 迟到路径把未应用的缺口也推进水位：缺口已发风险事件，重复回执
            # 不得再次告警/重复记账。
            self._executed_qty[intent_key] = (
                max(previous + applied, cumulative)
                if late
                else previous + delta
            )
            if applied > ZERO:
                self._emit(
                    "INTENT_EXECUTED",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=intent.symbol,
                    rule_id=intent.rule_id,
                    timeframe=intent.signal_timeframe,
                    intent=intent,
                    severity="WARNING" if late else "INFO",
                    payload={
                        "action": intent.action,
                        "quantity": str(applied),
                        "cumulative_quantity": str(cumulative),
                        "execution_price_source": "gateway_fill",
                        "late_fill": late,
                        "order_id": order_id,
                    },
                    reason=(
                        "intent 终态后的迟到成交已回填 ownership，需对账确认"
                        if late
                        else intent.reason
                    ),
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
            self._drop_pending(intent)
        # 无论是否新增成交都刷新快照（重复 FILLED / 状态推进也要可落库）。
        previous_record = self._intent_records.get(intent_key)
        record = LiveIntent.from_ir(
            intent,
            instance_id=self.instance_id,
            account_id=self.spec.account_id,
            cancel_reason=previous_record.cancel_reason if previous_record else None,
            error_code=previous_record.error_code if previous_record else None,
            order_ids=self._order_ids_text(intent_key),
        )
        self._intent_records[intent.intent_key] = record
        self._intent_revisions[intent.intent_key] = (
            self._intent_revisions.get(intent.intent_key, 0) + 1
        )
        return self._intent_records.get(intent_key)

    def _apply_ownership_delta(
        self, intent: IrIntent, *, delta: Decimal, ts: datetime, late: bool
    ) -> Decimal:
        """把本笔新增成交应用到 ownership；返回实际应用量。

        迟到开仓若 ownership 已属于其它 rule，不覆盖（否则会偷走别人的持仓
        归属），只发风险事件；迟到平仓若 ownership 已释放，按缺口发风险事件，
        不制造负持仓，也不反向修改已终结的 intent。
        """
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
                    intent=intent,
                    severity="ERROR",
                    payload={
                        "owner_rule": ownership.rule_id,
                        "quantity": str(delta),
                        "order_ids": self._order_ids_text(intent.intent_key),
                    },
                    reason="迟到成交的开仓归属与现有 owner 冲突，未覆盖，需人工对账",
                )
                return ZERO
            if ownership is None:
                self._ownership[intent.symbol] = IrOwnership(
                    rule_id=intent.rule_id,
                    contract=intent.contract,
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
                    intent=intent,
                    payload={
                        "contract": intent.contract,
                        "direction": intent.direction,
                        "quantity": str(delta),
                        "execution_price_source": "gateway_fill",
                    },
                    reason=intent.reason,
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
                    intent=intent,
                    severity="ERROR",
                    payload={
                        "quantity": str(delta),
                        "order_ids": self._order_ids_text(intent.intent_key),
                    },
                    reason="迟到平仓成交到达时已无本规则归属，需人工对账",
                )
                return ZERO
            self._cancel(intent, "NO_POSITION", ts)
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
                    intent=intent,
                    severity="ERROR",
                    payload={"quantity": str(delta)},
                    reason="迟到平仓成交量超出剩余归属，需人工对账",
                )
            return ZERO
        ownership.remaining_qty -= close_qty
        if ownership.remaining_qty <= ZERO:
            ownership.remaining_qty = ZERO
            ownership.released_at = ts
            ownership.release_reason = "FLAT"
            released = OwnershipView(
                symbol=intent.symbol,
                contract=ownership.contract,
                rule_id=ownership.rule_id,
                direction=ownership.direction,
                opened_qty=ownership.opened_qty,
                remaining_qty=ZERO,
                acquired_at=ownership.acquired_at,
            )
            self._released_ownership.append(released)
            self._ownership.pop(intent.symbol, None)
            self._emit(
                "OWNERSHIP_RELEASED",
                ts=ts,
                bar_close_ts=ts,
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                intent=intent,
                payload={
                    "release_reason": "FLAT",
                    "contract": intent.contract,
                },
                reason="平到 0 释放归属",
            )
        return close_qty

    def apply_external_close_fill(
        self,
        symbol: str,
        quantity: Decimal,
        *,
        ts: datetime,
        order_id: str,
        filled_quantity: Decimal | None = None,
        trade_id: str | None = None,
        account_id: int | None = None,
    ) -> bool:
        """外部/手工平仓成交（未知 order_id）按 symbol 减少归属。

        只减不增：无归属或非正数量直接返回 ``False``（不制造负持仓、不发假
        事件）；成交大于剩余归属时截断到剩余量，平到 0 时以 ``FLAT`` 释放并
        写 ``OWNERSHIP_RELEASED``，部分平仓写 ``OWNERSHIP_REDUCED`` 保证
        seq/version 前进且可观测。

        去重：优先按 ``filled_quantity``（订单累计量）+ ``order_id`` 只应用
        增量；累计量缺失时按 ``trade_id``（缺失退回 ``order_id``）去重。
        ``account_id`` 已由调用方 fail-closed 校验；这里再做一次防御，绑定
        账号存在时缺失或不一致都拒绝。返回是否有归属变化（调用方据此 flush）。
        """
        bound = self.spec.account_id
        if bound is not None:
            if account_id is None:
                return False
            try:
                if int(account_id) != int(bound):
                    return False
            except (TypeError, ValueError):
                return False
        ownership = self._ownership.get(str(symbol))
        qty = Decimal(quantity)
        if ownership is None or qty <= ZERO:
            return False
        delta = self._external_close.next_delta(
            order_id=order_id,
            quantity=qty,
            filled_quantity=filled_quantity,
            trade_id=trade_id,
        )
        if delta <= ZERO:
            return False
        previous = ownership.remaining_qty
        applied = min(delta, previous)
        if applied <= ZERO:
            return False
        ownership.remaining_qty = previous - applied
        if ownership.remaining_qty > ZERO:
            self._emit(
                "OWNERSHIP_REDUCED",
                ts=ts,
                bar_close_ts=ts,
                symbol=str(symbol),
                rule_id=ownership.rule_id,
                timeframe=self._execution_tf,
                payload={
                    "contract": ownership.contract,
                    "external": True,
                    "order_id": order_id,
                    "trade_id": trade_id,
                    "quantity": str(applied),
                    "remaining_before": str(previous),
                    "remaining_after": str(ownership.remaining_qty),
                },
                reason="外部/手工平仓成交，减少归属",
            )
            return True
        ownership.remaining_qty = ZERO
        ownership.released_at = ts
        ownership.release_reason = "FLAT"
        self._released_ownership.append(
            OwnershipView(
                symbol=str(symbol),
                contract=ownership.contract,
                rule_id=ownership.rule_id,
                direction=ownership.direction,
                opened_qty=ownership.opened_qty,
                remaining_qty=ZERO,
                acquired_at=ownership.acquired_at,
            )
        )
        self._ownership.pop(str(symbol), None)
        self._emit(
            "OWNERSHIP_RELEASED",
            ts=ts,
            bar_close_ts=ts,
            symbol=str(symbol),
            rule_id=ownership.rule_id,
            timeframe=self._execution_tf,
            payload={
                "release_reason": "FLAT",
                "contract": ownership.contract,
                "external": True,
                "order_id": order_id,
                "trade_id": trade_id,
                "quantity": str(applied),
                "remaining_before": str(previous),
                "remaining_after": str(ZERO),
            },
            reason="外部/手工平仓成交平到 0，释放归属",
        )
        return True

