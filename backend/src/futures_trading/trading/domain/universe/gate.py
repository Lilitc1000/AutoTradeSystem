"""滚动名单纯门禁 ``UniverseGate``：按 bar 所属交易日裁决开仓/仅平仓/全局阻断。

同一纯类同时服务 live 运行时（C 批）与回测（B 批）：

- static 计划：``active`` = 实例订阅集合、``exit_only/staged=∅``、
  ``entry_blocked=False``、``effective_trading_day=None``；行为与旧路径逐位一致；
- auto_turnover 计划：按 ``effective_trading_day`` 提供每日 ``GateState``；
  bar 一律用 ``trading_day_of(bar.ts)`` 归日（不看当前时钟、不自行 +8）。
  周五 21:00 夜盘归下周一；生效日 T 的首根（含夜盘）起使用 T 的状态；
- 移出品种只进 ``exit_only``，不进 ``active``；即使重新满足阈值也只在下一个
  生效日回到 ``active``；
- 全局失败日保留上一份 ``active/exit_only`` 并置 ``entry_blocked=True``；
  合法零成员日 ``active=∅`` 且 ``entry_blocked=False``。

本模块无 IO、不读 DB/文件/时钟；只做纯状态查询。错误码：
``UNIVERSE_EXIT_ONLY``（仅平仓/非当前 active）与
``UNIVERSE_ENTRY_BLOCKED``（全局失败/尚无生效名单）。
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from types import MappingProxyType

from ....common.trading_calendar import trading_day_of

REASON_EXIT_ONLY = "UNIVERSE_EXIT_ONLY"
REASON_ENTRY_BLOCKED = "UNIVERSE_ENTRY_BLOCKED"
REASON_REMOVED = "UNIVERSE_REMOVED"
REASON_SNAPSHOT_MISSING = "UNIVERSE_SNAPSHOT_MISSING"
# 已预置但尚未到生效日：允许行情/历史预热，但绝不授权开仓（C 批 staging）。
REASON_STAGED = "UNIVERSE_STAGED"
# 应切换交易日但运行时未加载新名单：一律禁新开（旧名单不得在 E 继续开仓）。
REASON_SYNC_REQUIRED = "UNIVERSE_SYNC_REQUIRED"


@dataclass(frozen=True)
class GateState:
    """某一生效交易日的门禁快照（不可变）。"""

    active: frozenset[str] = frozenset()
    exit_only: frozenset[str] = frozenset()
    entry_blocked: bool = False
    effective_trading_day: date | None = None
    degraded: bool = False
    reason: str | None = None
    staged: frozenset[str] = frozenset()
    exit_only_reasons: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("active", "exit_only", "staged"):
            object.__setattr__(self, name, frozenset(str(item) for item in (getattr(self, name) or ())))
        object.__setattr__(self, "entry_blocked", bool(self.entry_blocked))
        object.__setattr__(self, "degraded", bool(self.degraded))
        raw_reasons = self.exit_only_reasons if isinstance(self.exit_only_reasons, Mapping) else {}
        object.__setattr__(
            self,
            "exit_only_reasons",
            MappingProxyType({str(key): str(value) for key, value in raw_reasons.items()}),
        )

    @property
    def subscribed_symbols(self) -> frozenset[str]:
        """当前需行情/元数据的符号全集（active ∪ exit_only ∪ staged）。"""
        return self.active | self.exit_only | self.staged

    def can_open(self, symbol: str) -> bool:
        return not self.entry_blocked and symbol in self.active

    def open_denial(self, symbol: str) -> str | None:
        """新开/加仓动作拒绝码；允许返回 None。"""
        if self.entry_blocked:
            return REASON_ENTRY_BLOCKED
        if symbol in self.exit_only:
            return REASON_EXIT_ONLY
        if symbol in self.active:
            return None
        if symbol in self.staged:
            return REASON_STAGED
        return REASON_EXIT_ONLY

    def exit_only_reason(self, symbol: str) -> str:
        return str(self.exit_only_reasons.get(symbol) or REASON_REMOVED)

    @classmethod
    def static(cls, symbols: Iterable[str]) -> GateState:
        """static 计划：active=订阅集合，其余为空/False（旧行为）。"""
        return cls(active=frozenset(str(symbol) for symbol in symbols))

    @classmethod
    def initial_blocked(cls, effective_trading_day: date | None, reason: str = REASON_SNAPSHOT_MISSING) -> GateState:
        """尚无可用评估：active=∅、entry_blocked=True。"""
        return cls(
            entry_blocked=True,
            effective_trading_day=effective_trading_day,
            degraded=True,
            reason=reason,
        )

    @classmethod
    def evaluated(
        cls,
        previous: GateState | None,
        members: Iterable[str],
        effective_trading_day: date,
        *,
        exit_only_reasons: Mapping[str, str] | None = None,
    ) -> GateState:
        """成功评估后的次日状态：新 active；旧 active/exit_only 未入选者进 exit_only。"""
        prev_active = previous.active if previous is not None else frozenset()
        prev_exit = previous.exit_only if previous is not None else frozenset()
        prev_reasons = dict(previous.exit_only_reasons) if previous is not None else {}
        active = frozenset(str(symbol) for symbol in members)
        exit_only = (prev_active | prev_exit) - active
        reasons: dict[str, str] = {}
        for symbol in sorted(exit_only):
            prior = prev_reasons.get(symbol)
            if prior is not None:
                reasons[symbol] = prior
            elif symbol in prev_active:
                reasons[symbol] = REASON_REMOVED
            else:
                reasons[symbol] = str((exit_only_reasons or {}).get(symbol) or REASON_REMOVED)
        return cls(
            active=active,
            exit_only=exit_only,
            entry_blocked=False,
            effective_trading_day=effective_trading_day,
            degraded=False,
            reason=None,
            exit_only_reasons=reasons,
        )

    @classmethod
    def blocked_from(
        cls,
        previous: GateState | None,
        effective_trading_day: date,
        reason: str,
    ) -> GateState:
        """全局失败日：保留上一份成员与仅平仓名单，阻断全部新开仓。"""
        return cls(
            active=previous.active if previous is not None else frozenset(),
            exit_only=previous.exit_only if previous is not None else frozenset(),
            entry_blocked=True,
            effective_trading_day=effective_trading_day,
            degraded=True,
            reason=reason,
            exit_only_reasons=dict(previous.exit_only_reasons) if previous is not None else {},
        )


class UniverseGate:
    """按时间/交易日查询 ``GateState`` 的不可变门禁。"""

    __slots__ = ("_auto", "_days", "_frames", "_static_state")

    def __init__(
        self,
        frames: Mapping[date, GateState] | Iterable[tuple[date, GateState]] | None = None,
        *,
        symbols: Iterable[str] = (),
    ) -> None:
        if frames is None:
            self._auto = False
            self._days: tuple[date, ...] = ()
            self._frames: Mapping[date, GateState] = {}
            self._static_state = GateState.static(symbols)
            return
        pairs = sorted(
            ((day, state) for day, state in (frames.items() if isinstance(frames, Mapping) else frames)),
            key=lambda item: item[0],
        )
        self._auto = True
        self._days = tuple(day for day, _state in pairs)
        self._frames = MappingProxyType(dict(pairs))
        self._static_state = GateState()

    @classmethod
    def static(cls, symbols: Iterable[str]) -> UniverseGate:
        """static 计划门禁（旧行为）：active=订阅集合。"""
        return cls(None, symbols=symbols)

    @property
    def is_auto(self) -> bool:
        return self._auto

    @property
    def days(self) -> tuple[date, ...]:
        return self._days

    def initial_state(self) -> GateState:
        """初始快照：static=订阅集合；auto=首个生效日状态（无则阻断空态）。"""
        if not self._auto:
            return self._static_state
        if not self._days:
            return GateState.initial_blocked(None)
        return self._frames[self._days[0]]

    def state_for_day(self, day: date) -> GateState:
        """取生效日 ``<= day`` 的最近状态；首日前返回阻断空态，末日之后沿用末日。"""
        if not self._auto:
            return self._static_state
        if not self._days:
            return GateState.initial_blocked(day)
        index = bisect_right(self._days, day) - 1
        if index < 0:
            return GateState.initial_blocked(self._days[0])
        return self._frames[self._days[index]]

    def state_for_moment(self, moment: datetime) -> GateState:
        """按 bar 时间戳归交易日（``trading_day_of``）取状态；不看当前时钟。"""
        if not self._auto:
            return self._static_state
        return self.state_for_day(trading_day_of(moment))


__all__ = [
    "REASON_ENTRY_BLOCKED",
    "REASON_EXIT_ONLY",
    "REASON_REMOVED",
    "REASON_SNAPSHOT_MISSING",
    "REASON_STAGED",
    "REASON_SYNC_REQUIRED",
    "GateState",
    "UniverseGate",
]
