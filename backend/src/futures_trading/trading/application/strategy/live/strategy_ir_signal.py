"""``IrRuntime`` 的信号评估/状态机/事件 mixin（回测内存实现）。

从 ``strategy_ir_runtime`` 原样搬出 ``evaluate_on`` 评估入口、状态机迁移、
DATA_GAP 状态维护与事件落库：同一评估周期内成交先于信号、TRUE→FALSE
取消旧 OPEN、进入 FLAT/数据缺口取消 PENDING OPEN 等顺序逐字保留
（INV-RT-04、INV-EX-05）。mixin 不定义 ``__init__``/``super()``；
依赖属性与跨 mixin 方法在 ``_IrSignalBase`` 类级声明。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import cast

from .....common.market_data_dto import Bar
from ....domain.strategy_contract import FLAT_STATE, TIMEFRAME_MINUTES
from .strategy_ir_helpers import _fingerprint
from .strategy_ir_types import (
    FALSE,
    TRUE,
    UNKNOWN,
    ConditionResult,
    IrEvent,
    IrIntent,
    _RuleState,
)

_TF_BY_MINUTES: dict[int, str] = {minutes: tf for tf, minutes in TIMEFRAME_MINUTES.items()}


class _IrSignalBase:
    _rules: dict[str, dict[str, object]]
    _symbols: list[str]
    _states: dict[tuple[str, str], _RuleState]
    _rule_params: dict[str, dict[str, object]]
    _decided: dict[tuple[str, str, str], datetime]
    _decided_fingerprint: dict[tuple[str, str, str], tuple[object, ...]]
    _pending: dict[tuple[str, str], IrIntent]
    _events: list[IrEvent]
    _seq: int
    _last_event_ts: datetime | None
    _state_key: Callable[..., tuple[str, str]]
    _new_state: Callable[..., _RuleState]
    evaluate_condition: Callable[..., ConditionResult]
    _record_lookahead: Callable[..., None]
    _cancel_pending_open: Callable[..., None]
    _execute_actions: Callable[..., bool]


class IrSignalMixin(_IrSignalBase):
    def _drop_pending(self, intent: IrIntent) -> None:
        """仅当当前 pending 仍是该 intent 时移除；防止旧 intent 误删新 intent。"""
        key = (intent.symbol, intent.rule_id)
        if self._pending.get(key) is intent:
            self._pending.pop(key, None)

    # ------------------------------------------------------------------ 信号评估
    def on_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """``evaluate_on`` 周期闭合：求值条件/状态机并产生 intent。"""
        if bar.final is not True:
            return
        rule = self._rules.get(rule_id)
        if rule is None or not bool(rule.get("enabled", True)):
            return
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        evaluate_on_value = rule.get("evaluate_on")
        evaluate_on = [str(item) for item in evaluate_on_value] if isinstance(evaluate_on_value, list) else []
        if tf is None or tf not in evaluate_on:
            return
        symbol = bar.symbol
        rule_symbols_value = rule.get("symbols")
        rule_symbols = (
            [str(item) for item in rule_symbols_value] if isinstance(rule_symbols_value, list) else self._symbols
        )
        if symbol not in rule_symbols:
            return
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        decided_key = (symbol, tf, rule_id)
        previous = self._decided.get(decided_key)
        if previous is not None and bar.ts <= previous:
            return
        self._decided[decided_key] = bar.ts
        self._decided_fingerprint[decided_key] = _fingerprint(bar)
        state = self._states.get(self._state_key(symbol, rule_id)) or self._new_state(rule, symbol, rule_id)
        state.last_bars[tf] = bar.ts
        state.last_evaluated_by_tf[tf] = bar.ts
        rule_params = self._rule_params.get(rule_id, {})
        result = self.evaluate_condition(
            cast("Mapping[str, object]", rule["conditions"]),
            symbol,
            close_ts,
            rule_params=rule_params,
        )
        self._record_lookahead(close_ts, symbol, rule_id, tf, result.used_bars)
        self._update_data_gap(state, symbol, rule_id, tf, close_ts, result.data_gap)
        previous_condition = state.last_condition
        state.last_condition = result.value
        if result.value == FALSE and previous_condition == TRUE:
            # INV-EX-05：同一评估周期的信号由 TRUE 转为 FALSE，旧 OPEN intent
            # 立即失效；CLOSE 必须保留（退出/减仓路径不受影响）。
            self._cancel_pending_open(
                symbol,
                rule_id,
                "SIGNAL_INVALIDATED",
                close_ts,
                timeframe=tf,
            )
        if result.value == TRUE and previous_condition != TRUE:
            self._emit(
                "CONDITION_TRUE",
                ts=close_ts,
                bar_close_ts=close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                payload={"condition": TRUE},
                reason=state.reason,
            )
        if result.value == UNKNOWN:
            return

        trade_taken = False
        machine = rule.get("state_machine")
        if isinstance(machine, dict):
            trade_taken = self._run_state_machine(machine, state, rule, symbol, bar, tf, close_ts, rule_params)
        if result.value == TRUE:
            actions = rule.get("actions") or []
            if isinstance(actions, list):
                trade_taken = self._execute_actions(
                    [dict(action) for action in actions],
                    state,
                    rule,
                    symbol,
                    bar,
                    tf,
                    close_ts,
                    trade_taken,
                )

    def _run_state_machine(
        self,
        machine: Mapping[str, object],
        state: _RuleState,
        rule: dict[str, object],
        symbol: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
        rule_params: Mapping[str, object],
    ) -> bool:
        states = machine.get("states")
        if not isinstance(states, dict):
            return False
        initial = str(machine.get("initial") or "") or FLAT_STATE
        current = state.machine_state or initial
        if current not in states:
            state.error_state = "ERROR"
            self._emit(
                "STATE_INVALID",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=str(rule["id"]),
                timeframe=tf,
                severity="ERROR",
                payload={"machine_state": current},
                reason="当前状态不在 IR 声明中",
            )
            return False
        transitions = states[current].get("on") if isinstance(states[current], dict) else None
        if not isinstance(transitions, list):
            return False
        trade_taken = False
        for transition in transitions:
            if not isinstance(transition, dict):
                continue
            condition = transition.get("when")
            if not isinstance(condition, dict):
                continue
            result = self.evaluate_condition(condition, symbol, event_ts, rule_params=rule_params)
            self._record_lookahead(event_ts, symbol, str(rule["id"]), tf, result.used_bars)
            if result.value != TRUE:
                continue
            target = str(transition.get("to") or "")
            previous = state.machine_state or initial
            state.machine_state = target
            self._emit(
                "STATE_TRANSITION",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=str(rule["id"]),
                timeframe=tf,
                payload={"from": previous, "to": target, "reason": state.reason},
                reason=state.reason,
            )
            actions = transition.get("actions") or []
            if isinstance(actions, list):
                trade_taken = self._execute_actions(
                    [dict(action) for action in actions],
                    state,
                    rule,
                    symbol,
                    bar,
                    tf,
                    event_ts,
                    trade_taken,
                )
            if target == FLAT_STATE:
                # INV-EX-05：进入 FLAT（运行态唯一空仓状态）时本规则本品种的
                # PENDING OPEN 立即取消；CLOSE 保留，避免退出路径无法减仓。
                self._cancel_pending_open(
                    symbol,
                    str(rule["id"]),
                    "STATE_EXIT",
                    event_ts,
                )
            break
        return trade_taken

    # ------------------------------------------------------------------ 状态/事件
    def _update_data_gap(
        self,
        state: _RuleState,
        symbol: str,
        rule_id: str,
        tf: str,
        event_ts: datetime,
        gap: bool,
    ) -> None:
        if gap and not state.data_gap:
            state.data_gap = True
            state.error_state = "DATA_GAP"
            self._emit(
                "DATA_GAP",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={"error_state": "DATA_GAP"},
                reason="最近闭合 bar 超过 stale_gap，条件返回 UNKNOWN",
            )
            # INV-EX-05：数据缺口转为 True 时取消本 (symbol, rule) 的 PENDING
            # OPEN；恢复后重新评估，旧 intent 不复活，CLOSE 保留。
            self._cancel_pending_open(symbol, rule_id, "DATA_GAP", event_ts)
        elif not gap and state.data_gap:
            state.data_gap = False
            state.error_state = "NORMAL"
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                payload={"error_state": "NORMAL"},
                reason="数据缺口恢复",
            )

    def _emit(
        self,
        event_type: str,
        *,
        ts: datetime,
        bar_close_ts: datetime | None = None,
        symbol: str | None = None,
        rule_id: str | None = None,
        timeframe: str | None = None,
        severity: str = "INFO",
        payload: dict[str, object] | None = None,
        reason: str | None = None,
        intent: IrIntent | None = None,
    ) -> None:
        self._seq += 1
        state = self._states.get(self._state_key(symbol, rule_id)) if symbol and rule_id else None
        self._events.append(
            IrEvent(
                seq=self._seq,
                event_type=event_type,
                severity=severity,
                ts=ts,
                bar_close_ts=bar_close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=timeframe,
                machine_state=state.machine_state if state is not None else None,
                phase=state.phase if state is not None else None,
                intent_id=intent.intent_id if intent is not None else None,
                intent_status=intent.status if intent is not None else None,
                payload=dict(payload or {}),
                reason=reason,
            )
        )
        self._last_event_ts = ts
