"""回测报告 meta 统一推导（批次 3 A4 / R-11.12）。

三路报告（内置 ``runner.run_backtest``、CODE ``build_strategy_report``、
IR ``build_ir_report``）共用本模块，保证 ``execution_interval`` /
``signal_intervals`` / ``roll_*`` 的取值口径一致：

- 周期由 ``interval_minutes`` 推导，使用系统标准周期标签（``60m``/``4h``/``day``），
  不把缺失周期渲染成 ``-``；
- 换月三态：``UNAVAILABLE/NO_ROLL_DATA``（事件文件缺失）、
  ``NOT_APPLICABLE/NO_EVENT_DATA``（该品种无事件数据）、
  ``APPLIED/NO_EVENT_IN_RANGE``（区间内 0 事件）、``APPLIED``（真实事件）。
- 只推导新报告字段；历史报告 JSONB 缺字段时**不伪造**，由前端按
  「不适用（历史任务未记录）」展示。
"""

from __future__ import annotations

from dataclasses import dataclass

# 系统标准周期标签（与 SUPPORTED_TIMEFRAMES、扫描表单保持同一组短标签）。
_INTERVAL_LABELS: dict[int, str] = {
    1: "1m",
    3: "3m",
    5: "5m",
    15: "15m",
    30: "30m",
    60: "60m",
    240: "4h",
    1440: "day",
}

ROLL_STATUS_APPLIED = "APPLIED"
ROLL_STATUS_NOT_APPLICABLE = "NOT_APPLICABLE"
ROLL_STATUS_UNAVAILABLE = "UNAVAILABLE"

ROLL_REASON_NO_ROLL_DATA = "NO_ROLL_DATA"
ROLL_REASON_NO_EVENT_DATA = "NO_EVENT_DATA"
ROLL_REASON_NO_EVENT_IN_RANGE = "NO_EVENT_IN_RANGE"
ROLL_REASON_DISABLED = "ROLL_DISABLED"


@dataclass(frozen=True)
class RollMeta:
    """报告换月 meta；``applicable=False`` 时前端应显示“不适用”。"""

    applicable: bool
    status: str
    reason: str
    count: int
    executed_count: int


def interval_label_from_minutes(minutes: int) -> str:
    """把 bar 的 ``interval_minutes`` 转成报告周期标签。

    未知分钟数保守输出 ``{minutes}m``，不返回空串；``<=0`` 才视为无法推导。
    """
    if minutes <= 0:
        return ""
    known = _INTERVAL_LABELS.get(minutes)
    return known if known is not None else f"{minutes}m"


def build_roll_meta(
    *,
    source_present: bool = True,
    has_symbols: bool | None = None,
    event_count: int = 0,
    executed_count: int = 0,
    roll_mode: str = "auto",
) -> RollMeta:
    """按统一三态推导换月 meta。

    ``has_symbols=None`` 表示调用方未提供“事件文件是否含该品种 key”：
    此时用 ``event_count > 0`` 作为退路（测试/旧调用方），不凭空宣称“不适用”。
    """
    if roll_mode == "none":
        return RollMeta(
            applicable=False,
            status=ROLL_STATUS_NOT_APPLICABLE,
            reason=ROLL_REASON_DISABLED,
            count=event_count,
            executed_count=executed_count,
        )
    if not source_present:
        return RollMeta(
            applicable=False,
            status=ROLL_STATUS_UNAVAILABLE,
            reason=ROLL_REASON_NO_ROLL_DATA,
            count=event_count,
            executed_count=executed_count,
        )
    has_data = event_count > 0 if has_symbols is None else has_symbols
    if not has_data:
        return RollMeta(
            applicable=False,
            status=ROLL_STATUS_NOT_APPLICABLE,
            reason=ROLL_REASON_NO_EVENT_DATA,
            count=event_count,
            executed_count=executed_count,
        )
    if event_count == 0:
        return RollMeta(
            applicable=True,
            status=ROLL_STATUS_APPLIED,
            reason=ROLL_REASON_NO_EVENT_IN_RANGE,
            count=0,
            executed_count=executed_count,
        )
    return RollMeta(
        applicable=True,
        status=ROLL_STATUS_APPLIED,
        reason="",
        count=event_count,
        executed_count=executed_count,
    )


__all__ = [
    "RollMeta",
    "build_roll_meta",
    "interval_label_from_minutes",
]
