"""批次 3 A2：内置双周期运行时与经典单周期对拍支撑（测试用）。

只被 A2 验收测试调用；不修改业务代码。核心职责：
- 用同一份 BacktestConfig/行情/成本，分别跑经典 ``run_backtest`` 与
  ``BuiltinSignalRuntime + MultiPeriodBacktestEngine``；
- 把结果整理成与 A0 基线同构的业务字段（metrics/equity/trades/roll/cost/
  signal/risk），逐项 diff。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.market_data_dto import Bar
from futures_trading.trading.application.roll import normalize_contracts
from futures_trading.trading.application.strategy.backtest.backtest_service import load_inputs
from futures_trading.trading.application.strategy.backtest.builtin_signal_runtime import (
    BuiltinSignalRuntime,
)
from futures_trading.trading.application.strategy.backtest.engine import BacktestResult
from futures_trading.trading.application.strategy.backtest.metrics import compute_instance_metrics
from futures_trading.trading.application.strategy.backtest.runner import BacktestReport, run_backtest
from futures_trading.trading.application.strategy.backtest.strategy_backtest import (
    MultiPeriodBacktestEngine,
)
from futures_trading.trading.application.strategy.signals import SignalGenerator
from futures_trading.trading.infrastructure.market_data.parquet_store import DATA_ROOT
from tests.support import backtest_equivalence_baseline as h
from tests.support.cost import legacy_cost_model


def interval_minutes(interval: str) -> int:
    """把报告周期标签换算成分钟数。"""
    if interval == "day":
        return 1440
    return int(interval.removesuffix("m"))


def run_builtin_bars(
    config: Any,
    signal_bars: list[Bar],
    execution_bars: list[Bar],
    instruments: dict[str, Any],
    *,
    symbol: str = "rb",
    generator: SignalGenerator | None = None,
) -> tuple[BacktestResult, BuiltinSignalRuntime]:
    """用给定 signal/execution 序列跑内置双周期引擎（单品种测试口径）。"""
    if not signal_bars:
        raise ValueError("signal_bars 不能为空")
    runtime = BuiltinSignalRuntime(config, instruments, generator=generator)
    engine = MultiPeriodBacktestEngine(
        runtime,
        {(symbol, signal_bars[0].interval_minutes): list(signal_bars)},
        {symbol: list(execution_bars)},
        roll_book=config.roll_book,
        roll_adjust=config.roll_adjust,
    )
    return engine.run(), runtime


def run_builtin_case(
    case: h.Case, *, generator: SignalGenerator | None = None
) -> tuple[BacktestResult, BuiltinSignalRuntime]:
    """跑 A0 固定样本的 signal==execution 版本。"""
    config = h._case_config(case)
    chosen = generator
    if chosen is None and case.scripted:
        chosen = h.ScriptedGenerator(dict(case.scripted))
    bars = list(case.bars)
    return run_builtin_bars(
        config,
        bars,
        bars,
        {"rb": get_instrument("rb")},
        generator=chosen,
    )


def result_fields(
    result: BacktestResult,
    runtime: BuiltinSignalRuntime,
    *,
    initial_capital: Decimal,
    risk_per_trade_pct: Decimal,
) -> dict[str, Any]:
    """把 BacktestResult 整理成 runner 报告同构的业务字段。"""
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
    metrics = compute_instance_metrics(
        result.equity_curve,
        result.trades,
        initial_capital,
        risk_budget_per_trade=initial_capital * risk_per_trade_pct,
    )
    return {
        "trades": h._jsonable(result.trades),
        "equity_curve": [
            {"ts": ts.isoformat(), "equity": str(equity)}
            for ts, equity in result.equity_curve
        ],
        "roll_events": h._jsonable(result.roll_events),
        "risk_events": h._jsonable(result.risk_events),
        "signal_stats": signal_stats,
        "final_equity": str(result.final_equity),
        "bars_processed": len(result.equity_curve),
        "metrics": {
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
        "cost": runtime.broker.cost_summary(roll_cost=roll_cost),
    }


def classic_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """从 A0/runner 报告 payload 中取同名业务字段。"""
    config = payload["config"]
    return {
        "trades": payload["trades"],
        "equity_curve": payload["equity_curve"],
        "roll_events": config["roll_events"],
        "risk_events": config["risk_events"],
        "signal_stats": payload["signal_stats"],
        "final_equity": payload["final_equity"],
        "bars_processed": payload["bars_processed"],
        "metrics": payload["metrics"],
        "cost": config["cost"],
    }


def synthetic_fields(
    case: h.Case, *, generator: SignalGenerator | None = None
) -> tuple[dict[str, Any], dict[str, Any], BacktestResult]:
    """signal==execution 固定样本：返回经典/内置的六域业务字段。"""
    config = h._case_config(case)
    result, runtime = run_builtin_case(case, generator=generator)
    actual = result_fields(
        result,
        runtime,
        initial_capital=config.initial_capital,
        risk_per_trade_pct=config.risk_per_trade_pct,
    )
    expected = classic_fields(h.run_synthetic_case(case))
    return expected, actual, result


def synthetic_diffs(case: h.Case) -> tuple[list[str], BacktestResult, dict[str, Any]]:
    """signal==execution 固定样本：内置双周期 vs 经典单周期逐项 diff。"""
    expected, actual, result = synthetic_fields(case)
    return h.diff_payload(expected, actual), result, actual


def real_data_missing(interval: str) -> bool:
    return not (DATA_ROOT / "bars" / interval / "rb.parquet").exists()


def real_fields(
    interval: str,
) -> tuple[dict[str, Any], dict[str, Any], BacktestReport, BacktestResult]:
    """signal==execution 真实 rb：返回经典/内置的六域业务字段。"""
    spec = h._real_spec(interval)
    config, bars, instruments = load_inputs(spec, legacy_cost_model(symbol="rb"))
    normalized = normalize_contracts(bars)
    classic = run_backtest(
        config, bars, instruments, run_id=f"a2-builtin-{interval}"
    )
    result, runtime = run_builtin_bars(
        config,
        normalized["rb"],
        normalized["rb"],
        instruments,
    )
    actual = result_fields(
        result,
        runtime,
        initial_capital=config.initial_capital,
        risk_per_trade_pct=config.risk_per_trade_pct,
    )
    expected = classic_fields(h._report_payload(classic, bars_processed=len(classic.equity_curve)))
    return expected, actual, classic, result


def real_diffs(
    interval: str,
) -> tuple[list[str], BacktestReport, BacktestResult]:
    """signal==execution 真实 rb：内置双周期 vs 经典单周期逐项 diff。"""
    expected, actual, classic, result = real_fields(interval)
    return h.diff_payload(expected, actual), classic, result


def trend_roll_case() -> h.Case:
    """真实 TrendATR（非脚本生成器）的换月样本，覆盖 adj/raw 双序列。"""
    case = next(
        item for item in h.synthetic_cases() if item.name == "roll_with_position"
    )
    return replace(case, name="roll_trend_atr", scripted=(), expected_risk_rules=())


def make_bars(
    *,
    interval: str,
    start: datetime,
    count: int,
    price: Decimal,
    step: Decimal,
) -> list[Bar]:
    """构造连续 bar；用于双周期时序/无未来函数用例。"""
    minutes = interval_minutes(interval)
    bars: list[Bar] = []
    previous = price
    for index in range(count):
        close = price + step * index
        bars.append(
            Bar(
                symbol="rb",
                interval_minutes=minutes,
                ts=start,
                open=previous,
                high=max(previous, close) + Decimal("2"),
                low=min(previous, close) - Decimal("2"),
                close=close,
                volume=Decimal("100"),
                contract="rb9999",
            )
        )
        previous = close
        start = start + timedelta(minutes=minutes)
    return bars
