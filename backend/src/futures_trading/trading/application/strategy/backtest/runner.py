"""回测报告容器（IR/CODE 共用）。

本模块只保留报告数据结构与 JSON 安全转换，供 ``ir_backtest``/
``strategy_backtest`` 组装结果。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True)
class BacktestReport:
    """完整回测报告（JSON 可序列化）。"""

    run_id: str
    config: dict[str, object]
    metrics: dict[str, object]
    equity_curve: list[dict[str, object]] = field(default_factory=list)
    trades: list[dict[str, object]] = field(default_factory=list)
    signal_stats: dict[str, int] = field(default_factory=dict)
    # 未执行信号按 “STATUS:规则/原因” 聚合的计数（如 REJECTED:R05_PORTFOLIO_DRAWDOWN）。
    # 仅用于报告可观测性；原始逐条原因仍在 result.outcomes（不写报告 JSONB）。
    signal_reject_reasons: dict[str, int] = field(default_factory=dict)
    created_at: datetime | None = None
    # IR 回测的结构化状态事件（与 strategy_state_events 同 schema）。
    # 回测只落 timeline.parquet，不写 strategy_state_events，也不进入报告 JSONB。
    timeline: list[dict[str, object]] = field(default_factory=list)

    def to_dict(
        self,
        *,
        include_equity: bool = True,
        include_trades: bool = True,
    ) -> dict[str, object]:
        data: dict[str, object] = {
            "run_id": self.run_id,
            "config": self.config,
            "metrics": self.metrics,
            "signal_stats": self.signal_stats,
            "signal_reject_reasons": self.signal_reject_reasons,
            "equity_points": len(self.equity_curve),
            "trade_count": len(self.trades),
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
        if include_equity:
            data["equity_curve"] = self.equity_curve
        if include_trades:
            data["trades"] = self.trades
        return data


def _json_safe(value: object) -> object:
    """Decimal/datetime → JSON/PG-JSONB 可序列化形式。"""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


__all__ = ["BacktestReport", "_json_safe", "asdict"]
