"""回测通用结果与取消异常。

经典单周期 ``BacktestEngine`` 已删除；回测执行只保留 IR 引擎
（``ir_backtest``）与 CODE ``StrategyRuntime`` + ``MultiPeriodBacktestEngine``。
本模块只剩两者共用的结果容器与取消信号，避免其它模块从具体引擎导入。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from .....common.types import ZERO
from .signal_pipeline import SignalOutcome


class BacktestCancelled(Exception):
    """回测任务被用户取消（worker 捕获后落 CANCELLED 状态）。"""


@dataclass
class BacktestResult:
    """回测产出（供 metrics 与 report 消费）。"""

    equity_curve: list[tuple[datetime, Decimal]] = field(default_factory=list)
    trades: list[dict[str, object]] = field(default_factory=list)
    outcomes: list[SignalOutcome] = field(default_factory=list)
    final_equity: Decimal = ZERO
    bars_processed: int = 0
    # 换月事件（设计 §13：与实盘 roll_plans 同构）。``cost`` 为该事件
    # 平旧+开新两腿手续费合计；无成交时保持 NOT_APPLICABLE，不填 0 冒充。
    roll_events: list[dict[str, object]] = field(default_factory=list)
    # 运行期不变量风险（设计 §4）：CONTRACT_CONFLICT / POSITION_MISMATCH 等，
    # 只拒绝该笔成交并记录，不让 InvariantViolationError 冒到任务状态。
    risk_events: list[dict[str, object]] = field(default_factory=list)
    pending_audit: list[dict[str, object]] = field(default_factory=list)
    pending_stats: dict[str, int] = field(default_factory=dict)


__all__ = [
    "BacktestCancelled",
    "BacktestResult",
]
