"""``StrategyRuntime`` 的 bar 观测/去重 mixin（CODE 回测/实时同源）。

从 ``strategy_runtime`` 原样搬出：final 水位去重、缺失/暂定 final 与同 ts
final 冲突观测。方法体与风险事件/日志顺序不变（F-82）。mixin 不定义
``__init__`` / ``super()``；依赖属性与方法在 ``_ObserveBase`` 类级声明。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from futures_trading.common.risk_severity import RiskSeverity

from .....strategy_sdk import Bar
from .strategy_runtime_helpers import _comparable_ts, _same_bar_values
from .strategy_runtime_types import (
    RISK_BAR_FINAL_CONFLICT,
    RISK_BAR_MISSING_FINAL,
    RISK_BAR_PROVISIONAL_FINAL,
)


class _ObserveBase:
    bars: dict[tuple[str, int], list[Bar]]
    final_watermarks: dict[tuple[str, int], datetime]
    _observed_keys: set[tuple[str, ...]]
    observations: list[dict[str, Any]]
    log: Callable[..., None]


class ObserveMixin(_ObserveBase):
    def _cached_same_ts(self, bar: Bar) -> Bar | None:
        """在历史尾部查找同 ts 的已缓存 bar（final 冲突检测用）。"""
        bars = self.bars.get((bar.symbol, bar.interval_minutes), [])
        for item in reversed(bars[-3:]):
            if _comparable_ts(item.ts) == _comparable_ts(bar.ts):
                return item
        return None

    def _is_duplicate_final(self, bar: Bar) -> bool:
        """该 final ts 是否已被决策（水位内）——是则不得再次调用策略。"""
        key = (bar.symbol, bar.interval_minutes)
        watermark = self.final_watermarks.get(key)
        if watermark is None:
            return False
        if _comparable_ts(bar.ts) > _comparable_ts(watermark):
            return False
        cached = self._cached_same_ts(bar)
        if cached is not None and not _same_bar_values(cached, bar):
            self._observe_final_conflict(cached, bar)
        return True

    def _observe_missing_final(self, bar: Bar) -> None:
        """缺 final 字段首次出现：写 P1 观测 + ERROR 日志（避免静默停摆）。"""
        key = (RISK_BAR_MISSING_FINAL, bar.symbol, str(bar.interval_minutes))
        if key in self._observed_keys:
            return
        self._observed_keys.add(key)
        self.log(
            f"实时 bar 缺少 final 字段，按非终态处理（不决策）："
            f"{bar.symbol} {bar.interval_minutes}m ts={bar.ts.isoformat()}",
            "ERROR",
            bar.ts,
        )
        self.observations.append(
            {
                "rule": RISK_BAR_MISSING_FINAL,
                "severity": RiskSeverity.HIGH,
                "detail": {
                    "symbol": bar.symbol,
                    "interval_minutes": bar.interval_minutes,
                    "ts": bar.ts.isoformat(),
                },
            }
        )

    def _observe_provisional_final(self, bar: Bar) -> None:
        """tick 兜底 provisional final：跳过决策并留观测（每品种每日一次）。"""
        key = (
            RISK_BAR_PROVISIONAL_FINAL,
            bar.symbol,
            str(bar.interval_minutes),
            bar.ts.date().isoformat(),
        )
        if key in self._observed_keys:
            return
        self._observed_keys.add(key)
        self.log(
            f"收到 tick 兜底 provisional final，等待 TQ 定稿后再决策："
            f"{bar.symbol} {bar.interval_minutes}m ts={bar.ts.isoformat()}",
            "INFO",
            bar.ts,
        )
        self.observations.append(
            {
                "rule": RISK_BAR_PROVISIONAL_FINAL,
                "severity": RiskSeverity.MEDIUM,
                "detail": {
                    "symbol": bar.symbol,
                    "interval_minutes": bar.interval_minutes,
                    "ts": bar.ts.isoformat(),
                },
            }
        )

    def _observe_final_conflict(self, cached: Bar, incoming: Bar) -> None:
        """同 ts final 内容不同：保留首个决策并写 P1 风险事件（不得二次决策）。"""
        key = (
            RISK_BAR_FINAL_CONFLICT,
            incoming.symbol,
            str(incoming.interval_minutes),
            _comparable_ts(incoming.ts).isoformat(),
        )
        if key in self._observed_keys:
            return
        self._observed_keys.add(key)
        existing = {
            "open": str(cached.open),
            "high": str(cached.high),
            "low": str(cached.low),
            "close": str(cached.close),
            "volume": str(cached.volume),
            "open_interest": str(cached.open_interest),
        }
        current = {
            "open": str(incoming.open),
            "high": str(incoming.high),
            "low": str(incoming.low),
            "close": str(incoming.close),
            "volume": str(incoming.volume),
            "open_interest": str(incoming.open_interest),
        }
        self.log(
            f"同一 ts 的 final 内容不一致，保留首个决策："
            f"{incoming.symbol} {incoming.interval_minutes}m "
            f"ts={incoming.ts.isoformat()} existing={existing} incoming={current}",
            "ERROR",
            incoming.ts,
        )
        self.observations.append(
            {
                "rule": RISK_BAR_FINAL_CONFLICT,
                "severity": RiskSeverity.HIGH,
                "detail": {
                    "symbol": incoming.symbol,
                    "interval_minutes": incoming.interval_minutes,
                    "ts": incoming.ts.isoformat(),
                    "existing": existing,
                    "incoming": current,
                },
            }
        )
