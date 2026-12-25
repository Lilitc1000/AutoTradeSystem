"""``CodeLiveRuntime`` 的 SDK Context 只读访问适配器。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, cast

from futures_trading.common.order_contract import Direction

from .....common.errors import ValidationError
from .....common.instrument_registry import get_instrument
from .....common.market_data_dto import Bar
from .....strategy_sdk import IndicatorValue, InstrumentView, MembershipView, OrderView, PositionView
from ....domain.strategy_contract import timeframe_minutes
from ....domain.strategy_ir.indicators import compute_indicator
from .strategy_indicator_cache import IndicatorKey
from .strategy_live_runtime_types import LiveIntent, LiveRuntimeSpec, OwnershipView


class _CodeRuntimeView(Protocol):
    """``CodeLiveRuntime`` 的只读结构视图（仅类型，不建立运行期依赖）。

    Context 适配器只通过运行时公开的窄接口读取/写受限状态；用 Protocol 声明
    所需成员，避免 ``code_context`` 反向 import ``code_core`` 形成模块环。
    """

    spec: LiveRuntimeSpec

    @property
    def evaluation_timeframes(self) -> tuple[str, ...]: ...

    @property
    def symbols(self) -> tuple[str, ...]: ...

    @property
    def watermark(self) -> datetime | None: ...

    @property
    def ownership_view(self) -> dict[str, OwnershipView]: ...

    @property
    def pending_intents(self) -> tuple[LiveIntent, ...]: ...

    @property
    def order_view_intents(self) -> tuple[LiveIntent, ...]: ...

    def has_symbol(self, symbol: str) -> bool: ...

    def closed_bars(self, symbol: str, minutes: int) -> list[Bar]: ...

    def indicator_cache_get(self, key: IndicatorKey) -> IndicatorValue | None: ...

    def indicator_state(self, key: IndicatorKey) -> dict[str, object]: ...

    def indicator_prev_get(self, key: IndicatorKey) -> Decimal | None: ...

    def indicator_prev_set(self, key: IndicatorKey, value: Decimal) -> None: ...

    def indicator_cache_set(self, key: IndicatorKey, value: IndicatorValue) -> None: ...

    def rule_state(self, symbol: str, rule_id: str) -> dict[str, object]: ...

    def ensure_rule_state(self, symbol: str, rule_id: str) -> dict[str, object]: ...

    def append_log(self, message: str, level: str = "INFO", ts: datetime | None = None) -> None: ...

    def emit_phase_changed(
        self,
        *,
        symbol: str,
        rule_id: str,
        previous: object,
        value: str,
        reason: str | None,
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
        if timeframe not in self._runtime.evaluation_timeframes:
            raise ValidationError(f"周期 {timeframe!r} 不在评估周期内")
        return timeframe_minutes(timeframe)

    def bars(self, symbol: str, timeframe: str, n: int) -> list[Bar]:
        if not self._runtime.has_symbol(symbol):
            raise ValidationError(f"品种 {symbol!r} 不在 PLAN universe")
        minutes = self._minutes(timeframe)
        bars = self._runtime.closed_bars(symbol, minutes)
        return list(bars[-n:]) if n > 0 else []

    def history(self, symbol: str, minutes: int, n: int) -> list[Bar]:
        bars = self._runtime.closed_bars(symbol, minutes)
        return list(bars[-n:]) if n > 0 else []

    def indicator(
        self,
        name: str,
        symbol: str,
        timeframe: str,
        params: Mapping[str, object],
    ) -> IndicatorValue | None:
        if not self._runtime.has_symbol(symbol):
            raise ValidationError(f"品种 {symbol!r} 不在 PLAN universe")
        minutes = self._minutes(timeframe)
        bars = self._runtime.closed_bars(symbol, minutes)
        if not bars:
            return None
        params_key = tuple(sorted((str(k), str(v)) for k, v in params.items()))
        key = (symbol, timeframe, name, params_key)
        close_ts = bars[-1].ts + timedelta(minutes=minutes)
        cached = self._runtime.indicator_cache_get(key)
        if cached is not None and cached.bar_close_ts == close_ts:
            return cached
        state = self._runtime.indicator_state(key)
        value = compute_indicator(name, params, bars, state)
        if value is None:
            # 数据不足：不写缓存（下一根继续尝试），返回 None 由 SDK 转 UNKNOWN。
            return None
        previous = self._runtime.indicator_prev_get(key)
        result = IndicatorValue(value=value, prev=previous, bar_close_ts=close_ts)
        self._runtime.indicator_prev_set(key, value)
        self._runtime.indicator_cache_set(key, result)
        return result

    def position(self, symbol: str) -> PositionView | None:
        if not self._runtime.has_symbol(symbol):
            raise ValidationError(f"品种 {symbol!r} 不在 PLAN universe")
        ownership = self._runtime.ownership_view.get(symbol)
        if ownership is None:
            return None
        return PositionView(
            symbol=symbol,
            contract=ownership.contract,
            direction=(Direction.LONG if ownership.direction == "LONG" else Direction.SHORT),
            quantity=ownership.remaining_qty,
            avg_price=Decimal("0"),
            ownership_rule=ownership.rule_id,
        )

    def positions(self) -> list[PositionView]:
        return [
            PositionView(
                symbol=symbol,
                contract=ownership.contract,
                direction=(Direction.LONG if ownership.direction == "LONG" else Direction.SHORT),
                quantity=ownership.remaining_qty,
                avg_price=Decimal("0"),
                ownership_rule=ownership.rule_id,
            )
            for symbol, ownership in self._runtime.ownership_view.items()
        ]

    # ---- 滚动名单/品种元数据（static 默认：active=订阅集合，无 exit-only/staged） ----

    def membership(self) -> MembershipView:
        gate_membership = getattr(self._runtime, "gate_membership", None)
        if callable(gate_membership) and getattr(self._runtime, "universe", None) is not None:
            return cast("MembershipView", gate_membership())
        active = frozenset(str(symbol) for symbol in self._runtime.symbols)
        return MembershipView(active=active, exit_only=frozenset(), staged=frozenset(), entry_blocked=False)

    def instruments(self) -> dict[str, InstrumentView]:
        gate_instruments = getattr(self._runtime, "gate_instruments", None)
        if callable(gate_instruments) and getattr(self._runtime, "universe", None) is not None:
            return cast("dict[str, InstrumentView]", gate_instruments())
        result: dict[str, InstrumentView] = {}
        for symbol in self._runtime.symbols:
            view = self.instrument(symbol)
            if view is not None:
                result[symbol] = view
        return result

    def instrument(self, symbol: str) -> InstrumentView | None:
        gate_instruments = getattr(self._runtime, "gate_instruments", None)
        if callable(gate_instruments) and getattr(self._runtime, "universe", None) is not None:
            auto_views: dict[str, Any] = gate_instruments()
            return cast("InstrumentView | None", auto_views.get(str(symbol)))
        if symbol not in self._runtime.symbols:
            return None
        try:
            instrument = get_instrument(symbol)
        except KeyError:
            return None
        return InstrumentView(
            symbol=instrument.symbol,
            name=instrument.name,
            exchange=instrument.exchange.value,
            multiplier=instrument.multiplier,
            tick_size=instrument.tick_size,
            margin_rate=instrument.margin_rate,
        )

    def orders(self) -> list[OrderView]:
        return [
            OrderView(
                intent_id=intent.intent_id,
                intent_key=intent.intent_key,
                symbol=intent.symbol,
                action="OPEN_LIMIT" if intent.order_kind == "RESTING_LIMIT" else intent.action,
                direction=intent.direction,
                quantity=intent.quantity,
                status=intent.status,
                reason=intent.reason,
                limit_price=intent.limit_price,
                ttl_bars=intent.ttl_bars,
                client_order_id=intent.client_order_id,
                order_id=(
                    intent.order_ids.split(",")[0].strip()
                    if isinstance(intent.order_ids, str) and intent.order_ids.strip()
                    else None
                ),
            )
            for intent in self._runtime.order_view_intents
        ]

    def state(self, symbol: str | None) -> Mapping[str, object]:
        if symbol is not None and symbol != self._symbol:
            raise ValidationError("SDK 不能跨品种读取 state")
        return dict(self._runtime.rule_state(self._symbol, self._rule_id))

    def set_phase(self, value: str, symbol: str) -> None:
        if symbol != self._symbol:
            raise ValidationError("SDK 不能跨品种写 phase")
        state = self._runtime.ensure_rule_state(self._symbol, self._rule_id)
        previous = state.get("phase")
        state["phase"] = value
        if previous != value:
            self._runtime.emit_phase_changed(
                symbol=self._symbol,
                rule_id=self._rule_id,
                previous=previous,
                value=value,
                reason=str(state.get("reason") or "") or None,
            )

    def set_reason(self, value: str, symbol: str) -> None:
        if symbol != self._symbol:
            raise ValidationError("SDK 不能跨品种写 reason")
        state = self._runtime.ensure_rule_state(self._symbol, self._rule_id)
        state["reason"] = value

    @property
    def equity(self) -> Decimal:
        return self._runtime.spec.initial_capital

    @property
    def available_margin(self) -> Decimal:
        return self._runtime.spec.initial_capital

    def log(self, message: str, level: str = "INFO") -> None:
        self._runtime.append_log(message, level)

    def save_state(self, state: Mapping[str, object]) -> None:
        self._runtime.ensure_rule_state(self._symbol, self._rule_id).update(dict(state))


# ---------------------------------------------------------------- 驱动辅助
