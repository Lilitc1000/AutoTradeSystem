"""Strategy IR v1 回测运行时的纯函数 helper 与事件时钟常量。

从 ``strategy_ir_runtime`` 原样搬出，函数体不改；供回测运行时、live intent book
与 live IR mixin 共享。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal

from .....common.market_data_dto import Bar
from .strategy_ir_types import FALSE, TRUE, UNKNOWN

# INV-RT-03：最近闭合 bar 距事件超过 2 个周期即视为数据缺口。
STALE_GAP_MULTIPLIER = 2
# 回测中状态事件的时间线违规最多保留的样本数（避免异常报告无限增长）。
MAX_LOOKAHEAD_VIOLATIONS = 50


# ---------------------------------------------------------------------- 纯函数
def _comparable_ts(ts: datetime) -> datetime:
    """统一到同一基准比较时间戳（只去 tzinfo，不做时区换算，AGENTS #1）。"""
    return ts.replace(tzinfo=None)


def _bar_close_ts(bar: Bar) -> datetime:
    """bar 的事件时间：``ts + interval``（INV-RT-01）。"""
    return bar.ts + timedelta(minutes=bar.interval_minutes)


def _as_int(value: object, default: int = 0) -> int:
    """契约中的整数参数 → int；非法/布尔按默认值处理（不静默改语义）。"""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _fingerprint(bar: Bar) -> tuple[object, ...]:
    return (
        bar.ts,
        Decimal(bar.open),
        Decimal(bar.high),
        Decimal(bar.low),
        Decimal(bar.close),
        Decimal(bar.volume),
        bar.contract,
    )


def _intent_key(
    instance_id: str,
    rule_id: str,
    symbol: str,
    action: str,
    direction: str,
    signal_bar_close_ts: datetime,
) -> str:
    """确定性幂等键（INV-EX-04）；重复创建命中同一 intent。"""
    import hashlib

    payload = "|".join(
        [
            instance_id,
            rule_id,
            symbol,
            action,
            direction,
            signal_bar_close_ts.isoformat(),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _compare(cmp_op: str, left: Decimal | str, right: Decimal | str) -> str:
    if isinstance(left, str) or isinstance(right, str):
        if cmp_op == "EQ":
            return TRUE if left == right else FALSE
        if cmp_op == "NE":
            return TRUE if left != right else FALSE
        return UNKNOWN
    if cmp_op == "GT":
        return TRUE if left > right else FALSE
    if cmp_op == "GTE":
        return TRUE if left >= right else FALSE
    if cmp_op == "LT":
        return TRUE if left < right else FALSE
    if cmp_op == "LTE":
        return TRUE if left <= right else FALSE
    if cmp_op == "EQ":
        return TRUE if left == right else FALSE
    if cmp_op == "NE":
        return TRUE if left != right else FALSE
    return UNKNOWN


def _indicator_refs(node: Mapping[str, object]) -> list[tuple[str, str, dict[str, object]]]:
    op = node.get("op")
    refs: list[tuple[str, str, dict[str, object]]] = []
    if op in ("AND", "OR"):
        args = node.get("args")
        if isinstance(args, list):
            for arg in args:
                if isinstance(arg, dict):
                    refs.extend(_indicator_refs(arg))
        return refs
    if op == "NOT":
        arg = node.get("arg")
        if isinstance(arg, dict):
            refs.extend(_indicator_refs(arg))
        return refs
    if op != "CMP":
        return refs
    for key in ("left", "right"):
        operand = node.get(key)
        if not isinstance(operand, dict):
            continue
        kind = str(operand.get("kind") or "")
        tf = str(operand.get("tf") or "")
        if kind == "INDICATOR":
            params = operand.get("params")
            refs.append(
                (
                    tf,
                    str(operand.get("name") or ""),
                    dict(params) if isinstance(params, dict) else {},
                )
            )
        elif kind == "VOLUME_RATIO":
            refs.append((tf, "volume_ma", {"period": _as_int(operand.get("period"))}))
    return refs
