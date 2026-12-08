"""``CodeLiveRuntime`` 的成交/订单/外部平仓/快照恢复 mixin（G-01-E3-A6）。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from .....common.errors import ValidationError
from .strategy_live_runtime_helpers import _latest_bar_source, _local_naive
from .strategy_live_runtime_types import (
    LIVE_KIND_CODE,
    DecidedBar,
    LateFill,
    LiveIntent,
    LiveRuntimeSnapshot,
    SymbolStateSnapshot,
)

if TYPE_CHECKING:
    from .strategy_live_intent_book import LiveIntentBook
    from .strategy_live_runtime_types import LiveRuntimeSpec


class _CodeFillsBase:
    spec: LiveRuntimeSpec
    _book: LiveIntentBook
    _states: dict[tuple[str, str], dict[str, object]]
    _decided: dict[tuple[str, str, str], datetime]
    _watermark: datetime | None
    _seq: int
    _live_exec_seen: set[tuple[str, datetime]]
    _bar_sources: Mapping[tuple[str, str, datetime], str]
    _bar_blocked: dict[str, str]
    _recovering: bool
    _emit: Callable[..., None]


class CodeFillsMixin(_CodeFillsBase):
    # ---- 外部执行回执（sandbox）----
    def apply_fill(
        self,
        intent_key: str,
        *,
        ts: datetime,
        quantity: Decimal | None = None,
        complete: bool = True,
    ) -> LiveIntent | None:
        return self._book.apply_fill(
            intent_key, ts=ts, quantity=quantity, complete=complete
        )

    def apply_reject(self, intent_key: str, reason: str, *, ts: datetime) -> LiveIntent | None:
        return self._book.apply_reject(intent_key, reason, ts=ts)

    def apply_execution_fill(
        self,
        intent_key: str,
        *,
        quantity: Decimal,
        ts: datetime,
        complete: bool = True,
    ) -> LiveIntent | None:
        return self._book.apply_fill(
            intent_key, ts=ts, quantity=quantity, complete=complete
        )

    def apply_execution_reject(
        self, intent_key: str, *, reason: str, ts: datetime
    ) -> LiveIntent | None:
        return self._book.apply_reject(intent_key, reason, ts=ts)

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
        """外部/手工平仓成交（未知 order_id）：按 symbol 扣减归属。"""
        return self._book.apply_external_close_fill(
            symbol,
            quantity,
            ts=ts,
            order_id=order_id,
            filled_quantity=filled_quantity,
            trade_id=trade_id,
            account_id=account_id,
        )

    # ---- C2 订单回执（order_id 维度）----
    def attach_order(
        self, intent_key: str, order_id: str, *, ts: datetime
    ) -> LiveIntent | None:
        return self._book.attach_order(intent_key, order_id, ts=ts)

    def order_intent_key(self, order_id: str) -> str | None:
        return self._book.order_intent_key(order_id)

    def apply_order_fill(
        self,
        intent_key: str,
        *,
        order_id: str,
        cumulative: Decimal,
        ts: datetime,
        complete: bool = False,
    ) -> LiveIntent | None:
        return self._book.apply_order_fill(
            intent_key,
            order_id=order_id,
            cumulative=cumulative,
            ts=ts,
            complete=complete,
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
        return self._book.apply_order_terminal(
            intent_key,
            status=status,
            cumulative=cumulative,
            ts=ts,
            order_id=order_id,
            reason=reason,
        )

    def cancel_execution(
        self, intent_key: str, reason: str, *, ts: datetime
    ) -> LiveIntent | None:
        return self._book.cancel_execution(intent_key, reason, ts=ts)

    def expire_order_acks(
        self, now: datetime, timeout_seconds: float
    ) -> tuple[LiveIntent, ...]:
        return self._book.expire_order_acks(now, timeout_seconds)

    def drain_late_fills(self) -> list[LateFill]:
        """取出并清空迟到位回填记录（调用方写 audit/risk，不重复）。"""
        return self._book.drain_late_fills()

    def request_cancel(self, symbol: str, rule_id: str, *, ts: datetime) -> LiveIntent | None:
        """sdk ``cancel`` 的 C1 入口：取消本规则本品种活动 PENDING intent。"""
        active = self._book.pending_intents
        for intent in active:
            if intent.symbol == symbol and intent.rule_id == rule_id:
                return self._book.cancel(intent.intent_key, "ACTION_CANCEL", ts)
        return None

    # ---- 重启边界 ----
    def export_snapshot(self) -> LiveRuntimeSnapshot:
        states = []
        for (symbol, rule_id), state in self._states.items():
            last_source, last_ts = _latest_bar_source(self._bar_sources, symbol)
            states.append(
                SymbolStateSnapshot(
                    symbol=symbol,
                    rule_id=rule_id,
                    phase=str(state.get("phase") or "") or None,
                    reason=str(state.get("reason") or "") or None,
                    data_gap=bool(state.get("data_gap", False)),
                    error_state=str(state.get("error_state") or "NORMAL"),
                    user_state=dict(state),
                    last_bar_source=last_source,
                    last_bar_ts=last_ts,
                    bar_blocked_reason=self._bar_blocked.get(symbol),
                )
            )
        decided = tuple(
            DecidedBar(symbol, tf, rule_id, bar_ts)
            for (symbol, tf, rule_id), bar_ts in self._decided.items()
        )
        return LiveRuntimeSnapshot(
            instance_id=self.spec.instance_id,
            kind=LIVE_KIND_CODE,
            last_event_seq=self._seq,
            watermark=self._watermark,
            states=tuple(states),
            decided=decided,
            ownership=tuple(self._book.ownership_view.values()),
            recovering=self._recovering,
        )

    def restore_snapshot(self, snapshot: LiveRuntimeSnapshot) -> None:
        """恢复用户 state/ownership/去重水位；intent 与行情缓存不恢复。"""
        if snapshot.instance_id != self.spec.instance_id or snapshot.kind != LIVE_KIND_CODE:
            raise ValidationError("恢复快照与运行时实例/kind 不匹配")
        # C5：DB timestamptz 读出为 aware；统一换回本地 naive 再比较/落内存。
        watermark = (
            _local_naive(snapshot.watermark) if snapshot.watermark is not None else None
        )
        if watermark is not None and (
            self._watermark is None or watermark > self._watermark
        ):
            self._watermark = watermark
        self._seq = snapshot.last_event_seq
        self._live_exec_seen.clear()
        self._states = {
            (item.symbol, item.rule_id): self._normalize_user_state(item.user_state)
            for item in snapshot.states
        }
        for decided in snapshot.decided:
            bar_ts = _local_naive(decided.bar_ts)
            key = (decided.symbol, decided.timeframe, decided.rule_id)
            previous = self._decided.get(key)
            if previous is None or bar_ts > previous:
                self._decided[key] = bar_ts
        self._book.restore_ownership(
            [
                replace(view, acquired_at=_local_naive(view.acquired_at))
                for view in snapshot.ownership
            ]
        )
        self._recovering = True
        if watermark is not None:
            self._emit(
                "RECOVERY_STARTED",
                ts=watermark,
                payload={
                    "last_event_seq": snapshot.last_event_seq,
                    "pending_intents_dropped": True,
                },
                reason="恢复快照只恢复状态/ownership/水位，不恢复 PENDING intent",
            )

    @staticmethod
    def _normalize_user_state(user_state: Mapping[str, object]) -> dict[str, object]:
        """用户 state 深拷贝；``last_bars`` 中的时间统一为本地 naive（C5）。"""
        state = dict(user_state)
        last_bars = state.get("last_bars")
        if isinstance(last_bars, Mapping):
            state["last_bars"] = {
                str(tf): _local_naive(ts) if isinstance(ts, datetime) else ts
                for tf, ts in last_bars.items()
            }
        return state

    def complete_recovery(self, ts: datetime | None = None) -> None:
        if not self._recovering:
            return
        self._recovering = False
        event_ts = _local_naive(ts) if ts is not None else self._watermark
        if event_ts is not None:
            self._emit(
                "RECOVERY_COMPLETED",
                ts=event_ts,
                payload={"last_event_seq": self._seq},
                reason="历史重放完成，允许重新开仓",
            )
