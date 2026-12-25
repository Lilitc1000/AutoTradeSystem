"""``StrategyRuntime`` 的 SDK 只读视图适配器（CODE 回测专用）。

从 ``strategy_runtime`` 原样搬出，字段/方法不改；runtime 本身有可写的
``bars``/``state`` 同名属性，本适配器把它们隔离在后面，``CodeContext`` 只能
通过 ``bars()``/``state()`` 读取、通过 ``save_state``/``set_phase``/``set_reason``
写受限字段，拿不到 runtime。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal
from typing import Any, Protocol, cast

from futures_trading.strategy_sdk import (
    Bar,
    IndicatorValue,
    InstrumentView,
    MembershipView,
    OrderView,
    PositionView,
)

from ....domain.strategy_ir.indicators import compute_indicator
from .strategy_indicator_cache import IndicatorCacheMixin
from .strategy_runtime_helpers import _minutes
from .strategy_runtime_types import StrategyRuntimeError


class _RuntimeView(Protocol):
    """视图所需的运行时结构（避免视图 ↔ 主模块形成模块级 import 环）。"""

    instance_id: str
    subscriptions: dict[tuple[str, int], str]
    bars: dict[tuple[str, int], list[Bar]]
    state: dict[str, Any]
    instruments: dict[str, Any]

    @property
    def equity(self) -> Decimal: ...

    def log(self, message: str, level: str = "INFO") -> None: ...

    def save_state(self, state: Mapping[str, Any]) -> None: ...

    def position(self, symbol: str) -> PositionView | None: ...

    def positions(self) -> list[PositionView]: ...

    def resting_order_views(self) -> list[OrderView]: ...


class _BacktestCodeRuntimeView:
    """``StrategyRuntime`` 的 SDK 只读视图适配器（CODE 回测专用）。

    runtime 本身有可写的 ``bars``/``state`` 同名属性；本适配器把它们隔离在
    后面，``CodeContext`` 只能通过 ``bars()``/``state()`` 读取、通过
    ``save_state``/``set_phase``/``set_reason`` 写受限字段，拿不到 runtime。
    """

    __slots__ = ("_runtime",)

    def __init__(self, runtime: _RuntimeView) -> None:
        self._runtime = runtime

    @property
    def instance_id(self) -> str:
        return self._runtime.instance_id

    def _minutes(self, symbol: str, timeframe: str) -> int:
        minutes = _minutes(timeframe)
        if (symbol, minutes) not in self._runtime.subscriptions:
            raise StrategyRuntimeError(f"品种 {symbol!r} 的周期 {timeframe!r} 不在策略订阅内")
        return minutes

    def bars(self, symbol: str, timeframe: str, n: int) -> list[Bar]:
        minutes = self._minutes(symbol, timeframe)
        rows = self._runtime.bars.get((symbol, minutes), [])
        return list(rows[-n:]) if n > 0 else []

    def indicator(
        self,
        name: str,
        symbol: str,
        timeframe: str,
        params: Mapping[str, object],
    ) -> IndicatorValue | None:
        minutes = self._minutes(symbol, timeframe)
        rows = self._runtime.bars.get((symbol, minutes), [])
        if not rows:
            return None
        params_key = tuple(sorted((str(k), str(v)) for k, v in params.items()))
        key = (symbol, timeframe, name, params_key)
        close_ts = rows[-1].ts + timedelta(minutes=minutes)
        cache = cast(IndicatorCacheMixin, self._runtime)
        cached = cache.indicator_cache_get(key)
        if cached is not None and cached.bar_close_ts == close_ts:
            return cached
        state = cache.indicator_state(key)
        value = compute_indicator(name, params, rows, state)
        if value is None:
            # 数据不足：不写缓存（下一根继续尝试），由 SDK 转 UNKNOWN。
            return None
        previous = cache.indicator_prev_get(key)
        result = IndicatorValue(value=value, prev=previous, bar_close_ts=close_ts)
        cache.indicator_prev_set(key, value)
        cache.indicator_cache_set(key, result)
        return result

    def position(self, symbol: str) -> PositionView | None:
        return self._runtime.position(symbol)

    def positions(self) -> list[PositionView]:
        return self._runtime.positions()

    @property
    def equity(self) -> Decimal:
        return Decimal(self._runtime.equity)

    # ---- 滚动名单/品种元数据（CODE 回测 static 默认：active=订阅品种） ----

    def membership(self) -> MembershipView:
        return MembershipView(
            active=frozenset(str(symbol) for symbol in self._runtime.instruments),
            exit_only=frozenset(),
            staged=frozenset(),
            entry_blocked=False,
        )

    def instruments(self) -> dict[str, InstrumentView]:
        result: dict[str, InstrumentView] = {}
        for symbol in self._runtime.instruments:
            view = self.instrument(symbol)
            if view is not None:
                result[symbol] = view
        return result

    def instrument(self, symbol: str) -> InstrumentView | None:
        instrument = self._runtime.instruments.get(symbol)
        if instrument is None:
            return None
        exchange = getattr(instrument.exchange, "value", instrument.exchange)
        return InstrumentView(
            symbol=instrument.symbol,
            name=instrument.name,
            exchange=exchange,
            multiplier=instrument.multiplier,
            tick_size=instrument.tick_size,
            margin_rate=instrument.margin_rate,
        )

    def orders(self) -> list[OrderView]:
        # 回测普通 next_open 意图不留在队列中；B-02 P1 的 resting LIMIT 挂单
        # 仍在等触价/TTL，暴露给 ``ctx.orders`` 只读查看。
        return self._runtime.resting_order_views()

    def state(self, symbol: str | None) -> Mapping[str, Any]:
        # 回测内核只有一份实例 state（无 per-rule 状态），symbol 仅由 SDK
        # 用于跨品种访问约束；回测不区分品种。
        del symbol
        return dict(self._runtime.state)

    def set_phase(self, value: str, symbol: str) -> None:
        del symbol
        self._runtime.state["phase"] = value

    def set_reason(self, value: str, symbol: str) -> None:
        del symbol
        self._runtime.state["reason"] = value

    def log(self, message: str, level: str = "INFO") -> None:
        self._runtime.log(message, level)

    def save_state(self, state: Mapping[str, Any]) -> None:
        self._runtime.save_state(state)
