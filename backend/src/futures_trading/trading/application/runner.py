"""回测报告与高级 API（runner）。

runner 是回测的统一入口：组装行情/时钟/撮合器/引擎 → 跑 → 指标 → 报告。
前端（M3）与参数扫描都通过它调用。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal

from ...common.errors import ValidationError
from ...common.types import Money
from ..infrastructure.backtest.backtest_broker import BacktestBroker
from ..infrastructure.backtest.engine import BacktestConfig, BacktestEngine, BacktestResult
from ..infrastructure.backtest.market_data import BacktestMarketData
from .metrics import InstanceMetrics, compute_instance_metrics
from .report_meta import build_roll_meta, interval_label_from_minutes
from .roll import normalize_contracts

ENGINE_VERSION = "m4-a"


@dataclass(frozen=True)
class BacktestReport:
    """完整回测报告（JSON 可序列化）。"""

    run_id: str
    config: dict[str, object]
    metrics: dict[str, object]
    equity_curve: list[dict[str, object]] = field(default_factory=list)
    trades: list[dict[str, object]] = field(default_factory=list)
    signal_stats: dict[str, int] = field(default_factory=dict)
    created_at: datetime | None = None
    # B8-B：IR 回测的结构化状态事件（与 strategy_state_events 同 schema）。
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
            "equity_points": len(self.equity_curve),
            "trade_count": len(self.trades),
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
        if include_equity:
            data["equity_curve"] = self.equity_curve
        if include_trades:
            data["trades"] = self.trades
        return data


def run_backtest(
    config: BacktestConfig,
    bars_by_symbol: dict[str, list],
    instruments: dict,
    run_id: str = "bt-run",
    *,
    progress_callback: Callable[[int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> BacktestReport:
    """执行一次回测并产出报告。

    bars_by_symbol: symbol -> 按时间升序的 Bar 列表（见 common.market_data_dto.Bar）
    instruments: symbol -> Instrument
    """
    if config.cost_model is None:
        # INV-COST-13/16：缺成本配置即失败，不静默回退旧 1 tick/10 元默认。
        raise ValidationError("回测缺少 CostModel：必须由 backtest_service 用 DB 成本配置构建")
    # R-11.13 / F4：单品种单标签（主连 rbl8 + 近期真实合约 → {symbol}9999）。
    # 归一必须在建时间轴之前完成，否则同品种会出现双合约持仓。
    bars_by_symbol = normalize_contracts(bars_by_symbol)
    market_data = BacktestMarketData(bars_by_symbol)
    broker = BacktestBroker(
        initial_capital=Money(config.initial_capital),
        cost_model=config.cost_model,
        instruments=instruments,
    )
    engine = BacktestEngine(config, market_data, broker, instruments)
    result: BacktestResult = engine.run(
        progress_callback=progress_callback,
        cancel_check=cancel_check,
    )

    # 单笔风险预算 = 初始资金 × 单笔风险比例（用于 avg_loss_vs_budget）
    risk_budget = Decimal(config.initial_capital) * Decimal(config.risk_per_trade_pct)
    metrics: InstanceMetrics = compute_instance_metrics(
        result.equity_curve,
        result.trades,
        Decimal(config.initial_capital),
        risk_budget_per_trade=risk_budget,
    )

    signal_stats: dict[str, int] = {}
    for outcome in result.outcomes:
        signal_stats[outcome.status] = signal_stats.get(outcome.status, 0) + 1

    roll_cost = sum(
        (
            Decimal(str(event.get("cost")))
            for event in result.roll_events
            if str(event.get("cost", "")) not in ("", "NOT_APPLICABLE")
        ),
        Decimal("0"),
    )
    cost_summary = broker.cost_summary(roll_cost=roll_cost)

    # R-11.13：换月与周期字段（内置策略报告映射；不改用户策略报告字段）。
    # roll_count = 区间事件数（含空仓跳过），roll_executed_count = 实际成交数；
    # 无事件数据与区间内 0 事件必须可区分（F6）。
    universe = list(config.universe) or list(bars_by_symbol)
    has_roll_data = bool(
        config.roll_book is not None
        and any(config.roll_book.has_symbol(symbol) for symbol in universe)
    )
    roll_stats = (
        config.roll_book.stats(universe)
        if config.roll_book is not None
        else {
            "roll_count": 0,
            "roll_verified": 0,
            "roll_unverified": 0,
            "roll_tq_daily": 0,
            "roll_tdx": 0,
            "roll_tqsdk": 0,
            "roll_mapping_exceptions": 0,
        }
    )
    roll_count = int(roll_stats.get("roll_count", 0))
    roll_executed = sum(
        1 for event in result.roll_events if event.get("status") == "EXECUTED"
    )
    # B-6：只平旧（CLOSE_ONLY）不计入 roll_executed_count，单列计数供归因
    # （平旧腿是真实成交，手续费已进 roll_cost；开新未发生）。
    roll_close_only = sum(
        1 for event in result.roll_events if event.get("status") == "CLOSE_ONLY"
    )
    # 只汇总实际执行事件的 basis（= 实际开新价 − 实际平旧价），仅展示核对；
    # 口径：主连回测含换月基差（basis）损益——由真实平/开进 PnL，
    # 不另设价差成本项，roll_cost 只含两腿手续费。
    roll_gap = sum(
        (
            Decimal(str(event.get("basis") or "0"))
            for event in result.roll_events
            if event.get("status") == "EXECUTED"
        ),
        Decimal("0"),
    )
    # 事件文件整体缺失与“该品种无事件”必须分流：前者是数据缺省，报告要
    # 显式标记 NO_ROLL_DATA；后者才是“不适用”（P1-3）。
    # 三态推导与 CODE/IR 共用 ``report_meta.build_roll_meta``（R-11.12）。
    roll_meta = build_roll_meta(
        source_present=config.roll_book is None or config.roll_book.source_present,
        has_symbols=has_roll_data,
        event_count=roll_count,
        executed_count=roll_executed,
    )
    period = _period_label(config, bars_by_symbol)
    period_applicable = bool(period)

    return BacktestReport(
        run_id=run_id,
        config={
            "strategy_type": str(config.strategy_type),
            "param_version": config.param_version,
            "universe": list(config.universe),
            "params": dict(config.params),
            "initial_capital": str(config.initial_capital),
            "risk_per_trade_pct": str(config.risk_per_trade_pct),
            "stop_multiplier": str(config.stop_multiplier),
            "execution_price_type": str(config.execution_price_type),
            "cost": cost_summary,
            "engine_version": ENGINE_VERSION,
            # B-5：内置回测报告显式记录实际复权口径（与 CODE/IR 同一字段）。
            "roll_adjust": config.roll_adjust,
            "period": period,
            "execution_interval": period,
            "signal_intervals": [period] if period else [],
            # R-11.12：周期无法从 interval_minutes 推导时显式标记不适用，
            # 不用空值/`-`/0 冒充缺失（旧报告无该字段由前端标“历史未记录”）。
            "execution_interval_applicable": period_applicable,
            "signal_intervals_applicable": period_applicable,
            # 换月事件与实盘 roll_plans 同构（设计 §13）；事件 cost 来自
            # broker 实际手续费，roll_cost 是这些事件的合计（不含价差）。
            "roll_events": [dict(row) for row in result.roll_events],
            "roll_count": roll_meta.count,
            "roll_executed_count": roll_meta.executed_count,
            "roll_close_only_count": roll_close_only,
            "roll_applicable": roll_meta.applicable,
            "roll_status": roll_meta.status,
            "roll_reason": roll_meta.reason,
            # basis 只记录（实际开新价 − 实际平旧价）；口径：主连回测含换月
            # 基差（basis）损益，不含额外价差成本项，roll_cost 仅两腿手续费。
            "roll_gap": str(roll_gap),
            "roll_basis": str(roll_gap),
            "roll_pnl_policy": "main-continuous PnL includes roll basis; no extra spread cost",
            "roll_verified": int(roll_stats.get("roll_verified", 0)),
            "roll_unverified": int(roll_stats.get("roll_unverified", 0)),
            "roll_tq_daily": int(roll_stats.get("roll_tq_daily", 0)),
            "roll_tdx": int(roll_stats.get("roll_tdx", 0)),
            "roll_tqsdk": int(roll_stats.get("roll_tqsdk", 0)),
            "roll_mapping_exceptions": int(
                roll_stats.get("roll_mapping_exceptions", 0)
            ),
            # 运行期不变量风险（同品种双合约/账本不一致），正常为空。
            "risk_events": [dict(row) for row in result.risk_events],
        },
        metrics={
            "total_pnl": str(metrics.total_pnl),
            "total_return_pct": str(round(metrics.total_return_pct, 4)),
            "max_drawdown_pct": str(round(metrics.max_drawdown_pct, 4)),
            "sharpe": str(round(metrics.sharpe, 4)),
            "win_rate_pct": str(round(metrics.win_rate_pct, 2)),
            "profit_factor": str(round(metrics.profit_factor, 4)),
            "trade_count": metrics.trade_count,
            "round_trips": metrics.round_trips,
            "avg_win": str(round(metrics.avg_win, 4)),
            "avg_loss": str(round(metrics.avg_loss, 4)),
            "avg_loss_vs_budget_pct": str(round(metrics.avg_loss_vs_budget_pct, 2)),
            "years": str(round(metrics.years, 3)),
        },
        equity_curve=[
            {"ts": ts.isoformat(), "equity": str(e)} for ts, e in result.equity_curve
        ],
        trades=[
            {k: _json_safe(v) for k, v in t.items()}
            for t in result.trades
        ],
        signal_stats=signal_stats,
    )


def _period_label(config: BacktestConfig, bars_by_symbol: dict[str, list]) -> str:
    """报告周期：优先由 bars 的 interval_minutes 推导（真实数据），无法推导回退任务 interval。"""
    for bars in bars_by_symbol.values():
        if bars:
            label = interval_label_from_minutes(int(bars[0].interval_minutes))
            if label:
                return label
    return config.interval or ""


def _json_safe(value: object) -> object:
    """Decimal/datetime → JSON/PG-JSONB 可序列化形式。"""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


__all__ = ["BacktestReport", "run_backtest", "asdict"]
