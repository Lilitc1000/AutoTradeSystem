"""用户策略的多周期回测引擎。

时间语义与 M4-0 一致：bar.ts 起点，事件时间 = ts+interval。
同一时间戳先撮合执行周期（默认 1m），再触发信号周期（15m/60m）回调；
信号产生的订单等下一根执行 bar 才成交。

A2 起 runtime 只依赖 ``MultiPeriodRuntime`` 协议：CODE 仍用
``StrategyRuntime``，内置策略用 ``BuiltinSignalRuntime``；事件时序、
换月先于撮合、同 ts 先执行后信号的顺序不因 runtime 类型变化。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, cast

from futures_trading.common.order_contract import PriceType

from .....common.contract_key import contract_key
from .....common.errors import ValidationError
from .....common.market_data_dto import Bar
from .....common.trading_calendar import trading_day_of
from ....infrastructure.backtest.backtest_broker import BacktestBroker
from ....infrastructure.market_data.contract_chain import MainContractMap
from ...roll import EventClockScheduler, RollBook, roll_status_from_handled
from .engine import BacktestCancelled, BacktestResult
from .metrics import compute_instance_metrics
from .report_meta import build_roll_meta
from .runner import BacktestReport, _json_safe
from .signal_pipeline import SignalOutcome


class MultiPeriodRuntime(Protocol):
    """多周期引擎所需的最小 runtime 面（CODE/内置各自实现）。"""

    external_fills: bool
    order_price_type: PriceType

    @property
    def broker(self) -> BacktestBroker | None: ...

    @property
    def equity(self) -> Decimal: ...

    def start(self) -> None: ...

    def roll_to_new_trading_day(self) -> None: ...

    def on_execution_bar(self, bar: Bar) -> None: ...

    def on_signal_bar(self, bar: Bar, *, raw_bar: Bar | None = None) -> list[SignalOutcome]: ...

    def on_signal_batch(self, batch: list[tuple[Bar, Bar | None]]) -> list[SignalOutcome]: ...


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
    warmup_bars: int = 0
    roll_count: int = 0
    roll_verified: int = 0
    roll_unverified: int = 0
    roll_tq_daily: int = 0
    roll_tdx: int = 0
    roll_tqsdk: int = 0
    roll_mapping_exceptions: int = 0
    roll_events: tuple[dict[str, object], ...] = ()
    # R-11.12：事件文件是否存在、事件文件是否含本次品种 key；两者一起决定
    # 换月三态（UNAVAILABLE / NOT_APPLICABLE / APPLIED）。None = 调用方未提供，
    # 由事件数退路推导，避免旧调用方被误标“不适用”。
    roll_source_present: bool = True
    roll_has_symbols: bool | None = None


class MultiPeriodBacktestEngine:
    """在 runtime 上重放历史：执行 bar + 信号 bar 合并时间轴。"""

    def __init__(
        self,
        runtime: MultiPeriodRuntime,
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
        # 内置 runtime 保持经典 BacktestConfig 的显式口径（默认 MARKET）。
        if not getattr(runtime, "preserve_order_price_type", False):
            runtime.order_price_type = PriceType.MARKET
        self.runtime = runtime
        self.roll_book = roll_book
        self.roll_adjust = roll_adjust
        self.roll_pause_bars = max(0, roll_pause_bars)
        self.progress_callback = progress_callback
        self.cancel_check = cancel_check
        self.signal_bars: dict[tuple[str, int], list[Bar]] = {}
        # 未复权信号序列：内置适配器用它做 raw sizing/换月取价（CODE 只用
        # ``signal_bars`` 的后复权形态，保持既有语义）。两者都按 contract_map
        # 打标签，但不互相转换价格。
        self.signal_bars_raw: dict[tuple[str, int], list[Bar]] = {}
        # Share one mapped raw list when execution bars and signal bars come
        # from the same loaded interval (e.g. 5m execution + 5m management).
        mapped_raw_by_input: dict[int, list[Bar]] = {}
        for (symbol, minutes), bars in signal_bars.items():
            adjusted = roll_book.adjust_bars(bars, mode=roll_adjust) if roll_book else list(bars)
            self.signal_bars[(symbol, minutes)] = (
                contract_map.apply_to_bars(adjusted, symbol) if contract_map else adjusted
            )
            raw_mapped = mapped_raw_by_input.get(id(bars))
            if raw_mapped is None:
                raw_mapped = contract_map.apply_to_bars(bars, symbol) if contract_map else list(bars)
                mapped_raw_by_input[id(bars)] = raw_mapped
            self.signal_bars_raw[(symbol, minutes)] = raw_mapped
        self.execution_bars = {}
        for symbol, bars in execution_bars.items():
            mapped = mapped_raw_by_input.get(id(bars))
            if mapped is None:
                mapped = contract_map.apply_to_bars(bars, symbol) if contract_map else list(bars)
                mapped_raw_by_input[id(bars)] = mapped
            self.execution_bars[symbol] = mapped
        # INV-ADJ-1（fail-fast，路 A 设计 §1 Q2）：撮合/平旧价/权益只吃真实价。
        # signal_bars 走 adjust_bars（adj=True 合法），execution_bars 见 adj=True
        # 即拒绝，防止双序列在装配阶段就被混用。
        for symbol, bars in self.execution_bars.items():
            for bar in bars:
                if bar.adj:
                    raise ValidationError(f"{symbol} 执行序列混入后复权 bar（INV-ADJ-1）：{bar.ts}")
        # A2c：执行周期在装配阶段注入 runtime；signal<execution 时由
        # BuiltinSignalRuntime 走 pending 分支，快执行不受影响。
        self.execution_interval_minutes = _execution_interval_minutes(self.execution_bars)
        setter = getattr(self.runtime, "set_execution_interval", None)
        if callable(setter) and self.execution_interval_minutes is not None:
            setter(self.execution_interval_minutes)

    def run(self) -> BacktestResult:
        result = BacktestResult()
        self.runtime.start()

        events: dict[datetime, list[tuple[int, str, Bar]]] = defaultdict(list)
        # 未复权信号 bar 按 (symbol, close_ts) 索引：同一根 bar 只可能出现一次，
        # 引擎传给 runtime 时 adj/raw 成对出现（内置用 raw，CODE 忽略）。
        raw_signal_bars: dict[tuple[str, int, datetime], Bar] = {}
        total = 0
        for (symbol, minutes), bars in self.signal_bars.items():
            raw_bars = self.signal_bars_raw[(symbol, minutes)]
            for bar, raw_bar in zip(bars, raw_bars, strict=True):
                close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
                events[close_ts].append((1, "signal", bar))
                raw_signal_bars[(symbol, bar.interval_minutes, close_ts)] = raw_bar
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
        process_rolls = getattr(self.runtime, "process_rolls", None)
        on_event_complete = getattr(self.runtime, "on_event_complete", None)
        roll_symbols = sorted({symbol for symbol, _minutes in self.signal_bars} | set(self.execution_bars))
        roll_events = (
            sorted(
                [
                    # B-2：事件文件 key 大小写不统一，events_for 统一把
                    # event.symbol 绑定到回测实际 symbol（普通小写、CZCE 大写），
                    # 保证 CODE runtime 的品种元数据/verdict 缓存按同形键命中。
                    event
                    for symbol in roll_symbols
                    for event in self.roll_book.events_for(symbol)
                ],
                key=lambda event: event.ts,
            )
            if self.roll_book is not None
            else []
        )
        roll_index = 0
        roll_scheduler = EventClockScheduler()
        current_trading_day: date | None = None

        priority_batch = bool(getattr(self.runtime, "priority_mode", False))
        for ts in timeline:
            # 交易日切换：今仓 → 昨仓（21:00 夜盘归下一交易日）。归属与经典
            # 回测/行情分桶同源，必须在撮合本事件 bar 之前完成。
            event_day = max(trading_day_of(bar.ts) for _order, _kind, bar in events[ts])
            if current_trading_day is None:
                current_trading_day = event_day
            elif event_day != current_trading_day:
                self.runtime.roll_to_new_trading_day()
                current_trading_day = event_day
            exec_bars_now = {bar.symbol: bar for order, kind, bar in events[ts] if kind == "exec"}
            # 先执行已到期的换月（事件 ts 可能落在两根 bar 之间），
            # 再撮合执行 bar，最后触发信号。
            if process_rolls is not None:
                # 内置适配器自行按执行序列交易日首根推进（经典 RollPolicy/
                # 价格锚/调度），只处理当前时间戳有执行 bar 的品种。
                result.roll_events.extend(process_rolls(ts, exec_bars_now))
            else:
                while roll_index < len(roll_events) and roll_scheduler.is_due(roll_events[roll_index].ts, ts):
                    event = roll_events[roll_index]
                    broker = self.runtime.broker
                    trades_before = len(broker.trade_log) if broker is not None else 0
                    # roll_position 只在内置 runtime 分支（process_rolls 为空）使用；
                    # 它不在共享 MultiPeriodRuntime 协议上，按运行时能力 cast 后调用。
                    roll_result = cast("Any", self.runtime).roll_position(event)
                    handled = roll_result.handled
                    # ``qty`` 与内置引擎同口径 = **手数**（不是仓位桶数）。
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
                    row_status = roll_status_from_handled(handled, roll_result.close_only)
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
            signal_batch_now: list[tuple[Bar, Bar | None]] = []
            for _order, kind, bar in sorted(events[ts], key=lambda item: (item[0], item[1])):
                if kind == "exec":
                    self.runtime.on_execution_bar(bar)
                else:
                    symbol = bar.symbol
                    if paused.get(symbol, 0) > 0:
                        paused[symbol] -= 1
                    else:
                        raw_signal_bar = raw_signal_bars.get((symbol, bar.interval_minutes, ts))
                        if priority_batch:
                            signal_batch_now.append((bar, raw_signal_bar))
                        else:
                            result.outcomes.extend(self.runtime.on_signal_bar(bar, raw_bar=raw_signal_bar))
                processed += 1
            if signal_batch_now:
                result.outcomes.extend(self.runtime.on_signal_batch(signal_batch_now))
            if on_event_complete is not None:
                on_event_complete(ts)
            result.equity_curve.append((ts, Decimal(self.runtime.equity)))
            result.bars_processed += len(exec_bars_now) if process_rolls is not None else len(events[ts])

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
        # 区间结束：未等到下一根执行 bar 的 pending 记 EXPIRED，不伪造成交。
        finalize = getattr(self.runtime, "finalize_pending", None)
        if callable(finalize):
            finalize()
        broker = self.runtime.broker
        result.trades = list(broker.trade_log) if broker is not None else []
        result.final_equity = Decimal(self.runtime.equity)
        risk_rows = getattr(self.runtime, "risk_events", None)
        if risk_rows is not None:
            result.risk_events = [dict(row) for row in risk_rows]
        audit_rows = getattr(self.runtime, "pending_audit", None)
        if audit_rows is not None:
            result.pending_audit = [dict(row) for row in audit_rows]
        pending_stats = getattr(self.runtime, "pending_stats", None)
        if isinstance(pending_stats, Mapping):
            result.pending_stats = {str(key): int(value) for key, value in pending_stats.items()}
        return result


def _execution_interval_minutes(
    execution_bars: Mapping[str, list[Bar]],
) -> int | None:
    for bars in execution_bars.values():
        if bars:
            return bars[0].interval_minutes
    return None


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
    reject_reasons: Counter[str] = Counter()
    for outcome in result.outcomes:
        signal_stats[outcome.status] = signal_stats.get(outcome.status, 0) + 1
        if outcome.status != "EXECUTED":
            reason = str(outcome.reason or "UNKNOWN").strip()
            code = reason.split(":", 1)[0].strip() or "UNKNOWN"
            reject_reasons[f"{outcome.status}:{code}"] += 1
    roll_executed_count = sum(1 for row in result.roll_events if str(row.get("status")) == "EXECUTED")
    # B-6：只平旧（CLOSE_ONLY）不计入 roll_executed_count，单列计数。
    roll_close_only_count = sum(1 for row in result.roll_events if str(row.get("status")) == "CLOSE_ONLY")
    # 报告逐事件补 ``status``（与内置 runner 同口径：EXECUTED /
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
    roll_event_count = max(config.roll_count, len(config.roll_events))
    roll_meta = build_roll_meta(
        source_present=config.roll_source_present,
        has_symbols=config.roll_has_symbols,
        event_count=roll_event_count,
        executed_count=roll_executed_count,
    )
    return BacktestReport(
        run_id=run_id,
        config={
            "strategy_type": "USER",
            "strategy_name": config.strategy_name,
            "code_hash": config.code_hash,
            "params": dict(config.params),
            "universe": sorted({symbol for symbol, _ in config.subscriptions}),
            "subscriptions": [{"symbol": symbol, "interval": interval} for symbol, interval in config.subscriptions],
            "signal_intervals": list(config.signal_intervals),
            "execution_interval": config.execution_interval,
            # R-11.12：CODE 周期来自任务真实值；无值才显式不适用。
            "execution_interval_applicable": bool(config.execution_interval),
            "signal_intervals_applicable": bool(config.signal_intervals),
            "roll_mode": "l7_l8",
            "roll_adjust": config.roll_adjust,
            "warmup_bars": config.warmup_bars,
            "roll_count": roll_meta.count,
            "roll_verified": config.roll_verified,
            "roll_unverified": config.roll_unverified,
            "roll_tq_daily": config.roll_tq_daily,
            "roll_tdx": config.roll_tdx,
            "roll_tqsdk": config.roll_tqsdk,
            "roll_mapping_exceptions": config.roll_mapping_exceptions,
            # roll_events 保持输入事件的完整区间口径（含未触发/空仓事件），
            # roll_executed_count 才反映运行期真正成交的数量。
            "roll_events": roll_events_report,
            "roll_executed_count": roll_meta.executed_count,
            "roll_close_only_count": roll_close_only_count,
            "roll_applicable": roll_meta.applicable,
            "roll_status": roll_meta.status,
            "roll_reason": roll_meta.reason,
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
        equity_curve=[{"ts": ts.isoformat(), "equity": str(equity)} for ts, equity in result.equity_curve],
        trades=[{k: _json_safe(v) for k, v in trade.items()} for trade in result.trades],
        signal_stats=signal_stats,
        signal_reject_reasons=dict(sorted(reject_reasons.items())),
    )


__all__ = [
    "MultiPeriodBacktestConfig",
    "MultiPeriodBacktestEngine",
    "build_strategy_report",
]
