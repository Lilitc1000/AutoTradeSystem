"""auto_turnover 的 runtime_config 形状纯函数（不写 symbols）。

static 的 runtime_config 形状保持原样由 contract.dto / 旧路径生成；auto 写：

``{"universe": {"mode": "auto_turnover", "policy": {...}}, "evaluation_timeframes": [...],
"execution_timeframe": "...", "mode": "next_open"}``

运行时的符号集合只能来自实例 membership state / UniverseGate，不得从
``universe.symbols`` 或订阅反推成员（B/C 批接线）。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

from ....common.trading_calendar import TradingCalendarError, trading_day_of
from .gate import REASON_SYNC_REQUIRED, GateState, UniverseGate
from .policy import is_auto_universe, normalize_auto_universe


def auto_runtime_config_for_plan(plan: Mapping[str, Any]) -> dict[str, Any]:
    """从已校验 auto PLAN 生成无 symbols 的 runtime_config。"""
    universe = plan.get("universe")
    if not is_auto_universe(universe):
        raise ValueError("仅 auto_turnover PLAN 可生成 auto runtime_config")
    policy = normalize_auto_universe(dict(universe) if isinstance(universe, Mapping) else universe, path="/universe")
    raw_timeframes = plan.get("timeframes")
    timeframes: Mapping[str, Any] = raw_timeframes if isinstance(raw_timeframes, Mapping) else {}
    raw_evaluation = timeframes.get("evaluation")
    evaluation = [str(tf) for tf in raw_evaluation if isinstance(tf, str)] if isinstance(raw_evaluation, list) else []
    execution = timeframes.get("execution")
    execution_mode = "next_open"
    rules = plan.get("rules")
    if isinstance(rules, list) and rules and isinstance(rules[0], Mapping):
        execution_obj = rules[0].get("execution")
        if isinstance(execution_obj, Mapping):
            raw_mode = execution_obj.get("mode")
            if isinstance(raw_mode, str) and raw_mode:
                execution_mode = raw_mode
            if not isinstance(execution, str) or not execution:
                raw_tf = execution_obj.get("timeframe")
                if isinstance(raw_tf, str):
                    execution = raw_tf
    return {
        "universe": {"mode": "auto_turnover", "policy": policy},
        "evaluation_timeframes": evaluation,
        "execution_timeframe": execution,
        "mode": execution_mode,
    }


@dataclass(frozen=True)
class LiveUniverse:
    """C 批 live 运行时的只读 universe 上下文（由 DB 权威状态构造，无 IO）。

    - ``gate``：按 bar 所属交易日取状态；当前生效帧 + 已预置的待生效帧（E）；
    - ``subscribed``：active ∪ exit_only ∪ staged（= pending additions）；
    - ``pending_removed``：待生效日将移出/阻断的当前 active 符号（预取消 OPEN 用）；
    - ``block_now``：当前即应阻断全部新开仓（state.entry_blocked）。
    """

    gate: UniverseGate
    subscribed: tuple[str, ...]
    current_effective_day: date | None = None
    pending_effective_day: date | None = None
    pending_removed: tuple[str, ...] = ()
    pending_status: str | None = None
    block_now: bool = False
    block_reason: str | None = None
    revision: int = 0
    active: frozenset[str] = frozenset()
    exit_only: frozenset[str] = frozenset()
    staged: frozenset[str] = frozenset()

    @property
    def is_auto(self) -> bool:
        return True


def live_gate_state_for_moment(gate: UniverseGate, moment: datetime) -> GateState:
    """live 运行时按 bar 时间戳取状态：超出最后已知生效日且未阻断 → SYNC_REQUIRED。

    ``UniverseGate.state_for_day`` 末日之后沿用末日状态；对 auto 而言若已经进入
    比最后已知帧更晚的交易日，说明应切换但运行时未加载新名单（staging 失败/滞后），
    绝不能拿旧 active 在 E 继续开仓：返回 ``entry_blocked=True`` 的阻断态。
    日历不可用同样 fail-closed 为阻断态。
    """
    try:
        day = trading_day_of(moment)
    except TradingCalendarError:
        return GateState.initial_blocked(None, reason=REASON_SYNC_REQUIRED)
    state = gate.state_for_day(day)
    if gate.is_auto and gate.days and day > gate.days[-1]:
        last = gate.state_for_day(gate.days[-1])
        if not last.entry_blocked:
            return replace(state, entry_blocked=True, degraded=True, reason=REASON_SYNC_REQUIRED)
    return state


__all__ = ["LiveUniverse", "auto_runtime_config_for_plan", "live_gate_state_for_moment"]
