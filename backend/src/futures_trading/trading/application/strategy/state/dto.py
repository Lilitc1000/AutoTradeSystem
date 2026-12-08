"""策略状态/实例展示共用 DTO 纯函数（G-01-E3-B1）。

从 ``strategy_service`` 下沉的规则动作类型、实例品种与符号去重 helper；
被策略详情 DTO 与后续状态 payload 共用，零 I/O。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ....infrastructure.persistence.models import StrategyInstance


def rule_action_types(rule: dict[str, Any]) -> list[str]:
    """规则动作类型（顶层 + 状态机转移），去重保持声明顺序；只给摘要展示。"""
    types: list[str] = []
    raw_actions: list[Any] = []
    actions_value = rule.get("actions")
    if isinstance(actions_value, list):
        raw_actions = actions_value
    for action in raw_actions:
        if isinstance(action, dict) and isinstance(action.get("type"), str):
            types.append(str(action["type"]))
    state_machine = rule.get("state_machine")
    states: dict[str, Any] | None = None
    if isinstance(state_machine, dict):
        raw_states = state_machine.get("states")
        if isinstance(raw_states, dict):
            states = raw_states
    if states is not None:
        for state in states.values():
            if not isinstance(state, dict):
                continue
            transitions = state.get("on")
            if not isinstance(transitions, list):
                continue
            for transition in transitions:
                if not isinstance(transition, dict):
                    continue
                actions = transition.get("actions")
                if not isinstance(actions, list):
                    continue
                for action in actions:
                    if isinstance(action, dict) and isinstance(action.get("type"), str):
                        types.append(str(action["type"]))
    return list(dict.fromkeys(types))


def instance_universe(row: StrategyInstance) -> list[str]:
    """实例品种：``runtime_config.universe`` → PLAN 快照 → 订阅去重，逐级兜底。"""
    config = row.runtime_config if isinstance(row.runtime_config, dict) else {}
    raw_universe = config.get("universe")
    raw_symbols = raw_universe.get("symbols") if isinstance(raw_universe, dict) else raw_universe
    symbols = dedupe_symbols(raw_symbols)
    if symbols:
        return symbols
    plan = row.plan_snapshot if isinstance(row.plan_snapshot, dict) else {}
    plan_universe = plan.get("universe")
    plan_symbols = (
        plan_universe.get("symbols") if isinstance(plan_universe, dict) else plan_universe
    )
    symbols = dedupe_symbols(plan_symbols)
    if symbols:
        return symbols
    subscriptions = row.subscriptions if isinstance(row.subscriptions, list) else []
    return dedupe_symbols(
        sub.get("symbol") for sub in subscriptions if isinstance(sub, dict)
    )


def dedupe_symbols(values: object) -> list[str]:
    """去重并保持顺序；忽略空值/非字符串，避免把脏数据放大到响应。"""
    if not isinstance(values, (list, tuple, set)):
        return []
    out: list[str] = []
    for value in values:
        if not isinstance(value, str):
            continue
        symbol = value.strip()
        if symbol and symbol not in out:
            out.append(symbol)
    return out


__all__ = ["dedupe_symbols", "instance_universe", "rule_action_types"]
