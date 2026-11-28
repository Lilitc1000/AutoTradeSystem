"""用户策略的多周期回测引擎。

时间语义与 M4-0 一致：bar.ts 起点，事件时间 = ts+interval。
同一时间戳先撮合执行周期（默认 1m），再触发信号周期（15m/60m）回调；
信号产生的订单等下一根执行 bar 才成交。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from ...common.contract_key import contract_key
from ...common.errors import ValidationError
from ...common.trading_calendar import trading_day_of
from ..domain.model.order import PriceType
from ..infrastructure.backtest.engine import BacktestCancelled, BacktestResult
from ..infrastructure.contract_chain import MainContractMap
from .dtos import Bar
from .metrics import compute_instance_metrics
from .roll import RollBook
from .runner import BacktestReport, _json_safe
from .strategy_runtime import StrategyRuntime


@dataclass(frozen=True)
class MultiPeriodBacktestConfig:
    """多周期回测元信息（写入报告，便于复现）。"""

    strategy_name: str
    code_hash: str
    params: dict[str, object]
    signal_intervals: tuple[str, ...]
    execution_interval: str
    subscriptions: tuple[tuple[str, str], ...]
    roll_adjust: str = "ratio"
    roll_count: int = 0
    roll_verified: int = 0
    roll_unverified: int = 0
    roll_tq_daily: int = 0
    roll_tdx: int = 0
    roll_tqsdk: int = 0
    roll_mapping_exceptions: int = 0
    roll_events: tuple[dict[str, object], ...] = ()


class MultiPeriodBacktestEngine:
    """在 StrategyRuntime 上重放历史：执行 bar + 信号 bar 合并时间轴。"""

    def __init__(
        self,
        runtime: StrategyRuntime,
        signal_bars: Mapping[tuple[str, int], list],
        execution_bars: Mapping[str, list],
        *,
        roll_book: RollBook | None = None,
        contract_map: MainContractMap | None = None,
        roll_adjust: str = "ratio",
        roll_pause_bars: int = 1,
        progress_callback: Callable[[int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        if runtime.external_fills:
            raise ValueError("多周期回测要求 BACKTEST runtime（BacktestBroker）")
        # 回测成交按下一根执行 bar 的开盘价 + 滑点，而不是信号 bar 的限价。
        runtime.order_price_type = PriceType.MARKET
        self.runtime = runtime
        self.roll_book = roll_book
        self.roll_adjust = roll_adjust
        self.roll_pause_bars = max(0, roll_pause_bars)
        self.progress_callback = progress_callback
        self.cancel_check = cancel_check
        self.signal_bars = {}
        for (symbol, minutes), bars in signal_bars.items():
            adjusted = roll_book.adjust_bars(bars, mode=roll_adjust) if roll_book else list(bars)
            self.signal_bars[(symbol, minutes)] = (
                contract_map.apply_to_bars(adjusted, symbol) if contract_map else adjusted
            )
        self.execution_bars = {
            symbol: (contract_map.apply_to_bars(bars, symbol) if contract_map else list(bars))
            for symbol, bars in execution_bars.items()
        }
        # INV-ADJ-1（fail-fast，路 A 设计 §1 Q2）：撮合/平旧价/权益只吃真实价。
        # signal_bars 走 adjust_bars（adj=True 合法），execution_bars 见 adj=True
        # 即拒绝，防止双序列在装配阶段就被混用。
        for symbol, bars in self.execution_bars.items():
            for bar in bars:
                if bar.adj:
                    raise ValidationError(
                        f"{symbol} 执行序列混入后复权 bar（INV-ADJ-1）：{bar.ts}"
                    )

    def run(self) -> BacktestResult:
        result = BacktestResult()
        self.runtime.start()

        events: dict[datetime, list[tuple[int, str, Bar]]] = defaultdict(list)
        total = 0
        for bars in self.signal_bars.values():
            for bar in bars:
                close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
                events[close_ts].append((1, "signal", bar))
                total += 1
        for bars in self.execution_bars.values():
            for bar in bars:
                close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
                events[close_ts].append((0, "exec", bar))
                total += 1
        if not events:
            return result

        timeline = sorted(events)
        total = max(total, 1)
        processed = 0
        last_pct = 0
        next_cancel = max(total // 100, 100)
        paused: dict[str, int] = {}
        roll_events = (
            sorted(
                [event for symbol in self.roll_book.symbols() for event in self.roll_book.events(symbol)],
                key=lambda event: event.ts,
            )
            if self.roll_book is not None
            else []
        )
        roll_index = 0
        current_trading_day: date | None = None

        for ts in timeline:
            # 交易日切换：今仓 → 昨仓（21:00 夜盘归下一交易日）。归属与经典
            # 回测/行情分桶同源，必须在撮合本事件 bar 之前完成。
            event_day = max(trading_day_of(bar.ts) for _order, _kind, bar in events[ts])
            if current_trading_day is None:
                current_trading_day = event_day
            elif event_day != current_trading_day:
                self.runtime.roll_to_new_trading_day()
                current_trading_day = event_day
            # 先执行已到期的换月（事件 ts 可能落在两根 bar 之间），
            # 再撮合执行 bar，最后触发信号。
            while roll_index < len(roll_events) and roll_events[roll_index].ts <= ts:
                event = roll_events[roll_index]
                broker = self.runtime.broker
                trades_before = len(broker.trade_log) if broker is not None else 0
                roll_result = self.runtime.roll_position(event)
                handled = roll_result.handled
                # P1-1：``qty`` 与内置引擎同口径 = **手数**（不是仓位桶数）。
                # roll_position 返回的是处理过的持仓桶数，报告需要实际平掉的
                # 手数，否则 1 个 10 手桶会被写成 1。
                roll_qty = (
                    sum(
                        (
                            Decimal(str(trade.get("quantity", 0)))
                            for trade in broker.trade_log[trades_before:]
                            if str(trade.get("offset")) == "CLOSE"
                        ),
                        Decimal("0"),
                    )
                    if broker is not None
                    else Decimal("0")
                )
                # CODE 侧同样记录实际执行结果，报告才能给出 roll_executed_count，
                # 不能把“事件存在”当成“已换月”（空仓跳过必须可区分）。
                # B-6：CLOSE_ONLY 分支——平旧腿是真实成交（平仓手数照记），
                # 未完成完整换月不计入 roll_executed_count；裁决快照随行落盘。
                if handled and roll_result.close_only:
                    row_status = "CLOSE_ONLY"
                elif handled:
                    row_status = "EXECUTED"
                else:
                    row_status = "SKIPPED_NO_POSITION"
                result.roll_events.append(
                    {
                        "symbol": event.symbol,
                        "ts": event.ts.isoformat(),
                        "old_contract": event.old_contract,
                        "new_contract": event.new_contract,
                        "old_price": str(event.old_price),
                        "new_price": str(event.new_price),
                        "status": row_status,
                        "qty": int(roll_qty),
                        "reason": roll_result.reason or None,
                        "verdict_action": roll_result.verdict_action,
                        "verdict_direction": roll_result.verdict_direction,
                        "verdict_ts": roll_result.verdict_ts,
                    }
                )
                if self.roll_pause_bars:
                    paused[event.symbol] = self.roll_pause_bars
                roll_index += 1
            for _order, kind, bar in sorted(events[ts], key=lambda item: (item[0], item[1])):
                if kind == "exec":
                    self.runtime.on_execution_bar(bar)  # type: ignore[arg-type]
                else:
                    symbol = bar.symbol  # type: ignore[attr-defined]
                    if paused.get(symbol, 0) > 0:
                        paused[symbol] -= 1
                    else:
                        result.outcomes.extend(self.runtime.on_signal_bar(bar))  # type: ignore[arg-type]
                processed += 1
            result.equity_curve.append((ts, Decimal(self.runtime.equity)))
            result.bars_processed += len(events[ts])

            if self.progress_callback is not None:
                pct = min(100, processed * 100 // total)
                if pct > last_pct:
                    last_pct = pct
                    self.progress_callback(pct)
            if self.cancel_check is not None and processed >= next_cancel:
                if self.cancel_check():
                    raise BacktestCancelled(f"回测已被取消（已处理 {processed}/{total} 根）")
                next_cancel = processed + max(total // 100, 100)

        if self.progress_callback is not None and last_pct < 100:
            self.progress_callback(100)
        broker = self.runtime.broker
        result.trades = list(broker.trade_log) if broker is not None else []
        result.final_equity = Decimal(self.runtime.equity)
        return result


def build_strategy_report(
    *,
    run_id: str,
    config: MultiPeriodBacktestConfig,
    result: BacktestResult,
    initial_capital: Decimal,
    risk_per_trade_pct: Decimal,
) -> BacktestReport:
    risk_budget = initial_capital * risk_per_trade_pct
    metrics = compute_instance_metrics(
        result.equity_curve,
        result.trades,
        initial_capital,
        risk_budget_per_trade=risk_budget,
    )
    signal_stats: dict[str, int] = {}
    for outcome in result.outcomes:
        signal_stats[outcome.status] = signal_stats.get(outcome.status, 0) + 1
    roll_executed_count = sum(
        1 for row in result.roll_events if str(row.get("status")) == "EXECUTED"
    )
    # B-6：只平旧（CLOSE_ONLY）不计入 roll_executed_count，单列计数。
    roll_close_only_count = sum(
        1 for row in result.roll_events if str(row.get("status")) == "CLOSE_ONLY"
    )
    # P1-2：报告逐事件补 ``status``（与内置 runner 同口径：EXECUTED /
    # SKIPPED_NO_POSITION / SKIPPED_NO_BAR）。config.roll_events 是输入事件
    # （含区间内未触发/空仓），result.roll_events 才是运行期实际结果；按
    # (symbol, ts, old, new) 对齐后回填，禁止把“事件存在”当成“已换月”。
    runtime_rows = {
        (
            str(row.get("symbol", "")),
            str(row.get("ts", "")),
            contract_key(row.get("old_contract", "")),
            contract_key(row.get("new_contract", "")),
        ): row
        for row in result.roll_events
    }
    roll_events_report: list[dict[str, object]] = []
    for event_row in config.roll_events:
        row = dict(event_row)
        matched = runtime_rows.get(
            (
                str(row.get("symbol", "")),
                str(row.get("ts", "")),
                contract_key(row.get("old_contract", "")),
                contract_key(row.get("new_contract", "")),
            )
        )
        if matched is None:
            # 回测区间内该事件未触发（事件 ts 之后没有 bar）——与空仓跳过区分。
            row["status"] = "SKIPPED_NO_BAR"
            row["qty"] = 0
        else:
            row["status"] = str(matched.get("status") or "SKIPPED_NO_POSITION")
            row["qty"] = matched.get("qty", 0)
            # B-6：CLOSE_ONLY 分支原因与裁决快照（归因可审计）。
            row["reason"] = matched.get("reason")
            row["verdict_action"] = matched.get("verdict_action")
            row["verdict_direction"] = matched.get("verdict_direction")
            row["verdict_ts"] = matched.get("verdict_ts")
        roll_events_report.append(row)
    return BacktestReport(
        run_id=run_id,
        config={
            "strategy_type": "USER",
            "strategy_name": config.strategy_name,
            "code_hash": config.code_hash,
            "params": dict(config.params),
            "universe": sorted({symbol for symbol, _ in config.subscriptions}),
            "subscriptions": [
                {"symbol": symbol, "interval": interval}
                for symbol, interval in config.subscriptions
            ],
            "signal_intervals": list(config.signal_intervals),
            "execution_interval": config.execution_interval,
            "roll_mode": "l7_l8",
            "roll_adjust": config.roll_adjust,
            "roll_count": config.roll_count,
            "roll_verified": config.roll_verified,
            "roll_unverified": config.roll_unverified,
            "roll_tq_daily": config.roll_tq_daily,
            "roll_tdx": config.roll_tdx,
            "roll_tqsdk": config.roll_tqsdk,
            "roll_mapping_exceptions": config.roll_mapping_exceptions,
            # roll_events 保持输入事件的完整区间口径（含未触发/空仓事件），
            # roll_executed_count 才反映运行期真正成交的数量。
            "roll_events": roll_events_report,
            "roll_executed_count": roll_executed_count,
            "roll_close_only_count": roll_close_only_count,
            "initial_capital": str(initial_capital),
            "risk_per_trade_pct": str(risk_per_trade_pct),
            "engine_version": "m4-d",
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
            {"ts": ts.isoformat(), "equity": str(equity)} for ts, equity in result.equity_curve
        ],
        trades=[{k: _json_safe(v) for k, v in trade.items()} for trade in result.trades],
        signal_stats=signal_stats,
    )


__all__ = [
    "MultiPeriodBacktestConfig",
    "MultiPeriodBacktestEngine",
    "build_strategy_report",
]
