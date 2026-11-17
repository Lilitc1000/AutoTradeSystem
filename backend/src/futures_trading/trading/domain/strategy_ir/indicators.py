"""Strategy IR/SDK 共用指标计算（纯函数，无 IO）。

设计 §7.1 INV-SDK-06：SDK ``ctx.indicator`` 与 IR 指标必须同源同语义。
本模块是唯一实现，IR 运行时与沙箱 worker 都调用 ``compute_indicator``；
调用方负责按 ``bar_close_ts`` 缓存结果（同一根闭合 bar 不重复演进状态）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from ....common.types import ZERO

BarLike = Any


def compute_indicator(
    name: str,
    params: Mapping[str, object],
    bars: Sequence[Any],
    state: dict[str, object],
) -> Decimal | None:
    """计算最新一根 bar 的指标值；lookback 不足返回 ``None``（条件 UNKNOWN）。

    ``state`` 是调用方持有的指标演进状态（ema/atr/rsi/macd），同一闭合 bar
    重复调用必须由调用方缓存，不能靠本函数幂等。
    """
    if not bars:
        return None
    if name == "sma":
        period = _as_int(params.get("period"))
        if period <= 0 or len(bars) < period:
            return None
        window = [Decimal(str(bar.close)) for bar in bars[-period:]]
        return sum(window, ZERO) / Decimal(period)
    if name == "ema":
        period = _as_int(params.get("period"))
        if period <= 0:
            return None
        close = Decimal(str(bars[-1].close))
        previous = state.get("ema")
        if previous is None:
            value = close
        else:
            alpha = Decimal(2) / Decimal(period + 1)
            value = alpha * close + (Decimal(1) - alpha) * Decimal(str(previous))
        state["ema"] = value
        return value
    if name == "atr":
        period = _as_int(params.get("period"))
        if period <= 0 or len(bars) < 2:
            return None
        high = Decimal(str(bars[-1].high))
        low = Decimal(str(bars[-1].low))
        prev_close = Decimal(str(bars[-2].close))
        true_range = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs = state.setdefault("trs", [])
        assert isinstance(trs, list)
        trs.append(true_range)
        if len(trs) > period:
            trs.pop(0)
        previous = state.get("atr")
        if previous is not None:
            value = (
                Decimal(str(previous)) * Decimal(period - 1) + true_range
            ) / Decimal(period)
        elif len(trs) == period:
            value = sum((Decimal(item) for item in trs), ZERO) / Decimal(period)
        else:
            return None
        state["atr"] = value
        return value
    if name == "rsi":
        period = _as_int(params.get("period"))
        if period <= 0 or len(bars) < 2:
            return None
        change = Decimal(str(bars[-1].close)) - Decimal(str(bars[-2].close))
        gain = max(change, ZERO)
        loss = max(-change, ZERO)
        gains = state.setdefault("gains", [])
        losses = state.setdefault("losses", [])
        assert isinstance(gains, list) and isinstance(losses, list)
        gains.append(gain)
        losses.append(loss)
        if len(gains) > period:
            gains.pop(0)
            losses.pop(0)
        avg_gain = state.get("avg_gain")
        avg_loss = state.get("avg_loss")
        if avg_gain is None:
            if len(gains) < period:
                return None
            avg_gain = sum((Decimal(item) for item in gains), ZERO) / Decimal(period)
            avg_loss = sum((Decimal(item) for item in losses), ZERO) / Decimal(period)
        else:
            avg_gain = (
                Decimal(str(avg_gain)) * Decimal(period - 1) + gain
            ) / Decimal(period)
            avg_loss = (
                Decimal(str(avg_loss)) * Decimal(period - 1) + loss
            ) / Decimal(period)
        state["avg_gain"] = avg_gain
        state["avg_loss"] = avg_loss
        if Decimal(str(avg_loss)) == ZERO:
            return Decimal("100")
        rs = Decimal(str(avg_gain)) / Decimal(str(avg_loss))
        return Decimal("100") - Decimal("100") / (Decimal(1) + rs)
    if name == "macd":
        fast = _as_int(params.get("fast"), 12)
        slow = _as_int(params.get("slow"), 26)
        close = Decimal(str(bars[-1].close))
        fast_ema = _update_ema(state, "fast_ema", close, fast)
        slow_ema = _update_ema(state, "slow_ema", close, slow)
        return fast_ema - slow_ema
    if name == "boll":
        period = _as_int(params.get("period"))
        if period <= 0 or len(bars) < period:
            return None
        window = [Decimal(str(bar.close)) for bar in bars[-period:]]
        mean = sum(window, ZERO) / Decimal(period)
        variance = sum(((item - mean) ** 2 for item in window), ZERO) / Decimal(period)
        std = variance.sqrt()
        multiplier = Decimal(str(params.get("std") or 2))
        band = str(params.get("band") or "middle")
        if band == "upper":
            return mean + std * multiplier
        if band == "lower":
            return mean - std * multiplier
        return mean
    if name == "volume_ma":
        period = _as_int(params.get("period"))
        if period <= 0 or len(bars) < period:
            return None
        window = [Decimal(str(bar.volume)) for bar in bars[-period:]]
        return sum(window, ZERO) / Decimal(period)
    return None


SUPPORTED_INDICATORS: tuple[str, ...] = (
    "sma",
    "ema",
    "atr",
    "rsi",
    "macd",
    "boll",
    "volume_ma",
)


def _as_int(value: object, default: int = 0) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _update_ema(
    state: dict[str, object], key: str, close: Decimal, period: int
) -> Decimal:
    previous = state.get(key)
    if previous is None:
        value = close
    else:
        alpha = Decimal(2) / Decimal(period + 1)
        value = alpha * close + (Decimal(1) - alpha) * Decimal(str(previous))
    state[key] = value
    return value


__all__ = ["BarLike", "SUPPORTED_INDICATORS", "compute_indicator"]
