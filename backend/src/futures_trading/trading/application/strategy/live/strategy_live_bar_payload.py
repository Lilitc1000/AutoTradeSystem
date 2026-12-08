"""策略实盘 bar payload 解析：源频道 JSON → Bar 与总线值转换（F-82/C5）。

纯函数，不碰 DB/Redis/总线。三态（final/provisional/partial）与周期标签
口径保持与原进程内实现逐字一致：缺字段/非 bool 一律 fail-closed 为非终态。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal

from .....common.market_data_dto import Bar
from .....common.types import Price, Quantity
from ....domain.strategy_contract import TIMEFRAME_MINUTES

_TF_BY_MINUTES: dict[int, str] = {
    minutes: timeframe for timeframe, minutes in TIMEFRAME_MINUTES.items()
}


def _decimal(value: object) -> Decimal | None:
    """总线 JSON 数值 → Decimal；空/非法返回 None（调用方按缺失处理）。"""
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return None


def _is_close_fill(payload: Mapping[str, object]) -> bool:
    """trade.fill 是否为平仓（含 SHFE 平今/平昨）；无 offset 视为未知。"""
    offset = str(payload.get("offset") or "").strip().upper()
    return offset.startswith("CLOSE")


_CONTRACT_SYMBOL_RE = re.compile(r"^[A-Za-z]+")


def _symbol_from_contract(contract: object) -> str:
    """合约代码去数字派生品种（rb2701→rb）；无法识别返回空串。

    统一小写以匹配注册表/ownership key（郑商所合约如 SR601 的 CTP
    InstrumentID 为大写）。
    """
    text = str(contract or "").strip().rsplit(".", 1)[-1]
    match = _CONTRACT_SYMBOL_RE.match(text)
    return match.group(0).lower() if match else ""


def _int_or_none(value: object) -> int | None:
    """总线值 → int；缺失/非法返回 None（调用方按缺失 fail-closed）。"""
    if value in (None, ""):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _payload_to_bar(payload: dict) -> Bar:
    # F-82：三态透传。缺字段/非 bool → None（fail-closed 非终态），
    # 不能默认 True，否则旧发布端的 forming bar 会被当成定稿驱动决策。
    raw_final = payload.get("final")
    return Bar(
        symbol=str(payload["symbol"]),
        interval_minutes=int(payload["interval_minutes"]),
        ts=datetime.fromisoformat(str(payload["ts"])),
        open=Price(Decimal(str(payload["open"]))),
        high=Price(Decimal(str(payload["high"]))),
        low=Price(Decimal(str(payload["low"]))),
        close=Price(Decimal(str(payload["close"]))),
        volume=Quantity(Decimal(str(payload["volume"]))),
        open_interest=Quantity(Decimal(str(payload.get("open_interest", 0)))),
        contract=str(payload.get("contract", "")),
        final=raw_final if isinstance(raw_final, bool) else None,
        # tick 兜底的暂定终态：透传后在 runtime 侧忽略，等 TQ final
        provisional=bool(payload.get("provisional", False)),
        # day 缺首根的 partial forming：同样只展示、不决策/不写历史
        partial=bool(payload.get("partial", False)),
    )


def _parse_live_bar(raw: object, allowed: set[str]) -> Bar | None:
    """源频道 payload → 可用于决策的 final bar；否则 None（静默跳过）。"""
    if not isinstance(raw, dict):
        return None
    try:
        bar = _payload_to_bar(raw)
    except (KeyError, ValueError, ArithmeticError, TypeError):
        return None
    timeframe = _TF_BY_MINUTES.get(bar.interval_minutes)
    if timeframe is None or timeframe not in allowed:
        return None
    # final/provisional/partial 门禁在 runtime 内统一执行；forming 只更新
    # 展示缓存，不允许推进水位/执行/信号。
    if bar.final is not True or bar.provisional or bar.partial:
        return None
    return bar
