"""auto_turnover 滚动名单回测执行器（IR + CODE 共用时间轴与门禁语义）。

流程：
1. ``build_rolling_timeline``：共享 strict resolver 逐交易日重建生效名单；
2. ``check_rolling_memory_budget``：按峰值并发与窗口估算常驻内存，超预算直接
   ``ROLLING_BACKTEST_MEMORY_LIMIT``（不依赖 OOM）；
3. 惰性流重放（``RollingReplaySource``）：仅加载曾 active/exit-only 的品种，
   warmup 只预热指标不产事件，进入 active 前不读未来；exit-only 品种清仓且
   无活动/未知订单后停止流；
4. 门禁三层：
   - IR：子类 ``_RollingIrRuntime`` 在 OPEN 动作（信号→intent）与
     ``_execute_intent``（执行/撮合前）拒绝被门禁阻断的开仓；每日首根前取消
     被拒品种的 PENDING OPEN；
   - CODE：``StrategyRuntime``（``universe_gate`` 注入）在动作→Signal 前拒绝
     OPEN/OPEN_LIMIT，在 PENDING 执行前复核净意图，并在每根 bar 前取消被拒
     品种的 PENDING / resting LIMIT / broker 未成交开仓单；迟到开仓成交保留
     持仓（exit-only），不阻断 CLOSE/保护单；
5. 产物：报告摘要 ``config.universe`` + 逐日 artifact（父进程/worker 负责落盘），
   static 路径不经过本模块，结果/报告逐位不变。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from .....common import trading_calendar
from .....common.errors import ValidationError
from .....common.instrument_registry import get_instrument
from .....common.market_data_dto import Bar
from .....common.order_contract import PriceType
from .....common.trading_calendar import trading_day_of
from .....common.types import ZERO
from .....strategy_sdk import load_strategy
from ....domain.service.cost_model import CostModel
from ....domain.service.risk_engine import RiskLimits
from ....domain.universe import GateState, UniverseGate
from ...roll import EventClockScheduler, RollBook, roll_status_from_handled
from ..live.strategy_ir_runtime import IrRuntime
from ..live.strategy_ir_types import IrIntent
from ..live.strategy_runtime import StrategyRuntime
from .engine import BacktestCancelled, BacktestResult
from .ir_backtest import IrBacktestConfig, IrBacktestResult, build_ir_report
from .rolling_plan import (
    DEFAULT_CHUNK_DAYS,
    RollingBacktestError,
    RollingTimeline,
    build_rolling_timeline,
    check_rolling_memory_budget,
)
from .rolling_replay import (
    BarLoader,
    PreviousTradingDay,
    RollingReplaySource,
    range_end_exclusive,
)
from .rolling_report import build_universe_artifact, build_universe_summary
from .runner import BacktestReport
from .signal_pipeline import SignalOutcome
from .strategy_backtest import MultiPeriodBacktestConfig, build_strategy_report

ArtifactSink = Callable[[dict[str, Any]], object]


# ------------------------------------------------------------------ 通用小工具


def _interval_minutes(interval: str) -> int:
    if interval == "day":
        return 1440
    if interval.endswith("h"):
        return int(interval[:-1]) * 60
    return int(interval.removesuffix("m"))


def _comparable_ts(ts: datetime) -> datetime:
    """与 ir_backtest 同口径：只去 tzinfo 比较（容器本地时间，不换算时区）。"""
    return ts.replace(tzinfo=None)


def _is_non_final_bar(bar: Bar) -> bool:
    return bar.provisional or bar.partial or bar.final is not True


def _roll_cost_from_rows(rows: Sequence[Mapping[str, object]]) -> Decimal:
    return sum(
        (Decimal(str(row.get("cost"))) for row in rows if str(row.get("cost", "")) not in ("", "NOT_APPLICABLE")),
        ZERO,
    )


def _warmup_map_code(
    raw_bars: Sequence[Bar],
    *,
    symbol: str,
    roll_book: RollBook | None,
    contract_map: Any,
    roll_adjust: str,
) -> list[Bar]:
    adjusted: list[Bar] = list(raw_bars)
    if roll_book is not None and adjusted:
        adjusted = roll_book.adjust_bars(adjusted, mode=roll_adjust)
    if contract_map is not None and adjusted:
        adjusted = contract_map.apply_to_bars(adjusted, symbol)
    return adjusted


def _map_raw(bar: Bar, symbol: str, contract_map: Any) -> Bar:
    if contract_map is None:
        return bar
    mapped = contract_map.apply_to_bars([bar], symbol)
    return mapped[0] if mapped else bar


def _map_signal(
    bar: Bar,
    symbol: str,
    *,
    roll_book: RollBook | None,
    contract_map: Any,
    roll_adjust: str,
) -> Bar:
    adjusted: list[Bar] = [bar]
    if roll_book is not None:
        adjusted = roll_book.adjust_bars(adjusted, mode=roll_adjust)
    mapped = contract_map.apply_to_bars(adjusted, symbol) if contract_map is not None else adjusted
    return mapped[0] if mapped else bar


@dataclass
class _Progress:
    total_days: int
    day_index: Mapping[date, int]
    callback: Callable[[int], None] | None = None
    cancel_check: Callable[[], bool] | None = None
    groups: int = 0
    last_pct: int = 0
    _last_day: date | None = None

    def on_group(self, event_day: date) -> None:
        self.groups += 1
        if event_day != self._last_day:
            self._last_day = event_day
            index = self.day_index.get(event_day)
            if index is not None and self.callback is not None:
                pct = min(99, index * 100 // max(1, self.total_days))
                if pct > self.last_pct:
                    self.last_pct = pct
                    self.callback(pct)
        if self.cancel_check is not None and self.groups % 500 == 0 and self.cancel_check():
            raise BacktestCancelled(f"回测已被取消（已处理 {self.groups} 个事件组）")

    def finish(self) -> None:
        if self.callback is not None and self.last_pct < 100:
            self.last_pct = 100
            self.callback(100)


def _timeline_day_index(timeline: RollingTimeline) -> dict[date, int]:
    return {day.effective_trading_day: index for index, day in enumerate(timeline.days)}


def _final_state(timeline: RollingTimeline) -> GateState:
    if not timeline.days:
        return timeline.gate.initial_state()
    return timeline.gate.state_for_day(timeline.days[-1].effective_trading_day)


# ------------------------------------------------------------------ CODE 执行器


def _collect_final_exit_only_holdings(
    timeline: RollingTimeline,
    runtime: StrategyRuntime | IrRuntime,
    released_now: set[str],
    released_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """区间结束：未平仓的 exit-only 品种记 exit_only_held_at_end；已空仓的记释放。

    CODE/IR 共用：只读取 runtime 公开的 ``exit_only_release_reasons`` /
    ``exit_only_position``（不触碰私有容器）；会就地更新 ``released_now`` 与
    ``released_rows``（新释放品种追加 FLAT_NO_ORDERS 行）。
    """
    final_state = _final_state(timeline)
    for symbol in list(released_now):
        if symbol in final_state.active or symbol not in final_state.exit_only:
            released_now.discard(symbol)
    held_rows: list[dict[str, Any]] = []
    for symbol in sorted(final_state.exit_only - released_now):
        reasons = list(runtime.exit_only_release_reasons(symbol))
        position = runtime.exit_only_position(symbol)
        row: dict[str, Any] = {
            "symbol": symbol,
            "reasons": reasons,
            "exit_only_reason": final_state.exit_only_reason(symbol),
            "effective_trading_day": final_state.effective_trading_day.isoformat()
            if final_state.effective_trading_day
            else None,
        }
        if position is not None:
            row["position"] = position
        if reasons:
            held_rows.append(row)
        else:
            released_now.add(symbol)
            released_rows.append(
                {
                    "symbol": symbol,
                    "effective_trading_day": final_state.effective_trading_day.isoformat()
                    if final_state.effective_trading_day
                    else None,
                    "reason": "FLAT_NO_ORDERS",
                }
            )
    return held_rows


def run_rolling_code(
    run_id: str,
    spec: Any,
    timeline: RollingTimeline,
    *,
    load_bars: BarLoader,
    roll_book: RollBook | None,
    warmup_roll_book: RollBook | None = None,
    contract_map: Any = None,
    cost_model: CostModel | None = None,
    progress_callback: Callable[[int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    previous_trading_day: PreviousTradingDay = trading_calendar.previous_trading_day,
    chunk_days: int = DEFAULT_CHUNK_DAYS,
    memory_facts: Mapping[str, Any] | None = None,
) -> tuple[BacktestReport, dict[str, Any]]:
    """auto_turnover CODE 多周期回测（流式重放 + 共享纯门禁）。"""
    code = str(spec.strategy_code or "")
    loaded = load_strategy(code)
    intervals = tuple(spec.signal_intervals or ("15m",))
    execution_interval = spec.execution_interval
    execution_minutes = _interval_minutes(execution_interval)
    signal_set = set(intervals)
    all_intervals = tuple(dict.fromkeys((*intervals, execution_interval)))
    runtime_symbols = tuple(timeline.candidate_union or timeline.member_union)
    report_symbols = tuple(timeline.candidate_union or timeline.member_union)
    roll_symbols = tuple(timeline.member_union)
    book = roll_book if roll_book is not None else RollBook({}, source_present=False)

    roll_events: list[Any] = []
    if roll_symbols:
        roll_events = sorted(
            (event for symbol in roll_symbols for event in book.events_for(symbol)),
            key=lambda event: event.ts,
        )

    progress = _Progress(
        total_days=len(timeline.days),
        day_index=_timeline_day_index(timeline),
        callback=progress_callback,
        cancel_check=cancel_check,
    )

    gate_stats: dict[str, int] = {
        "rejected_opens": 0,
        "cancelled_pending_opens": 0,
        "cancelled_resting_opens": 0,
        "cancelled_resting_orders": 0,
        "cancelled_open_orders": 0,
        "late_open_fills_exit_only": 0,
    }
    if not runtime_symbols:
        # 合法空候选（理论边界）：不构建 runtime，报告零成交但保留完整时间轴摘要。
        result = BacktestResult()
        report = build_strategy_report(
            run_id=run_id,
            config=MultiPeriodBacktestConfig(
                strategy_name=spec.strategy_name or loaded.class_name,
                code_hash=loaded.code_hash,
                params=dict(spec.params),
                signal_intervals=tuple(intervals),
                execution_interval=execution_interval,
                subscriptions=(),
                roll_adjust=spec.roll_adjust,
                warmup_bars=spec.warmup_bars,
                roll_events=(),
                roll_count=0,
                roll_source_present=book.source_present,
                roll_has_symbols=False,
            ),
            result=result,
            initial_capital=spec.initial_capital,
            risk_per_trade_pct=spec.risk_per_trade_pct,
        )
        return _finish_universe_report(
            report=report,
            run_id=run_id,
            timeline=timeline,
            warmup_records=(),
            warmup_bars=spec.warmup_bars,
            gate_stats=gate_stats,
            exit_only_held_at_end=(),
            exit_only_released=(),
            memory=memory_facts or {},
        )

    runtime = StrategyRuntime(
        instance_id=run_id,
        strategy_code=code,
        risk_limits=RiskLimits(
            daily_loss_limit_pct=spec.risk_daily_loss_limit_pct,
            slice_drawdown_limit_pct=spec.risk_slice_drawdown_limit_pct,
            portfolio_drawdown_limit_pct=spec.risk_portfolio_drawdown_limit_pct,
        ),
        params=spec.params,
        subscriptions=[
            {"symbol": symbol, "interval": interval} for symbol in runtime_symbols for interval in intervals
        ],
        mode="BACKTEST",
        capital_slice=spec.initial_capital,
        slice_peak=spec.initial_capital,
        daily_pnl=Decimal("0"),
        state={},
        recovering=False,
        execution_interval_minutes=execution_minutes,
        cost_model=cost_model,
        universe_gate=timeline.gate,
    )
    # 与 static MultiPeriodBacktestEngine 对齐：回测撮合按下一根执行 bar 的
    # 真实开盘价，而不是信号 bar 的复权限价。缺省 order_price_type=LIMIT 会
    # 把复权信号价带入撮合（auto 回测 entry 被未来换月因子放大）。
    if not getattr(runtime, "preserve_order_price_type", False):
        runtime.order_price_type = PriceType.MARKET
    priority_batch = bool(getattr(runtime, "priority_mode", False))
    warmup_book = warmup_roll_book if warmup_roll_book is not None else book
    warmed_symbols: set[str] = set()

    def on_warmup(symbol: str, interval: str, raw_bars: tuple[Bar, ...]) -> int:
        if interval not in signal_set or not raw_bars:
            return 0
        mapped = _warmup_map_code(
            raw_bars,
            symbol=symbol,
            roll_book=warmup_book,
            contract_map=contract_map,
            roll_adjust=spec.roll_adjust,
        )
        if not mapped:
            return 0
        if symbol in warmed_symbols:
            runtime.reset_symbol_indicators(symbol)
        warmed_symbols.add(symbol)
        runtime.preload({(symbol, _interval_minutes(interval)): mapped})
        return len(mapped)

    source = RollingReplaySource(
        timeline,
        intervals=all_intervals,
        load_bars=load_bars,
        on_warmup=on_warmup,
        warmup_bars=spec.warmup_bars,
        warmup_intervals=intervals,
        chunk_days=chunk_days,
        previous_trading_day=previous_trading_day,
    )

    broker = runtime.broker
    roll_scheduler = EventClockScheduler()
    roll_index = 0
    paused: dict[str, int] = {}
    roll_rows: list[dict[str, object]] = []
    outcomes: list[SignalOutcome] = []
    equity_curve: list[tuple[datetime, Decimal]] = []
    current_trading_day: date | None = None
    released_rows: list[dict[str, Any]] = []
    released_now: set[str] = set()

    for group in source.iter_groups():
        ts = group.close_ts
        event_day = trading_day_of(group.items[0][2].ts)
        progress.on_group(event_day)
        if current_trading_day is None:
            current_trading_day = event_day
        elif event_day != current_trading_day:
            runtime.roll_to_new_trading_day()
            current_trading_day = event_day
        state = timeline.gate.state_for_day(event_day)

        # 1) 到期换月（事件 ts <= 当前合并时间戳）：先于撮合。
        while roll_index < len(roll_events) and roll_scheduler.is_due(roll_events[roll_index].ts, ts):
            event = roll_events[roll_index]
            trades_before = len(broker.trade_log) if broker is not None else 0
            roll_result = runtime.roll_position(event)
            roll_qty = (
                sum(
                    (
                        Decimal(str(trade.get("quantity", 0)))
                        for trade in broker.trade_log[trades_before:]
                        if str(trade.get("offset")) == "CLOSE"
                    ),
                    ZERO,
                )
                if broker is not None
                else ZERO
            )
            roll_rows.append(
                {
                    "symbol": event.symbol,
                    "ts": event.ts.isoformat(),
                    "old_contract": event.old_contract,
                    "new_contract": event.new_contract,
                    "old_price": str(event.old_price),
                    "new_price": str(event.new_price),
                    "status": roll_status_from_handled(roll_result.handled, roll_result.close_only),
                    "qty": int(roll_qty),
                    "reason": roll_result.reason or None,
                    "verdict_action": roll_result.verdict_action,
                    "verdict_direction": roll_result.verdict_direction,
                    "verdict_ts": roll_result.verdict_ts,
                }
            )
            paused[event.symbol] = 1
            roll_index += 1

        # 2) 同一时刻：先执行 bar（撮合/记账），再信号 bar（策略 on_bar → 意图）。
        exec_items: list[tuple[str, Bar]] = []
        signal_items: list[tuple[str, int, Bar, Bar]] = []
        for symbol, interval, raw_bar in group.items:
            raw_mapped = _map_raw(raw_bar, symbol, contract_map)
            minutes = _interval_minutes(interval)
            if minutes == execution_minutes:
                exec_items.append((symbol, raw_mapped))
            if interval in signal_set:
                signal_bar = _map_signal(
                    raw_bar,
                    symbol,
                    roll_book=book,
                    contract_map=contract_map,
                    roll_adjust=spec.roll_adjust,
                )
                signal_items.append((symbol, minutes, signal_bar, raw_mapped))
        for _symbol, exec_bar in exec_items:
            runtime.on_execution_bar(exec_bar)
        if priority_batch:
            # 与 static MultiPeriodBacktestEngine 对齐：同一时间戳先收集全部
            # 未暂停信号，再走 on_signal_batch 的 priority/板块/资金排序分配；
            # 逐个 on_signal_bar 会绕过分配器（sector_cap 失效、先到先得）。
            signal_batch_now: list[tuple[Bar, Bar | None]] = []
            for symbol, _minutes_value, signal_bar, raw_mapped in signal_items:
                if paused.get(symbol, 0) > 0:
                    paused[symbol] -= 1
                    continue
                signal_batch_now.append((signal_bar, raw_mapped))
            if signal_batch_now:
                outcomes.extend(runtime.on_signal_batch(signal_batch_now))
        else:
            for symbol, _minutes_value, signal_bar, raw_mapped in signal_items:
                if paused.get(symbol, 0) > 0:
                    paused[symbol] -= 1
                    continue
                outcomes.extend(runtime.on_signal_bar(signal_bar, raw_bar=raw_mapped))

        equity_curve.append((ts, Decimal(runtime.equity)))

        # 3) exit-only 释放：清仓且无活动/未知 intent/订单/保护单后停止该品种流。
        for symbol in list(released_now):
            if symbol in state.active or symbol not in state.exit_only:
                released_now.discard(symbol)
        for symbol in sorted(state.exit_only - released_now):
            if runtime.exit_only_release_reasons(symbol):
                continue
            source.stop_symbol(symbol)
            released_now.add(symbol)
            released_rows.append(
                {
                    "symbol": symbol,
                    "effective_trading_day": state.effective_trading_day.isoformat()
                    if state.effective_trading_day
                    else None,
                    "reason": "FLAT_NO_ORDERS",
                }
            )

    # 区间结束：未平仓的 exit-only 品种记 exit_only_held_at_end；已空仓的记释放。
    held_rows = _collect_final_exit_only_holdings(timeline, runtime, released_now, released_rows)
    progress.finish()

    result = BacktestResult(
        equity_curve=equity_curve,
        trades=list(broker.trade_log) if broker is not None else [],
        outcomes=outcomes,
        final_equity=Decimal(runtime.equity),
        roll_events=roll_rows,
        bars_processed=progress.groups,
    )
    report = build_strategy_report(
        run_id=run_id,
        config=MultiPeriodBacktestConfig(
            strategy_name=spec.strategy_name or loaded.class_name,
            code_hash=loaded.code_hash,
            params=dict(spec.params),
            signal_intervals=tuple(intervals),
            execution_interval=execution_interval,
            subscriptions=tuple((symbol, interval) for symbol in report_symbols for interval in intervals),
            roll_adjust=spec.roll_adjust,
            warmup_bars=spec.warmup_bars,
            roll_events=tuple(
                {
                    "symbol": event.symbol,
                    "ts": event.ts.isoformat(),
                    "old_contract": event.old_contract,
                    "new_contract": event.new_contract,
                    "old_price": str(event.old_price),
                    "new_price": str(event.new_price),
                    "source": event.source,
                    "verified": event.verified,
                    "validation": event.validation,
                    "mapping_override": event.mapping_override,
                }
                for event in roll_events
            ),
            **book.stats(list(roll_symbols)),
            roll_source_present=book.source_present,
            roll_has_symbols=any(book.has_symbol(symbol) for symbol in roll_symbols),
        ),
        result=result,
        initial_capital=spec.initial_capital,
        risk_per_trade_pct=spec.risk_per_trade_pct,
    )
    if broker is not None:
        report.config["cost"] = broker.cost_summary(roll_cost=_roll_cost_from_trades(broker.trade_log))
    report.config["resting"] = runtime.resting_stats
    gate_stats.update(runtime.universe_gate_stats)
    return _finish_universe_report(
        report=report,
        run_id=run_id,
        timeline=timeline,
        warmup_records=source.warmup_records,
        warmup_bars=spec.warmup_bars,
        gate_stats=gate_stats,
        exit_only_held_at_end=held_rows,
        exit_only_released=released_rows,
        memory=memory_facts or {},
    )


def _roll_cost_from_trades(trades: Sequence[Mapping[str, Any]]) -> Decimal:
    """与 backtest_service._roll_cost_from_trades 同口径（ROLL-C-/ROLL-O- 订单）。"""
    return sum(
        (
            Decimal(str(trade.get("commission", 0)))
            for trade in trades
            if str(trade.get("order_id", "")).startswith(("ROLL-C-", "ROLL-O-"))
        ),
        Decimal("0"),
    )


# ------------------------------------------------------------------ IR 执行器


class _NextExecOpenProvider:
    """按需查找信号后的下一根执行 bar 开盘时刻（流式 IR 用，不预载全区间）。

    与 ``IrRuntime._next_execution_open`` 同口径：1m→1m 用 ``>=``，其余严格
    ``>``；使用真实执行 bar 序列（不按分钟整除），未找到返回 ``None``。
    只为当前活跃/仅平仓品种、按信号时点向后分块读取执行 bar 的时间戳，
    已消费的 timestamp 立即丢弃，常驻与窗口有界。
    """

    def __init__(
        self,
        load_bars: BarLoader,
        execution_tf: str,
        *,
        range_end: datetime,
        chunk_days: int = DEFAULT_CHUNK_DAYS,
    ) -> None:
        self._load = load_bars
        self._execution_tf = execution_tf
        self._range_end = range_end
        self._chunk = timedelta(days=max(1, int(chunk_days)))
        self._opens: dict[str, deque[datetime]] = {}
        self._cursors: dict[str, datetime] = {}
        self._thresholds: dict[str, datetime] = {}
        self._exhausted: set[str] = set()

    def __call__(
        self,
        symbol: str,
        signal_close_ts: datetime,
        signal_timeframe: str | None = None,
    ) -> datetime | None:
        immediate = signal_timeframe == self._execution_tf == "1m"
        opens = self._opens.setdefault(symbol, deque())
        previous = self._thresholds.get(symbol)
        if previous is not None:
            # 保留 == previous 的开盘：1m→1m 即时口径下同一 close_ts 的多个规则
            # 共享同一根执行 bar；< previous 的已被后续信号严格越过，可丢弃。
            while opens and opens[0] < previous:
                opens.popleft()
        threshold = signal_close_ts if previous is None else max(previous, signal_close_ts)
        self._thresholds[symbol] = threshold

        def _eligible(ts: datetime) -> bool:
            return ts >= signal_close_ts if immediate else ts > signal_close_ts

        while True:
            while opens and not _eligible(opens[0]):
                opens.popleft()
            if opens:
                return opens[0]
            if symbol in self._exhausted:
                return None
            cursor = self._cursors.get(symbol)
            start = signal_close_ts if cursor is None else max(cursor, signal_close_ts)
            if start >= self._range_end:
                self._exhausted.add(symbol)
                return None
            end = min(start + self._chunk, self._range_end)
            loaded = self._load(symbol, self._execution_tf, start, end) or []
            self._cursors[symbol] = end
            if end >= self._range_end:
                self._exhausted.add(symbol)
            new_opens = sorted({bar.ts for bar in loaded if bar.symbol == symbol and start <= bar.ts < end})
            opens.extend(new_opens)


class _RollingIrRuntime(IrRuntime):
    """auto_turnover IR 回测运行时：在共享 IrRuntime 上叠加纯门禁（不改 live 文件）。

    - ``_rolling_state`` 由 runner 在每个事件组前按 ``effective_trading_day`` 注入；
    - 信号阶段 ``_execute_trade_action`` 对 OPEN 拒绝：``INTENT_REJECTED``
      （error_code=``UNIVERSE_EXIT_ONLY``/``UNIVERSE_ENTRY_BLOCKED``）；
    - 执行阶段 ``_execute_intent`` 对 OPEN 再次拒绝并取消 intent（``INTENT_CANCELLED``
      原因=门禁码 + ``INTENT_REJECTED`` 事件）；
    - ``enforce_universe_state`` 在每日首根前取消被拒品种的 PENDING OPEN；
    - CLOSE / 保护单 / 部分平仓 / 换月路径不受门禁阻断。
    """

    def __init__(
        self,
        *args: Any,
        universe_gate: UniverseGate,
        next_execution_open: _NextExecOpenProvider | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.universe_gate = universe_gate
        self._next_exec_open_provider = next_execution_open
        self._rolling_state: GateState = universe_gate.initial_state()
        self.universe_gate_stats: dict[str, int] = {
            "rejected_opens": 0,
            "cancelled_pending_opens": 0,
            "rejected_execution_opens": 0,
            "late_open_fills_exit_only": 0,
        }

    def note_exec_bar(self, bar: Bar) -> None:
        """登记当前组执行 bar 的开/收盘时刻（供 advance_to 判定执行窗口到期）。"""
        opens = self._exec_open_ts.setdefault(bar.symbol, [])
        if not opens or opens[-1] < bar.ts:
            opens.append(bar.ts)
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        self._exec_close_ts.setdefault(bar.symbol, set()).add(close_ts)

    def _next_execution_open(
        self,
        symbol: str,
        signal_close_ts: datetime,
        signal_timeframe: str | None = None,
    ) -> datetime | None:
        provider = self._next_exec_open_provider
        if provider is None:
            return super()._next_execution_open(symbol, signal_close_ts, signal_timeframe)
        return provider(symbol, signal_close_ts, signal_timeframe)

    def _reject_intent(
        self,
        intent: IrIntent,
        denial: str,
        event_ts: datetime,
        *,
        stage: str,
        bar_close_ts: datetime | None = None,
    ) -> None:
        self._emit(
            "INTENT_REJECTED",
            ts=event_ts,
            bar_close_ts=bar_close_ts or event_ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            severity="WARNING",
            payload={
                "action": intent.action,
                "error_code": denial,
                "intent_id": intent.intent_id,
                "stage": stage,
                "gate": "universe",
            },
            reason=f"滚动名单门禁：{denial}",
        )
        self._cancel(intent, denial, event_ts)

    def enforce_universe_state(self, state: GateState, event_ts: datetime) -> None:
        """进入（或位于）生效日：首根前取消被拒品种的 PENDING OPEN。"""
        self._rolling_state = state
        for intent in list(self._pending.values()):
            if intent.status != "PENDING" or intent.action != "OPEN":
                continue
            denial = state.open_denial(intent.symbol)
            if denial is None:
                continue
            self.universe_gate_stats["cancelled_pending_opens"] += 1
            self._reject_intent(intent, denial, event_ts, stage="pending_before_bar")

    def _execute_trade_action(
        self,
        action: dict[str, object],
        state: Any,
        rule: dict[str, object],
        symbol: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
    ) -> bool:
        action_type = str(action.get("type") or "")
        if action_type == "OPEN":
            denial = self._rolling_state.open_denial(symbol)
            if denial is not None:
                self.universe_gate_stats["rejected_opens"] += 1
                self._emit(
                    "INTENT_REJECTED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": "OPEN", "error_code": denial, "stage": "signal", "gate": "universe"},
                    reason=f"滚动名单门禁：{denial}",
                )
                return True
        return super()._execute_trade_action(action, state, rule, symbol, bar, tf, event_ts)

    def _execute_intent(self, intent: IrIntent, bar: Bar) -> None:
        if intent.action == "OPEN":
            denial = self._rolling_state.open_denial(intent.symbol)
            if denial is not None:
                self.universe_gate_stats["rejected_execution_opens"] += 1
                event_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
                self._reject_intent(
                    intent,
                    denial,
                    event_ts,
                    stage="execution",
                    bar_close_ts=event_ts,
                )
                return
        super()._execute_intent(intent, bar)


def run_rolling_ir(
    run_id: str,
    spec: Any,
    timeline: RollingTimeline,
    *,
    plan: dict[str, Any],
    ir: dict[str, Any],
    load_bars: BarLoader,
    roll_book: RollBook | None,
    contract_map: Any = None,
    cost_model: CostModel | None = None,
    progress_callback: Callable[[int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    previous_trading_day: PreviousTradingDay = trading_calendar.previous_trading_day,
    chunk_days: int = DEFAULT_CHUNK_DAYS,
    memory_facts: Mapping[str, Any] | None = None,
) -> tuple[BacktestReport, dict[str, Any]]:
    """auto_turnover IR 回测（流式重放 + 共享纯门禁）。"""
    timeframes = ir.get("timeframes")
    if not isinstance(timeframes, dict):
        raise ValidationError("IR timeframes 非法")
    evaluation = [str(tf) for tf in (timeframes.get("evaluation") or [])]
    execution_tf = str(timeframes.get("execution") or "")
    if not evaluation or not execution_tf:
        raise ValidationError("IR timeframes 缺失 evaluation/execution")
    all_intervals = tuple(dict.fromkeys((*evaluation, execution_tf)))
    runtime_symbols = tuple(timeline.candidate_union or timeline.member_union)
    roll_symbols = tuple(timeline.member_union)
    book = roll_book if roll_book is not None else RollBook({}, source_present=False)
    roll_events: list[Any] = []
    if roll_symbols:
        roll_events = sorted(
            (event for symbol in roll_symbols for event in book.events_for(symbol)),
            key=lambda event: event.ts,
        )

    rules = ir.get("rules")
    rule_list = (
        [rule for rule in rules if isinstance(rule, dict) and bool(rule.get("enabled", True))]
        if isinstance(rules, list)
        else []
    )
    # 只生成 evaluate_on 周期的信号事件；显式 rule.symbols 先与候选/广播集相交。
    signal_rules: list[tuple[str, str, frozenset[str] | None]] = []
    for rule in rule_list:
        rule_id = str(rule["id"])
        evaluate_on = rule.get("evaluate_on")
        if not isinstance(evaluate_on, list):
            continue
        raw_symbols = rule.get("symbols")
        rule_symbols = frozenset(str(item) for item in raw_symbols) if isinstance(raw_symbols, list) else None
        for tf in evaluate_on:
            signal_rules.append((rule_id, str(tf), rule_symbols))

    runtime_ir = dict(ir)
    runtime_ir["universe"] = {"mode": "symbols", "symbols": list(runtime_symbols)}
    instruments = {symbol: get_instrument(symbol) for symbol in runtime_symbols}
    next_exec_open = _NextExecOpenProvider(
        load_bars,
        execution_tf,
        range_end=range_end_exclusive(timeline.end_date),
        chunk_days=chunk_days,
    )
    runtime = _RollingIrRuntime(
        instance_id=run_id,
        ir=runtime_ir,
        plan=plan,
        bars={},
        instruments=instruments,
        initial_capital=spec.initial_capital,
        risk_per_trade_pct=spec.risk_per_trade_pct,
        cost_model=cost_model,
        lookahead_check=True,
        universe_gate=timeline.gate,
        next_execution_open=next_exec_open,
    )

    def on_warmup(symbol: str, _interval: str, raw_bars: tuple[Bar, ...]) -> int:
        if not raw_bars:
            return 0
        mapped = [_map_raw(bar, symbol, contract_map) for bar in raw_bars]
        mapped = [bar for bar in mapped if _is_ir_bar_final(bar)]
        if not mapped:
            return 0
        # 返回实际登记根数（供 warmup 统计按实际 preload 记录）；重入时
        # on_reactivate 已先清空旧 closed/series，这里把 warmup 真正预加载。
        return runtime.preload_warmup_bars(mapped)

    source = RollingReplaySource(
        timeline,
        intervals=all_intervals,
        load_bars=load_bars,
        on_warmup=on_warmup,
        on_reactivate=runtime.reset_symbol_indicators,
        warmup_bars=spec.warmup_bars,
        chunk_days=chunk_days,
        previous_trading_day=previous_trading_day,
    )
    progress = _Progress(
        total_days=len(timeline.days),
        day_index=_timeline_day_index(timeline),
        callback=progress_callback,
        cancel_check=cancel_check,
    )

    roll_index = 0
    released_rows: list[dict[str, Any]] = []
    released_now: set[str] = set()
    processed_events = 0

    for group in source.iter_groups():
        ts = group.close_ts
        event_day = trading_day_of(group.items[0][2].ts)
        progress.on_group(event_day)
        state = timeline.gate.state_for_day(event_day)
        # 进入新交易日后先按门禁取消被拒品种的 PENDING OPEN（在 advance/撮合之前）。
        runtime.enforce_universe_state(state, ts)
        while roll_index < len(roll_events) and _comparable_ts(roll_events[roll_index].ts) <= _comparable_ts(ts):
            runtime.queue_roll_event(roll_events[roll_index])
            roll_index += 1
        for _symbol, interval, raw_bar in group.items:
            if interval == execution_tf:
                runtime.note_exec_bar(raw_bar)
        runtime.advance_to(ts)

        # 先登记本组所有闭合 bar（对齐现有 IrBacktestEngine 的 bar-close 事件顺序）。
        mapped_items: list[tuple[str, str, Bar]] = []
        for symbol, interval, raw_bar in group.items:
            mapped_bar = _map_raw(raw_bar, symbol, contract_map)
            runtime.register_bar(mapped_bar)
            mapped_items.append((symbol, interval, mapped_bar))

        # 执行事件：execution_tf 的 bar 按 (symbol) 顺序。
        for _symbol, interval, mapped_bar in mapped_items:
            if interval != execution_tf or _is_non_final_bar(mapped_bar):
                continue
            runtime.on_execution_bar(mapped_bar)
            processed_events += 1
        # 信号事件：按 (timeframe_minutes, symbol, rule_id) 排序（与 ir_backtest 同序）。
        signal_events: list[tuple[int, str, str, str]] = []
        for symbol, interval, mapped_bar in mapped_items:
            if interval not in evaluation or _is_non_final_bar(mapped_bar):
                continue
            minutes = _interval_minutes(interval)
            for rule_id, tf, rule_symbols in signal_rules:
                if tf != interval:
                    continue
                if rule_symbols is not None and symbol not in rule_symbols:
                    continue
                signal_events.append((minutes, symbol, rule_id, interval))
        signal_events.sort(key=lambda item: (item[0], item[1], item[2]))
        bar_by_key = {(symbol, interval): mapped_bar for symbol, interval, mapped_bar in mapped_items}
        for _minutes_value, symbol, rule_id, interval in signal_events:
            runtime.on_signal_bar(bar_by_key[(symbol, interval)], rule_id)
            processed_events += 1
        runtime.record_equity(ts)

        # exit-only 释放：无归属/持仓/未决 intent/保护单/换月后停止该品种流。
        for symbol in list(released_now):
            if symbol in state.active or symbol not in state.exit_only:
                released_now.discard(symbol)
        for symbol in sorted(state.exit_only - released_now):
            if runtime.exit_only_release_reasons(symbol):
                continue
            source.stop_symbol(symbol)
            released_now.add(symbol)
            released_rows.append(
                {
                    "symbol": symbol,
                    "effective_trading_day": state.effective_trading_day.isoformat()
                    if state.effective_trading_day
                    else None,
                    "reason": "FLAT_NO_ORDERS",
                }
            )

    runtime.finalize()
    held_rows = _collect_final_exit_only_holdings(timeline, runtime, released_now, released_rows)
    progress.finish()

    result = IrBacktestResult()
    result.equity_curve = runtime.equity_curve
    result.trades = runtime.trades
    result.events = runtime.events
    result.final_equity = runtime.equity()
    result.lookahead_checks = runtime.lookahead_checks
    result.lookahead_violations = runtime.lookahead_violations
    result.intent_cancelled_reason = runtime.cancelled_reasons
    result.execution_checks = runtime.execution_checks
    result.protection_stats = runtime.protection_stats
    result.roll_events = runtime.roll_events
    result.roll_event_count = len(roll_events)
    result.roll_source_present = book.source_present
    result.roll_has_symbols = any(book.has_symbol(symbol) for symbol in roll_symbols)
    roll_cost = _roll_cost_from_rows(result.roll_events)
    result.cost = runtime.cost_report(roll_cost=roll_cost)
    result.bars_processed = processed_events

    report = build_ir_report(
        config=IrBacktestConfig(
            run_id=run_id,
            plan=plan,
            ir=ir,
            strategy_name=spec.strategy_name,
            initial_capital=spec.initial_capital,
            risk_per_trade_pct=spec.risk_per_trade_pct,
            lookahead_check=True,
            roll_mode="auto",
            roll_adjust="none",
            roll_adjust_requested=spec.roll_adjust,
            runtime_symbols=runtime_symbols,
        ),
        result=result,
    )
    report.config["warmup_bars"] = spec.warmup_bars
    gate_stats = {
        "rejected_opens": runtime.universe_gate_stats["rejected_opens"],
        "cancelled_pending_opens": runtime.universe_gate_stats["cancelled_pending_opens"],
        "rejected_execution_opens": runtime.universe_gate_stats["rejected_execution_opens"],
        "late_open_fills_exit_only": runtime.universe_gate_stats["late_open_fills_exit_only"],
    }
    return _finish_universe_report(
        report=report,
        run_id=run_id,
        timeline=timeline,
        warmup_records=source.warmup_records,
        warmup_bars=spec.warmup_bars,
        gate_stats=gate_stats,
        exit_only_held_at_end=held_rows,
        exit_only_released=released_rows,
        memory=memory_facts or {},
    )


def _is_ir_bar_final(bar: Bar) -> bool:
    return bar.final is True and not bar.provisional and not bar.partial


# ------------------------------------------------------------------ 报告收尾/总入口


def _finish_universe_report(
    *,
    report: BacktestReport,
    run_id: str,
    timeline: RollingTimeline,
    warmup_records: Sequence[Mapping[str, Any]],
    warmup_bars: int,
    gate_stats: Mapping[str, int],
    exit_only_held_at_end: Sequence[Mapping[str, Any]],
    exit_only_released: Sequence[Mapping[str, Any]],
    memory: Mapping[str, Any],
) -> tuple[BacktestReport, dict[str, Any]]:
    summary = build_universe_summary(
        timeline,
        warmup_records=warmup_records,
        warmup_bars=warmup_bars,
        gate_stats=gate_stats,
        exit_only_held_at_end=exit_only_held_at_end,
        exit_only_released=exit_only_released,
        memory=memory,
    )
    report.config["universe_policy"] = dict(timeline.policy)
    report.config["universe"] = summary
    artifact = build_universe_artifact(run_id=run_id, timeline=timeline, summary=summary)
    return report, artifact


def run_rolling_backtest_job(
    run_id: str,
    spec: Any,
    *,
    cost_model: CostModel | None = None,
    progress_callback: Callable[[int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    artifact_sink: ArtifactSink | None = None,
    resolve: Callable[..., Any] | None = None,
    data_root: Any = None,
    catalog: Any = None,
    day_bars_loader: Any = None,
    load_bars: BarLoader | None = None,
    roll_book: RollBook | None = None,
    warmup_roll_book: RollBook | None = None,
    contract_map: Any = None,
    previous_trading_day: PreviousTradingDay = trading_calendar.previous_trading_day,
    chunk_days: int = DEFAULT_CHUNK_DAYS,
    budget_mb: float | None = None,
) -> BacktestReport:
    """auto 回测总入口：解析时间轴 → 预算检查 → 流式执行 → 产物摘要/artifact。

    生产由 ``backtest_service._run_rolling_job`` 调用（传入真实 resolver/loader/
    换月/成本模型与 artifact sink）；测试可注入合成 resolver/loader 与预算。
    """
    if spec.universe_policy is None:
        raise ValidationError("仅 auto_turnover 回测可以走滚动重放路径")
    if spec.start_date is None or spec.end_date is None:
        raise RollingBacktestError("ROLLING_BACKTEST_RANGE_REQUIRED", "自动跟踪回测必须指定 start_date 和 end_date")
    if spec.symbols:
        raise RollingBacktestError("UNIVERSE_SYMBOLS_FORBIDDEN", "自动跟踪回测不接受客户端品种列表")
    if resolve is None:
        from ..universe import resolve_universe as _default_resolve

        resolve = _default_resolve
    if load_bars is None:

        def _default_load(symbol: str, interval: str, start: datetime, end: datetime) -> Sequence[Bar]:
            from ....infrastructure.market_data.parquet_store import load_bars as _store_load

            return _store_load(symbol, interval, start=start, end=end) or []

        load_bars = _default_load

    timeline = build_rolling_timeline(
        spec.universe_policy,
        spec.start_date,
        spec.end_date,
        resolve=resolve,
        data_root=data_root,
        catalog=catalog,
        bars_loader=day_bars_loader,
        previous_trading_day=previous_trading_day,
        member_limit=getattr(spec, "member_limit", None),
    )
    if spec.strategy_kind == "IR":
        ir = spec.ir or {}
        timeframes = ir.get("timeframes") if isinstance(ir, dict) else {}
        budget_intervals: list[str] = []
        if isinstance(timeframes, dict):
            budget_intervals = [str(tf) for tf in (timeframes.get("evaluation") or [])]
            if timeframes.get("execution"):
                budget_intervals.append(str(timeframes["execution"]))
    else:
        budget_intervals = [*(spec.signal_intervals or ("15m",)), spec.execution_interval]
    memory = check_rolling_memory_budget(
        timeline,
        budget_intervals,
        warmup_bars=spec.warmup_bars,
        budget_mb=budget_mb,
        chunk_days=chunk_days,
    )
    if spec.strategy_kind == "IR":
        if spec.plan is None or spec.ir is None:
            raise ValidationError("IR 回测缺少 PLAN/IR 快照")
        report, artifact = run_rolling_ir(
            run_id,
            spec,
            timeline,
            plan=spec.plan,
            ir=spec.ir,
            load_bars=load_bars,
            roll_book=roll_book,
            contract_map=contract_map,
            cost_model=cost_model,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            previous_trading_day=previous_trading_day,
            chunk_days=chunk_days,
            memory_facts=memory,
        )
    else:
        report, artifact = run_rolling_code(
            run_id,
            spec,
            timeline,
            load_bars=load_bars,
            roll_book=roll_book,
            warmup_roll_book=warmup_roll_book,
            contract_map=contract_map,
            cost_model=cost_model,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            previous_trading_day=previous_trading_day,
            chunk_days=chunk_days,
            memory_facts=memory,
        )
    if artifact_sink is None:
        from .rolling_store import save_universe_timeline

        save_universe_timeline(run_id, artifact)
    else:
        artifact_sink(artifact)
    return report


__all__ = [
    "ArtifactSink",
    "run_rolling_backtest_job",
    "run_rolling_code",
    "run_rolling_ir",
]
