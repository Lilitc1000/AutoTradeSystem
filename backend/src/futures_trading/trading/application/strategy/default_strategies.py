"""新用户默认策略种子的内部定义（普通 CODE 策略）。

这里只保存新用户创建时默认生成的一份普通策略所需常量：源码、参数 schema、
默认参数、默认品种与周期。它不是公开模板，也没有注册表或模板 API；用户创建
时由 ``seed_default_strategy`` 按普通 ``kind=CODE`` 策略契约落库，之后可像
任何自定义策略一样编辑、删除、回测和运行。
"""

from __future__ import annotations

from typing import Any

DEFAULT_STRATEGY_NAME = "默认趋势策略"
DEFAULT_STRATEGY_SUMMARY = "趋势跟踪 + ATR 止损"
DEFAULT_STRATEGY_RULE_ID = "default_trend_atr"
DEFAULT_STRATEGY_ENTRYPOINT = "DefaultTrendAtr"
DEFAULT_STRATEGY_UNIVERSE: tuple[str, ...] = ("rb",)
DEFAULT_STRATEGY_INTERVALS: tuple[str, ...] = ("15m", "60m")
DEFAULT_STRATEGY_EXECUTION_INTERVAL = "15m"

# 默认策略源码：只依赖标准库与 futures_trading.strategy_sdk（SDK 白名单）。
# 仅作为新用户首次 seed 的初始版本源码；策略创建后可被用户自由编辑。
TREND_ATR_CODE = '''
from decimal import Decimal

from futures_trading.strategy_sdk import Bar, CodeContext, Strategy


class DefaultTrendAtr(Strategy):
    """默认趋势策略：SMA 交叉开仓 + ATR 固定止损（当前策略 SDK）。"""

    name = "默认趋势策略"
    supported_intervals = ("15m", "60m")

    def on_start(self, ctx: CodeContext) -> None:
        ctx.log("默认趋势策略启动")

    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        fast_window = int(ctx.params.get("fast_window", 12))
        slow_window = int(ctx.params.get("slow_window", 34))
        atr_window = int(ctx.params.get("atr_window", 18))
        stop_multiplier = Decimal(str(ctx.params.get("stop_multiplier", 2)))
        if fast_window >= slow_window or atr_window < 2:
            ctx.log("参数非法：fast_window 必须小于 slow_window 且 atr_window >= 2", "WARNING")
            return
        timeframe = ctx.interval
        bars = ctx.bars(bar.symbol, timeframe, slow_window + 2)
        if len(bars) < slow_window + 1:
            return
        closes = [Decimal(str(item.close)) for item in bars]
        fast_now = _sma(closes, fast_window)
        fast_prev = _sma(closes[:-1], fast_window)
        slow_now = _sma(closes, slow_window)
        slow_prev = _sma(closes[:-1], slow_window)
        atr_value = ctx.indicator("atr", bar.symbol, timeframe, period=atr_window)
        if atr_value is None or atr_value.value <= Decimal("0"):
            return
        position = ctx.position(bar.symbol)
        flat = position is None or position.is_flat
        distance = atr_value.value * stop_multiplier
        close = Decimal(str(bar.close))
        if fast_prev <= slow_prev and fast_now > slow_now and flat:
            ctx.open(bar.symbol, "LONG", reason="SMA 金叉", stop_loss=close - distance)
        elif fast_prev >= slow_prev and fast_now < slow_now and flat:
            ctx.open(bar.symbol, "SHORT", reason="SMA 死叉", stop_loss=close + distance)


def _sma(closes: list[Decimal], period: int) -> Decimal:
    if len(closes) < period:
        return Decimal("0")
    return sum(closes[-period:], Decimal("0")) / Decimal(period)
'''.strip()

TREND_ATR_PARAMS_SCHEMA: dict[str, Any] = {
    "fast_window": {
        "type": "int",
        "label": "快速均线窗口",
        "default": 12,
        "min": 2,
    },
    "slow_window": {
        "type": "int",
        "label": "慢速均线窗口",
        "default": 34,
        "min": 3,
    },
    "atr_window": {
        "type": "int",
        "label": "ATR 窗口",
        "default": 18,
        "min": 2,
    },
    "stop_multiplier": {
        "type": "float",
        "label": "止损 ATR 倍数",
        "default": 2,
        "min": 0.5,
        "step": 0.1,
    },
}

TREND_ATR_DEFAULT_PARAMS: dict[str, Any] = {
    "fast_window": 12,
    "slow_window": 34,
    "atr_window": 18,
    "stop_multiplier": 2,
}


__all__ = [
    "DEFAULT_STRATEGY_ENTRYPOINT",
    "DEFAULT_STRATEGY_EXECUTION_INTERVAL",
    "DEFAULT_STRATEGY_INTERVALS",
    "DEFAULT_STRATEGY_NAME",
    "DEFAULT_STRATEGY_RULE_ID",
    "DEFAULT_STRATEGY_SUMMARY",
    "DEFAULT_STRATEGY_UNIVERSE",
    "TREND_ATR_CODE",
    "TREND_ATR_DEFAULT_PARAMS",
    "TREND_ATR_PARAMS_SCHEMA",
]
