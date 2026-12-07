"""``IrLiveRuntime`` 的快照导出/恢复/恢复完成 mixin（G-01-E3-A3）。"""

from __future__ import annotations

from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from ...common.errors import ValidationError
from .strategy_ir_runtime import IrOwnership
from .strategy_live_runtime_helpers import _latest_bar_source, _local_naive
from .strategy_live_runtime_types import (
    LIVE_KIND_IR,
    DecidedBar,
    LiveRuntimeSnapshot,
    SymbolStateSnapshot,
)

if TYPE_CHECKING:
    from .strategy_ir_runtime import IrIntent, _Position, _RuleState
    from .strategy_live_runtime_types import LateFill, LiveIntent, OwnershipView, _OrderLegs


class _IrSnapshotBase:
    instance_id: str
    _recovering: bool
    _pending: dict[tuple[str, str], IrIntent]
    _states: dict[tuple[str, str], _RuleState]
    _decided: dict[tuple[str, str, str], datetime]
    _decided_fingerprint: dict[tuple[str, str, str], tuple[object, ...]]
    _ownership: dict[str, IrOwnership]
    _seq: int
    _watermark: datetime | None
    _positions: dict[str, _Position]
    _exec_open_ts: dict[str, list[datetime]]
    _exec_bar_index: dict[str, int]
    _bar_blocked: dict[str, str]
    _bar_sources: OrderedDict[tuple[str, str, datetime], str]
    _intent_records: dict[str, LiveIntent]
    _intent_objects: dict[str, IrIntent]
    _intent_revisions: dict[str, int]
    _intent_delivered: dict[str, int]
    _executed_qty: dict[str, Decimal]
    _order_legs: dict[str, _OrderLegs]
    _order_intent: dict[str, str]
    _order_ack_at: dict[str, datetime]
    _late_fills: list[LateFill]
    _live_exec_seen: set[tuple[str, datetime]]
    _rules: dict[str, dict[str, object]]
    @property
    def ownership_view(self) -> dict[str, OwnershipView]:
        raise NotImplementedError
    _emit: Callable[..., None]
    _new_state: Callable[..., _RuleState]


class IrSnapshotMixin(_IrSnapshotBase):
    # ---- 重启边界 ----
    def export_snapshot(self) -> LiveRuntimeSnapshot:
        states = []
        for (symbol, rule_id), state in self._states.items():
            last_source, last_ts = _latest_bar_source(self._bar_sources, symbol)
            states.append(
                SymbolStateSnapshot(
                    symbol=symbol,
                    rule_id=rule_id,
                    machine_state=state.machine_state,
                    phase=state.phase,
                    reason=state.reason,
                    last_bars=dict(state.last_bars),
                    cooldown=dict(state.cooldown),
                    data_gap=state.data_gap,
                    error_state=state.error_state,
                    last_condition=state.last_condition,
                    last_evaluated_by_tf=dict(state.last_evaluated_by_tf),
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
            instance_id=self.instance_id,
            kind=LIVE_KIND_IR,
            last_event_seq=self._seq,
            watermark=self._watermark,
            states=tuple(states),
            decided=decided,
            ownership=tuple(self.ownership_view.values()),
            recovering=self._recovering,
        )

    def restore_snapshot(self, snapshot: LiveRuntimeSnapshot) -> None:
        """恢复状态/ownership/去重水位；PENDING intent 与指标缓存不恢复。"""
        if snapshot.instance_id != self.instance_id or snapshot.kind != LIVE_KIND_IR:
            raise ValidationError("恢复快照与运行时实例/kind 不匹配")
        # C5：DB timestamptz 读出为 aware，运行时 bar/水位是 naive 本地时间；
        # 恢复边界统一换回本地 naive，避免 aware/naive 混比 TypeError。
        watermark = (
            _local_naive(snapshot.watermark) if snapshot.watermark is not None else None
        )
        if watermark is not None and (
            self._watermark is None or watermark > self._watermark
        ):
            self._watermark = watermark
        self._seq = snapshot.last_event_seq
        self._intent_records.clear()
        self._intent_objects.clear()
        self._intent_revisions.clear()
        self._intent_delivered.clear()
        self._executed_qty.clear()
        self._order_legs.clear()
        self._order_intent.clear()
        self._order_ack_at.clear()
        self._late_fills.clear()
        self._live_exec_seen.clear()
        self._states = {}
        for item in snapshot.states:
            rule = self._rules.get(item.rule_id)
            if rule is None:
                continue
            state = self._new_state(rule, item.symbol, item.rule_id)
            state.machine_state = item.machine_state
            state.phase = item.phase
            state.reason = item.reason
            state.last_bars = {
                tf: _local_naive(bar_ts) for tf, bar_ts in item.last_bars.items()
            }
            state.cooldown = dict(item.cooldown)
            state.data_gap = item.data_gap
            state.error_state = item.error_state
            state.last_condition = item.last_condition
            state.last_evaluated_by_tf = {
                tf: _local_naive(bar_ts)
                for tf, bar_ts in item.last_evaluated_by_tf.items()
            }
        for decided in snapshot.decided:
            bar_ts = _local_naive(decided.bar_ts)
            key = (decided.symbol, decided.timeframe, decided.rule_id)
            previous = self._decided.get(key)
            if previous is None or bar_ts > previous:
                self._decided[key] = bar_ts
        self._decided_fingerprint = {}
        self._ownership = {
            view.symbol: IrOwnership(
                rule_id=view.rule_id,
                contract=view.contract,
                direction=view.direction,
                opened_qty=view.opened_qty,
                remaining_qty=view.remaining_qty,
                acquired_at=_local_naive(view.acquired_at),
            )
            for view in snapshot.ownership
        }
        # PENDING 只活到下一根执行 bar；重启后不复活（INV-EX-02）。
        self._pending.clear()
        self._positions.clear()
        for symbol, opens in self._exec_open_ts.items():
            self._exec_bar_index[symbol] = (
                bisect_right(opens, watermark) if watermark is not None else 0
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

    def complete_recovery(self, ts: datetime | None = None) -> None:
        """历史重放/对账完成后解除恢复模式；未调用前 OPEN 一律拒绝。"""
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
