"""CODE 运行时 SDK 指标缓存访问（live/回测共用的窄接口）。

``CodeLiveRuntime`` 与 ``StrategyRuntime`` 各自在构造时初始化
``_indicator_states`` / ``_indicator_prev`` / ``_indicator_cache`` 三个字典；
本 mixin 只暴露受控读写方法，供 SDK 上下文适配器调用，避免适配器直接访问
运行时私有字段（WQ-SLF）。初始化仍由各 runtime 构造函数负责，行为不变。
"""

from __future__ import annotations

from decimal import Decimal

from .....strategy_sdk import IndicatorValue

IndicatorKey = tuple[str, str, str, tuple[tuple[str, str], ...]]


class IndicatorCacheMixin:
    """SDK ``ctx.indicator`` 缓存读写（受控窄接口）。"""

    _indicator_states: dict[IndicatorKey, dict[str, object]]
    _indicator_prev: dict[IndicatorKey, Decimal]
    _indicator_cache: dict[IndicatorKey, IndicatorValue]

    def indicator_cache_get(self, key: IndicatorKey) -> IndicatorValue | None:
        """读取同一根闭合 bar 的指标缓存结果（未缓存返回 None）。"""
        return self._indicator_cache.get(key)

    def indicator_state(self, key: IndicatorKey) -> dict[str, object]:
        """返回（必要时创建）指标演进状态，供 ``compute_indicator`` 原地写。"""
        return self._indicator_states.setdefault(key, {})

    def indicator_prev_get(self, key: IndicatorKey) -> Decimal | None:
        """读取上一根 bar 的指标值（SDK ``prev``，没有历史返回 None）。"""
        return self._indicator_prev.get(key)

    def indicator_prev_set(self, key: IndicatorKey, value: Decimal) -> None:
        """记录当前值作为下一根 bar 的 ``prev``。"""
        self._indicator_prev[key] = value

    def indicator_cache_set(self, key: IndicatorKey, value: IndicatorValue) -> None:
        """缓存当前闭合 bar 的指标结果。"""
        self._indicator_cache[key] = value


__all__ = ["IndicatorCacheMixin", "IndicatorKey"]
