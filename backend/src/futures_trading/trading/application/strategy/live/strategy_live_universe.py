"""IR/CODE live 运行时共用的滚动名单门禁 mixin（C 批）。

只做按 bar 所属交易日的纯查询/边界判定，不做 IO；`UniverseGate` 的当前帧与
已预置待生效帧（E）由 DB 权威状态构造（见 ``application/strategy/universe/live_state.py``）。
static 计划 ``universe is None``：所有方法返回 None/False，整段不生效。
"""

from __future__ import annotations

from datetime import datetime

from .....common.trading_calendar import TradingCalendarError, trading_day_of
from ....domain.universe import GateState, LiveUniverse, live_gate_state_for_moment


class LiveUniverseGateMixin:
    """`universe_open_denial`（信号 + 执行层）与 E 边界到期判定。"""

    universe: LiveUniverse | None
    _universe_state: GateState | None
    _universe_boundary_done: bool
    _symbols: list[str]

    def _init_live_universe(self, universe: LiveUniverse | None) -> None:
        self.universe = universe
        self._universe_state = universe.gate.initial_state() if universe is not None else None
        self._universe_boundary_done = False

    def _universe_state_for(self, moment: datetime) -> GateState | None:
        if self.universe is None:
            return None
        return live_gate_state_for_moment(self.universe.gate, moment)

    def universe_open_denial(self, symbol: str, moment: datetime) -> str | None:
        """按 bar 所属交易日取门禁状态的开仓拒绝码；static 返回 None。"""
        state = self._universe_state_for(moment)
        if state is None:
            return None
        return state.open_denial(symbol)

    def universe_open_denial_current(self, symbol: str) -> str | None:
        """执行层（报单前）门禁：取最近一根 bar 同步后的状态。"""
        state = self._universe_state
        if state is None:
            return None
        return state.open_denial(symbol)

    def universe_boundary_due(self, moment: datetime) -> bool:
        """当前 bar 已进入待生效日 E 且 DB 尚未应用 → supervisor 执行幂等 apply。"""
        if self.universe is None or self._universe_boundary_done:
            return False
        if self.universe.pending_status != "PENDING" or self.universe.pending_effective_day is None:
            return False
        try:
            return trading_day_of(moment) >= self.universe.pending_effective_day
        except TradingCalendarError:
            return False

    def mark_universe_boundary_applied(self) -> None:
        self._universe_boundary_done = True

    def accepts_symbol(self, symbol: str) -> bool:
        return symbol in self._symbols


__all__ = ["LiveUniverseGateMixin"]
