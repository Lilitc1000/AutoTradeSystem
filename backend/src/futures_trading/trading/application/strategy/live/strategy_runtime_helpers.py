"""CODE 回测运行时的纯函数 helper（无 IO、无状态）。

从 ``strategy_runtime`` 原样搬出，函数体不改；供主模块与各 mixin 共用。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from futures_trading.common.order_contract import Direction
from futures_trading.strategy_sdk import Bar

from .....common.types import ZERO
from .strategy_runtime_types import (
    ATR_PERIOD,
    DEFAULT_GAP_ATR_MULT,
    DEFAULT_GAP_PCT,
    _PendingSignal,
)


def _is_close_intent(value: Any) -> bool:
    """统一 intent_hint 大小写/空白（历史行可能是 close/Close）。"""
    return str(value or "").strip().upper() == "CLOSE"


def _positive_decimal(value: Any) -> Decimal | None:
    """解析正数配置；非法/非有限/<=0 返回 None（交由下一优先级兜底）。"""
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return result if result.is_finite() and result > ZERO else None


# 身份键与月份判定统一走 common.contract_key（与 signal_pipeline 共用同一份，
# 禁止在本模块/管线各复制一份）：``_contract_key`` 只做 strip+小写，
# ``_is_month_contract`` 额外约束 3/4 位数字且月份 01-12。


def _aligned_contract(symbol: str, contract: str) -> str:
    """按品种大小写对齐 contract 前缀（Instrument 要求原样前缀）。

    CZCE：品种 ``TA``、行情/事件侧合约 ``ta2701``；``Instrument.__post_init__``
    要求 ``contract.startswith(symbol)``，这里只对齐大小写，不改品种与月份。
    """
    if contract.startswith(symbol):
        return contract
    if contract[: len(symbol)].lower() == symbol.lower():
        return f"{symbol}{contract[len(symbol) :]}"
    return contract


def _wilder_atr14(bars: list[Bar], period: int = ATR_PERIOD) -> Decimal | None:
    """Wilder ATR14（F-82 A1-6b / C-6）。

    用信号 bar 及之前历史；TR 从上一次 close 起算。历史不足 ``period`` 个
    TR、ATR<=0 或非有限 → ``None``，由调用方回退 PCT（不得用 ``_atr`` 的
    ``1`` 兜底参与 gap 检查）。
    """
    if len(bars) < period + 1:
        return None
    true_ranges: list[Decimal] = []
    previous_close = Decimal(bars[0].close)
    for bar in bars[1:]:
        high = Decimal(bar.high)
        low = Decimal(bar.low)
        close = Decimal(bar.close)
        true_ranges.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
        previous_close = close
    if len(true_ranges) < period:
        return None
    atr = sum(true_ranges[:period], ZERO) / Decimal(period)
    for true_range in true_ranges[period:]:
        atr = (atr * Decimal(period - 1) + true_range) / Decimal(period)
    if not atr.is_finite() or atr <= ZERO:
        return None
    return atr


def _comparable_ts(ts: datetime) -> datetime:
    """统一到同一基准比较时间戳（生产链路全部是 naive 本地时间）。

    测试/历史数据可能带 tz；去掉 tzinfo 只用于水位比较，不做时区换算
    （容器 TZ=Asia/Shanghai，禁止自行 +8，见 AGENTS.md 硬性约定 #1）。
    """
    return ts.replace(tzinfo=None)


def _same_bar_values(left: Bar, right: Bar) -> bool:
    """比较同一 ts 的两根 bar 的 OHLCV 是否等价（final 冲突检测）。"""
    return (
        Decimal(left.open) == Decimal(right.open)
        and Decimal(left.high) == Decimal(right.high)
        and Decimal(left.low) == Decimal(right.low)
        and Decimal(left.close) == Decimal(right.close)
        and Decimal(left.volume) == Decimal(right.volume)
        and Decimal(left.open_interest) == Decimal(right.open_interest)
    )


def _optional_datetime(value: Any) -> datetime | None:
    """解析可选 ISO 时间（缺字段/空串 → None；tz 统一去时区比较）。"""
    if value in (None, ""):
        return None
    return _comparable_ts(datetime.fromisoformat(str(value)))


def _pending_from_payload(payload: Mapping[str, Any]) -> _PendingSignal:
    """解析父进程/DB 注入的 PENDING（缺字段抛 ValueError 由调用方跳过）。"""
    direction = Direction(str(payload["direction"]))
    return _PendingSignal(
        pending_id=str(payload["pending_id"]),
        signal_id=str(payload["signal_id"]),
        signal_reason=str(payload.get("signal_reason") or ""),
        symbol=str(payload["symbol"]),
        contract=str(payload["contract"]),
        interval_minutes=int(payload["interval_minutes"]),
        direction=direction,
        signal_ts=_comparable_ts(datetime.fromisoformat(str(payload["signal_ts"]))),
        signal_bar_close=Decimal(str(payload["signal_bar_close"])),
        atr14_at_signal=(
            Decimal(str(payload["atr14_at_signal"])) if payload.get("atr14_at_signal") not in (None, "") else None
        ),
        gap_atr_mult=_positive_decimal(payload.get("gap_atr_mult")) or DEFAULT_GAP_ATR_MULT,
        gap_pct=_positive_decimal(payload.get("gap_pct")) or DEFAULT_GAP_PCT,
        stop_loss=(Decimal(str(payload["stop_loss"])) if payload.get("stop_loss") not in (None, "") else None),
        take_profit=(Decimal(str(payload["take_profit"])) if payload.get("take_profit") not in (None, "") else None),
        trailing_mode=str(payload.get("trailing_mode") or "NONE"),
        trail_distance=(
            Decimal(str(payload["trail_distance"])) if payload.get("trail_distance") not in (None, "") else None
        ),
        close_lots=(
            int(payload["close_lots"])
            if payload.get("close_lots") not in (None, "") and int(payload["close_lots"]) > 0
            else None
        ),
        intent_hint=str(payload.get("intent_hint") or "UNKNOWN").strip().upper(),
        account_id=int(payload["account_id"]) if payload.get("account_id") else None,
        strategy_version_pk=(int(payload["strategy_version_pk"]) if payload.get("strategy_version_pk") else None),
        status=str(payload.get("status") or "PENDING"),
        created_at=_optional_datetime(payload.get("created_at")),
        expires_at=_optional_datetime(payload.get("expires_at")),
    )


def _minutes(interval: str) -> int:
    if interval == "day":
        return 1440
    if interval.endswith("h"):
        return int(interval[:-1]) * 60
    return int(interval.removesuffix("m"))


def _interval_name(minutes: int) -> str:
    # 与 STRATEGY_PLAN/Parquet 周期标签一致（60m/4h/day）；返回 "1h" 会让
    # ``ctx.history(symbol, ctx.interval)`` 与 "60m" 订阅不匹配。
    if minutes == 1440:
        return "day"
    if minutes == 240:
        return "4h"
    return f"{minutes}m"
