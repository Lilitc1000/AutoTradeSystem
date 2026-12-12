"""``IrRuntime`` 的配置/参数/指标 mixin（回测内存实现）。

从 ``strategy_ir_runtime`` 原样搬出初始化期使用的状态键、参数解析、指标
规格收集与序列键方法：规则 params > 顶层 params > schema.default
（INV-IR-09），指标系列键含 (symbol, tf, indicator, params)。mixin 不定义
``__init__``/``super()``；依赖属性与跨 mixin 方法在 ``_IrConfigBase``
类级声明。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping

from ....domain.strategy_contract import FLAT_STATE
from .strategy_ir_helpers import _indicator_refs
from .strategy_ir_types import _RuleState


class _IrConfigBase:
    _symbols: list[str]
    _rules: dict[str, dict[str, object]]
    _params_schema: dict[str, dict[str, object]]
    _top_params: dict[str, object]
    _states: dict[tuple[str, str], _RuleState]
    _state_key: Callable[..., tuple[str, str]]


class IrConfigMixin(_IrConfigBase):
    # ------------------------------------------------------------------ 内部工具
    def _state_key(self, symbol: str, rule_id: str) -> tuple[str, str]:
        return symbol, rule_id

    def _new_state(self, rule: dict[str, object], symbol: str, rule_id: str) -> _RuleState:
        machine = rule.get("state_machine")
        initial: str | None = None
        if isinstance(machine, dict):
            # 运行态空仓唯一为 FLAT；validator 已强制 initial=FLAT。
            initial = str(machine.get("initial") or "") or FLAT_STATE
        state = _RuleState(machine_state=initial)
        self._states[self._state_key(symbol, rule_id)] = state
        return state

    def _resolve_params(self, rule: dict[str, object]) -> dict[str, object]:
        resolved: dict[str, object] = {
            name: field_schema["default"]
            for name, field_schema in self._params_schema.items()
            if "default" in field_schema
        }
        resolved.update(self._top_params)
        rule_params = rule.get("params")
        if isinstance(rule_params, dict):
            resolved.update(rule_params)
        return resolved

    def _collect_indicator_specs(
        self,
    ) -> dict[tuple[str, str], list[tuple[str, dict[str, object]]]]:
        buckets: dict[tuple[str, str], dict[str, tuple[str, dict[str, object]]]] = {}
        for rule in self._rules.values():
            symbols = rule.get("symbols") or self._symbols
            trees: list[dict[str, object]] = []
            conditions = rule.get("conditions")
            if isinstance(conditions, dict):
                trees.append(conditions)
            machine = rule.get("state_machine")
            if isinstance(machine, dict):
                states = machine.get("states")
                if isinstance(states, dict):
                    for state in states.values():
                        if not isinstance(state, dict):
                            continue
                        transitions = state.get("on")
                        if not isinstance(transitions, list):
                            continue
                        for transition in transitions:
                            if isinstance(transition, dict) and isinstance(transition.get("when"), dict):
                                trees.append(transition["when"])
            refs: list[tuple[str, str, dict[str, object]]] = []
            for tree in trees:
                refs.extend(_indicator_refs(tree))
            for symbol in [str(item) for item in symbols] if isinstance(symbols, list) else self._symbols:
                for tf, name, params in refs:
                    bucket = buckets.setdefault((str(symbol), tf), {})
                    key = f"{name}:{json.dumps(params, sort_keys=True, default=str)}"
                    bucket.setdefault(key, (name, dict(params)))
        return {key: list(value.values()) for key, value in buckets.items()}

    @staticmethod
    def _series_key(symbol: str, tf: str, name: str, params: Mapping[str, object]) -> tuple[str, str, str]:
        return symbol, tf, f"{name}:{json.dumps(dict(params), sort_keys=True, default=str)}"
