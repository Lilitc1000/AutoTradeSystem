"""``CodeLiveRuntime`` 的 SDK Context 只读访问适配器。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

from futures_trading.common.order_contract import Direction

from .....common.errors import ValidationError
from .....common.market_data_dto import Bar
from .....strategy_sdk import IndicatorValue, OrderView, PositionView
from ....domain.strategy_contract import timeframe_minutes
from ....domain.strategy_ir.indicators import compute_indicator
from .strategy_live_runtime_types import LiveIntent, LiveRuntimeSpec, OwnershipView


class _CodeRuntimeView(Protocol):
    """``CodeLiveRuntime`` 的只读结构视图（仅类型，不建立运行期依赖）。

    Context 适配器只读取运行时状态；用 Protocol 声明所需成员，避免
    ``code_context`` 反向 import ``code_core`` 形成模块环。
    """

    spec: LiveRuntimeSpec
    _evaluation_tfs: list[str]
    _symbols: list[str]
    _closed: dict[tuple[str, int], list[Bar]]
    _indicator_cache: dict[
        tuple[str, str, str, tuple[tuple[str, str], ...]], IndicatorValue
    ]
    _indicator_states: dict[
        tuple[str, str, str, tuple[tuple[str, str], ...]], dict[str, object]
    ]
    _indicator_prev: dict[
        tuple[str, str, str, tuple[tuple[str, str], ...]], Decimal
    ]
    _states: dict[tuple[str, str], dict[str, object]]
    _watermark: datetime | None
    _logs: list[tuple[str, str, datetime]]

    @property
    def ownership_view(self) -> dict[str, OwnershipView]: ...

    @property
    def pending_intents(self) -> tuple[LiveIntent, ...]: ...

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
        intent: LiveIntent | None = None,
    ) -> None: ...


class _CodeContextAccess:
    """SDK Context 的只读访问适配器（父进程 replay/受控路径）。"""

    def __init__(self, runtime: _CodeRuntimeView, symbol: str, rule_id: str) -> None:
        self._runtime = runtime
        self._symbol = symbol
        self._rule_id = rule_id

    @property
    def instance_id(self) -> str:
        return self._runtime.spec.instance_id

    def _minutes(self, timeframe: str) -> int:
        if timeframe not in self._runtime._evaluation_tfs:  # noqa: SLF001 - 只读适配器读状态
            raise ValidationError(f"周期 {timeframe!r} 不在评估周期内")
        return timeframe_minutes(timeframe)

    def bars(self, symbol: str, timeframe: str, n: int) -> list[Bar]:
        if symbol not in self._runtime._symbols:  # noqa: SLF001 - 只读适配器读状态
            raise ValidationError(f"品种 {symbol!r} 不在 PLAN universe")
        minutes = self._minutes(timeframe)
        bars = self._runtime._closed.get((symbol, minutes), [])  # noqa: SLF001 - 只读适配器读状态
        return list(bars[-n:]) if n > 0 else []

    def history(self, symbol: str, minutes: int, n: int) -> list[Bar]:
        bars = self._runtime._closed.get((symbol, minutes), [])  # noqa: SLF001 - 只读适配器读状态
        return list(bars[-n:]) if n > 0 else []

    def indicator(
        self,
        name: str,
        symbol: str,
        timeframe: str,
        params: Mapping[str, object],
    ) -> IndicatorValue | None:
        if symbol not in self._runtime._symbols:  # noqa: SLF001 - 只读适配器读状态
            raise ValidationError(f"品种 {symbol!r} 不在 PLAN universe")
        minutes = self._minutes(timeframe)
        bars = self._runtime._closed.get((symbol, minutes), [])  # noqa: SLF001 - 只读适配器读状态
        if not bars:
            return None
        params_key = tuple(sorted((str(k), str(v)) for k, v in params.items()))
        key = (symbol, timeframe, name, params_key)
        close_ts = bars[-1].ts + timedelta(minutes=minutes)
        cached = self._runtime._indicator_cache.get(key)  # noqa: SLF001 - 只读适配器读状态
        if cached is not None and cached.bar_close_ts == close_ts:
            return cached
        state = self._runtime._indicator_states.setdefault(key, {})  # noqa: SLF001 - 适配器初始化指标状态缓存
        value = compute_indicator(name, params, bars, state)
        if value is None:
            # 数据不足：不写缓存（下一根继续尝试），返回 None 由 SDK 转 UNKNOWN。
            return None
        previous = self._runtime._indicator_prev.get(key)  # noqa: SLF001 - 只读适配器读状态
        result = IndicatorValue(value=value, prev=previous, bar_close_ts=close_ts)
        self._runtime._indicator_prev[key] = value  # noqa: SLF001 - 适配器写指标 prev 缓存
        self._runtime._indicator_cache[key] = result  # noqa: SLF001 - 适配器写指标结果缓存
        return result

    def position(self, symbol: str) -> PositionView | None:
        if symbol not in self._runtime._symbols:  # noqa: SLF001 - 只读适配器读状态
            raise ValidationError(f"品种 {symbol!r} 不在 PLAN universe")
        ownership = self._runtime.ownership_view.get(symbol)
        if ownership is None:
            return None
        return PositionView(
            symbol=symbol,
            contract=ownership.contract,
            direction=(
                Direction.LONG if ownership.direction == "LONG" else Direction.SHORT
            ),
            quantity=ownership.remaining_qty,
            avg_price=Decimal("0"),
            ownership_rule=ownership.rule_id,
        )

    def positions(self) -> list[PositionView]:
        return [
            PositionView(
                symbol=symbol,
                contract=ownership.contract,
                direction=(
                    Direction.LONG
                    if ownership.direction == "LONG"
                    else Direction.SHORT
                ),
                quantity=ownership.remaining_qty,
                avg_price=Decimal("0"),
                ownership_rule=ownership.rule_id,
            )
            for symbol, ownership in self._runtime.ownership_view.items()
        ]

    def orders(self) -> list[OrderView]:
        return [
            OrderView(
                intent_id=intent.intent_id,
                intent_key=intent.intent_key,
                symbol=intent.symbol,
                action=intent.action,
                direction=intent.direction,
                quantity=intent.quantity,
                status=intent.status,
                reason=intent.reason,
            )
            for intent in self._runtime.pending_intents
        ]

    def state(self, symbol: str | None) -> Mapping[str, object]:
        if symbol is not None and symbol != self._symbol:
            raise ValidationError("SDK 不能跨品种读取 state")
        return dict(self._runtime._states.get((self._symbol, self._rule_id), {}))  # noqa: SLF001 - 只读适配器读状态

    def set_phase(self, value: str, symbol: str) -> None:
        if symbol != self._symbol:
            raise ValidationError("SDK 不能跨品种写 phase")
        state = self._runtime._states.setdefault((self._symbol, self._rule_id), {})  # noqa: SLF001 - 适配器写运行时 state
        previous = state.get("phase")
        state["phase"] = value
        if previous != value:
            self._runtime._emit(  # noqa: SLF001 - 适配器写状态事件
                "PHASE_CHANGED",
                ts=self._runtime._watermark or datetime.now(),  # noqa: SLF001 - 适配器读事件 watermark
                symbol=self._symbol,
                rule_id=self._rule_id,
                payload={"from": previous, "to": value},
                reason=str(state.get("reason") or "") or None,
            )

    def set_reason(self, value: str, symbol: str) -> None:
        if symbol != self._symbol:
            raise ValidationError("SDK 不能跨品种写 reason")
        state = self._runtime._states.setdefault((self._symbol, self._rule_id), {})  # noqa: SLF001 - 适配器写运行时 state
        state["reason"] = value

    @property
    def equity(self) -> Decimal:
        return self._runtime.spec.initial_capital

    @property
    def available_margin(self) -> Decimal:
        return self._runtime.spec.initial_capital

    def log(self, message: str, level: str = "INFO") -> None:
        self._runtime._logs.append((level, message, datetime.now()))  # noqa: SLF001 - 适配器写日志缓冲

    def save_state(self, state: Mapping[str, object]) -> None:
        self._runtime._states.setdefault(  # noqa: SLF001 - 适配器写 state 快照
            (self._symbol, self._rule_id), {}
        ).update(dict(state))


# ---------------------------------------------------------------- 驱动辅助

