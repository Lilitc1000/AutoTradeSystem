"""Strategy IR v1 回测运行时的共享类型与三值/phase 常量。

从 ``strategy_ir_runtime`` 原样搬出，类/字段/常量定义不改；回测运行时、live mixin
与测试统一从这里导入，避免把类型定义留在运行时的 facade 模块。
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from futures_trading.common.order_contract import Direction

from .....common.errors import ValidationError
from .....common.market_data_dto import Bar
from .....common.types import ZERO
from ....domain.strategy_ir.indicators import compute_indicator

TRUE = "TRUE"
FALSE = "FALSE"
UNKNOWN = "UNKNOWN"

# INV-RT-04：事件 phase 排序（换月 < 执行成交 < 保护单 < 信号评估 < 持久化）。
PHASE_ROLL = 0
PHASE_EXECUTION = 1
PHASE_PROTECTION = 2
PHASE_SIGNAL = 3
PHASE_PERSIST = 4


class LookaheadViolation(ValidationError):
    """回测读取了 ``close_ts > event_ts`` 的未来 bar（INV-RT-11）。

    违规时整个回测任务必须 FAILED，不得产出成功报告。
    """

    def __init__(self, message: str, *, violations: list[dict[str, object]] | None = None) -> None:
        super().__init__(message)
        self.violations = list(violations or [])


@dataclass(frozen=True)
class IrEvent:
    """结构化状态事件（与 ``strategy_state_events`` 同字段语义）。"""

    seq: int
    event_type: str
    severity: str
    ts: datetime
    bar_close_ts: datetime | None
    symbol: str | None
    rule_id: str | None
    timeframe: str | None
    machine_state: str | None
    phase: str | None
    intent_id: str | None
    intent_status: str | None
    payload: dict[str, object]
    reason: str | None

    def to_dict(self) -> dict[str, object]:
        """时间线行（Parquet 列 + API 事件体）。"""
        return {
            "seq": self.seq,
            "event_type": self.event_type,
            "severity": self.severity,
            "ts": self.ts,
            "bar_close_ts": self.bar_close_ts,
            "symbol": self.symbol,
            "rule_id": self.rule_id,
            "timeframe": self.timeframe,
            "machine_state": self.machine_state,
            "phase": self.phase,
            "intent_id": self.intent_id,
            "intent_status": self.intent_status,
            "payload": dict(self.payload),
            "payload_json": json.dumps(self.payload, ensure_ascii=False, default=str),
            "reason": self.reason,
        }


@dataclass
class IrOwnership:
    """持仓归属（活动记录；平到 0 置 ``released_at``）。

    换月（INV-ROLL-11）：平旧腿成交**不递减** ``remaining_qty``，只累加
    ``closed_for_roll_qty``；开新成交后才把 ``contract`` 指向新合约并重设
    ``remaining_qty``，避免平旧触发普通 FLAT 释放。
    """

    rule_id: str
    contract: str
    direction: str
    opened_qty: Decimal
    remaining_qty: Decimal
    acquired_at: datetime
    released_at: datetime | None = None
    release_reason: str | None = None
    closed_for_roll_qty: Decimal = ZERO


@dataclass
class IrIntent:
    """OrderIntent（回测内存对象，状态与设计 §6 一致）。"""

    intent_id: str
    intent_key: str
    rule_id: str
    symbol: str
    contract: str
    action: str
    direction: str
    quantity: Decimal
    signal_bar_close_ts: datetime
    signal_bar_close: Decimal
    signal_timeframe: str
    execution_timeframe: str
    execution_open_ts: datetime
    reason: str | None = None
    status: str = "PENDING"
    stop: dict[str, object] | None = None
    take_profit: dict[str, object] | None = None
    protection: str | None = None
    # CTP-C：信号 bar 来源（ctp/tq/tq_fallback）；回测未注入时为 None
    bar_source: str | None = None


@dataclass
class IrProtection:
    """回测本地保护单（止损/止盈，不进入 PENDING intent 队列）。

    保护单在开仓成交后按信号时刻 ATR/价格注册，按执行 bar 的 high/low 触发；
    触发后走与规则 CLOSE 相同的成交/归属释放路径，并在事件与成交行标记
    ``protection=STOP_LOSS|TAKE_PROFIT``，便于报告统计生效情况。
    """

    rule_id: str
    symbol: str
    contract: str
    direction: str
    quantity: Decimal
    intent_id: str
    stop_price: Decimal | None = None
    stop_kind: str | None = None
    take_profit_price: Decimal | None = None
    take_profit_kind: str | None = None


@dataclass
class _RuleState:
    """单个 ``(symbol, rule)`` 的独立状态。"""

    machine_state: str | None = None
    phase: str | None = None
    reason: str | None = None
    last_bars: dict[str, datetime] = field(default_factory=dict)
    cooldown: dict[str, int] = field(default_factory=dict)
    data_gap: bool = False
    error_state: str = "NORMAL"
    last_condition: str | None = None
    last_evaluated_by_tf: dict[str, datetime] = field(default_factory=dict)


@dataclass
class _Position:
    """回测账户持仓（同合约单向；v1 不支持锁仓）。"""

    symbol: str
    contract: str
    direction: Direction
    quantity: Decimal
    avg_price: Decimal
    multiplier: Decimal


@dataclass(frozen=True)
class ConditionResult:
    """条件树求值结果（三值 + 用到的 bar + 数据缺口标记）。"""

    value: str
    used_bars: list[tuple[str, datetime]] = field(default_factory=list)
    data_gap: bool = False


class _IndicatorSeries:
    """单指标/单 (symbol,tf) 的增量序列（每根闭合 bar 追加一个值）。

    缓存键含 ``(symbol, tf, indicator, params, bar_close_ts)``；同一事件重复
    求值返回同一值（INV-RT-10）。序列值允许为 ``None``（lookback 不足）。
    """

    __slots__ = ("name", "params", "interval_minutes", "close_ts", "values", "state")

    def __init__(
        self,
        name: str,
        params: Mapping[str, object],
        interval_minutes: int,
    ) -> None:
        self.name = name
        self.params = dict(params)
        self.interval_minutes = interval_minutes
        self.close_ts: list[datetime] = []
        self.values: list[Decimal | None] = []
        self.state: dict[str, object] = {}

    def append(self, bars: Sequence[Bar]) -> None:
        """按已闭合 bar 顺序追加一根的新值。"""
        bar = bars[-1]
        value = compute_indicator(self.name, self.params, bars, self.state)
        self.close_ts.append(bar.ts + timedelta(minutes=self.interval_minutes))
        self.values.append(value)

    def value_at(self, event_ts: datetime, offset: int = 0) -> tuple[Decimal | None, datetime | None]:
        """``close_ts <= event_ts`` 往前 ``offset`` 根的值与 bar 闭合时间。"""
        pos = bisect_right(self.close_ts, event_ts)
        index = pos - 1 - offset
        if index < 0:
            return None, None
        return self.values[index], self.close_ts[index]

    def latest_close_ts(self, event_ts: datetime) -> datetime | None:
        pos = bisect_right(self.close_ts, event_ts)
        return self.close_ts[pos - 1] if pos else None
