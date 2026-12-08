"""内置策略双周期回测运行时适配器（批次 3 A2）。

职责：把经典 ``BacktestEngine`` 的内置策略语义（TrendATR 信号、止损、
``RollPolicy`` 决策、交易日首根执行 bar、前一根 close / 执行根 open、
复权序列）适配到 ``MultiPeriodBacktestEngine`` 的 signal/execution 双事件轴。

边界（设计页 §D1 / INV-B3-04/05）：
- 复用 ``SignalGenerator``/``SignalPipeline``/``RiskEngine``/``BacktestBroker``/
  ``Portfolio``/``StrategyInstance`` 与 A1 的 ``RollExecutionPlan``/
  ``RollExecutor``/``BarRollPriceAnchor``/``TradingDayFirstBarScheduler``；
- **不**复制 broker 撮合、滑点、手续费、保证金、风控；只复用其既有接口；
- **不**把 ``StrategyRuntime``（CODE 内核）当内置适配器，也不改其语义；
- 只在执行 bar 上推进换月；信号在 signal bar 收盘产生，成交只能发生在
  下一根 execution bar（同一时间戳先执行后信号，换月先于撮合）。

单周期 ``signal_interval == execution_interval`` 时，本适配器与经典
``BacktestEngine`` 的事件顺序、历史序列、换月锚、记账口径逐项一致；A2
以 A0 基线回放验证，不得出现未解释漂移。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal

from ...common.contract_key import contract_key
from ...common.errors import ValidationError
from ...common.market_data_dto import Bar
from ...common.trading_calendar import trading_day_of
from ...common.types import Money, Price
from ..domain.model.instrument import Instrument
from ..domain.model.order import Order
from ..domain.model.portfolio import Portfolio
from ..domain.model.signal import Signal
from ..domain.model.strategy import InstanceMode, StrategyInstance
from ..domain.service.risk_engine import RiskEngine
from ..infrastructure.backtest.backtest_broker import BacktestBroker
from ..infrastructure.backtest.engine import BacktestConfig
from .builtin_semantics import (
    AdjustedBarSeries,
    BuiltinRollCoordinator,
    DailyPnlTracker,
    InstanceFillApplier,
    RiskEventLog,
    RollFillBook,
    VerdictTracker,
    atr_of,
    roll_positions_to_new_day,
)
from .pending_execution import (
    CANCELLED_ROLL,
    DEFAULT_RULE_ID,
    EXPIRED,
    FILLED,
    INVALIDATED,
    PENDING,
    REASON_CANCELLED_ROLL,
    REASON_EXPIRED,
    REASON_INVALIDATED,
    REJECTED,
    RISK_REJECTED,
    PendingBook,
    PendingIntent,
    SignalIntent,
)
from .roll import RollBook, RollEvent
from .roll_execution import RollFillLedger
from .signal_pipeline import SignalOutcome, SignalPipeline
from .strategy import SignalGenerator, make_generator


class BuiltinSignalRuntime:
    """``MultiPeriodBacktestEngine`` 的内置策略运行时（BACKTEST）。

    引擎调用顺序（每个合并时间戳）：``process_rolls`` → ``on_execution_bar``
    → ``on_signal_bar`` → ``on_event_complete``。换月只读执行序列与最近
    信号裁决缓存，不在信号/撮合步骤重放信号。
    """

    # 引擎对 CODE 会强制 MARKET；内置保持经典 ``BacktestConfig`` 的显式口径
    # （默认 MARKET，但不在本适配器里被无条件覆盖）。
    preserve_order_price_type = True

    def __init__(
        self,
        config: BacktestConfig,
        instruments: Mapping[str, Instrument],
        *,
        broker: BacktestBroker | None = None,
        generator: SignalGenerator | None = None,
        instance_id: str = "bt-1",
    ) -> None:
        if config.cost_model is None:
            # INV-COST-13/16：回测必须显式注入成本模型。
            raise ValidationError("内置双周期回测缺少 CostModel")
        self.config = config
        self.instruments = dict(instruments)
        self.external_fills = False
        self.order_price_type = config.execution_price_type
        self.instance_id = instance_id
        self.instance = StrategyInstance(
            instance_id=instance_id,
            strategy_id=config.strategy_type.value.lower(),
            param_version=config.param_version,
            mode=InstanceMode.BACKTEST,
            capital_slice=Money(config.initial_capital),
            slice_peak=Money(config.initial_capital),
        )
        self.portfolio = Portfolio(
            equity=Money(config.initial_capital),
            peak_equity=Money(config.initial_capital),
            constraints=config.constraints,
        )
        self.portfolio.register(self.instance)
        self.broker = broker or BacktestBroker(
            initial_capital=Money(config.initial_capital),
            cost_model=config.cost_model,
            instruments=self.instruments,
        )
        self.pipeline = SignalPipeline(RiskEngine(), self.broker, self.instruments)
        self.generator: SignalGenerator = generator or make_generator(
            config.strategy_type.value, config.params
        )
        self.roll_book = config.roll_book or RollBook({})

        universe = tuple(config.universe) or tuple(self.instruments)
        self._roll_by_symbol: dict[str, list[RollEvent]] = {
            symbol: self.roll_book.events(symbol) for symbol in universe
        }
        # A2c 慢执行：engine 注入执行周期；signal<execution 时只登记 pending。
        self.execution_interval_minutes: int | None = None
        self._pending = PendingBook()
        # 慢执行 signal 先入队；到 execution bar open 那一根收盘事件时，
        # 只把 ``created_ts <= exec_bar.ts`` 的意图入册（禁止未来信号覆盖）。
        self._queued_signals: dict[str, list[SignalIntent]] = {}
        self._execution_history: dict[str, list[Bar]] = {
            symbol: [] for symbol in universe
        }
        self._signal_history_raw: dict[str, list[Bar]] = {
            symbol: [] for symbol in universe
        }
        self._signal_history_adj: dict[str, list[Bar]] = {
            symbol: [] for symbol in universe
        }
        self._last_prices: dict[str, Price] = {}
        self._last_contract: dict[str, str] = {}
        self._daily_pnl = DailyPnlTracker(self.instance)
        # 快执行无未来函数水位：最近一根信号 bar 的收盘时间。任何早于该
        # 时刻起点的执行 bar 都不得撮合。慢执行（signal<execution）不设置
        # 该水位，由 pending 的截止视图与「下一根 execution bar open」保证。
        self._fill_floor: dict[str, datetime] = {}

        self._verdicts = VerdictTracker(self.instance)
        self._pending_rolls: list[RollFillLedger] = []
        self._risk_events = RiskEventLog()
        self._fills = InstanceFillApplier(
            self.instance,
            self.instruments,
            self._risk_events,
            RollFillBook(self._pending_rolls, self.broker.trade_log),
        )
        # M-3：换月游标/调度/RollPolicy/B-6/腿/状态由共享协调器统一编排；
        # 内置只注入「执行序列前一根 close」与返回行的消费方式。
        self._rolls = BuiltinRollCoordinator(
            instance=self.instance,
            broker=self.broker,
            instruments=self.instruments,
            roll_by_symbol=self._roll_by_symbol,
            position_cap=config.position_cap_per_symbol,
            risk_events=self._risk_events,
            pending_rolls=self._pending_rolls,
            fills=self._fills,
            verdicts=self._verdicts,
            last_contract=self._last_contract,
        )
        # 与经典 engine 同口径的增量复权状态（A2b 共享 ``AdjustedBarSeries``）。
        self._adjusted = AdjustedBarSeries(
            self._roll_by_symbol,
            config.roll_adjust,
            self._rolls.event_trading_day,
        )
        self.last_bar_ts: datetime | None = None

    # ---- 引擎协议 ----

    @property
    def equity(self) -> Decimal:
        return Decimal(self.portfolio.equity)

    @property
    def risk_events(self) -> list[dict[str, object]]:
        return self._risk_events.rows

    def start(self) -> None:
        """内置 generator 无生命周期回调，保持空实现（与经典 engine 一致）。"""

    def set_execution_interval(self, minutes: int) -> None:
        """引擎装配阶段注入执行周期（A2c 慢执行判定）。"""
        self.execution_interval_minutes = int(minutes)

    @property
    def pending_audit(self) -> list[dict[str, object]]:
        """逐笔 pending 审计行（扫描响应/验收证据消费）。"""
        return [dict(row) for row in self._pending.audit_rows()]

    @property
    def pending_stats(self) -> dict[str, int]:
        """pending 统计（快执行为全零，慢执行按终态/过程计数）。"""
        return self._pending.stats()

    def finalize_pending(self) -> int:
        """区间结束：未等到下一根执行 bar 的 pending 一律 EXPIRED，不重试。"""
        for symbol in list(self._queued_signals):
            self._drain_queued_signals(symbol, cutoff=None)
        return self._pending.expire_all(REASON_EXPIRED)

    def roll_to_new_trading_day(self) -> None:
        """交易日切换：实例与 broker 的今仓同时转昨仓（与经典 engine 同源）。"""
        roll_positions_to_new_day(self.instance, self.broker)

    def process_rolls(
        self, ts: datetime, execution_bars: Mapping[str, Bar]
    ) -> list[dict[str, object]]:
        """按执行序列的交易日首根 bar 执行换月（经典语义）。

        只处理当前时间戳有执行 bar 的品种；事件交易日无任何 bar 时跳过并
        记 ``SKIPPED_NO_BAR``，未到期则等待。返回本时间戳产生的报告行。
        """
        self._daily_pnl.reset_if_new_day(ts.date())
        rows = self._rolls.advance(execution_bars, self._prev_execution_close)
        # INV-B3-25：换月先于任何 pending 确认；本时间戳处理到的品种一律
        # 撤销 pending（跨合约不重映射），仓位/挂单由共享换月协调器处理。
        # 只把换月 open 前已收盘的 queued signal 入册后取消；换月 open 之后
        # 收盘的信号属于新合约，留到后续 execution bar，不被本次换月吃掉。
        for row in rows:
            symbol = str(row.get("symbol") or "")
            if not symbol:
                continue
            roll_bar = execution_bars.get(symbol)
            self._drain_queued_signals(
                symbol, cutoff=roll_bar.ts if roll_bar is not None else None
            )
            self._pending.cancel_roll(symbol)
        self._risk_events.drain_broker_rejections(self.broker)
        return rows

    def on_execution_bar(self, bar: Bar) -> None:
        """执行 bar 收盘：先重确认 pending（慢执行），再撮合并记账。"""
        symbol = bar.symbol
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        self._daily_pnl.reset_if_new_day(close_ts.date())
        floor = self._fill_floor.get(symbol)
        if floor is not None and bar.ts < floor:
            raise ValidationError(
                f"{symbol} 执行 bar {bar.ts.isoformat()} 早于最近信号收盘 "
                f"{floor.isoformat()}（禁止未来函数）"
            )
        self._execution_history.setdefault(symbol, []).append(bar)
        self._last_prices[symbol] = bar.close
        if bar.contract:
            self._last_prices[bar.contract] = bar.close
            self._last_contract[symbol] = bar.contract
        # 先把截至本根 execution bar open 已收盘的 signal 入册；open 之后
        # 才收盘的 signal 留在队列，等后续 execution bar，不得反向覆盖。
        self._drain_queued_signals(symbol, cutoff=bar.ts)
        # INV-B3-25：换月已在 process_rolls 完成；此处在本根执行 bar open
        # 用截断信号视图重确认，再提交，broker.on_bar 才能按该 bar open 成交。
        if self._pending.has_any():
            self._process_pending_at_open(bar)
        filled = self.broker.on_bar(bar)
        self._fills.apply_fills(filled, {symbol: bar})
        self._risk_events.drain_broker_rejections(self.broker)
        if self._pending.has_any():
            self._settle_pending_orders(bar, filled)
        self.last_bar_ts = bar.ts

    def on_signal_bar(
        self, bar: Bar, *, raw_bar: Bar | None = None
    ) -> list[SignalOutcome]:
        """信号 bar 收盘：用后复权历史产意图，订单等下一根执行 bar 成交。

        ``bar`` 是引擎传入的后复权信号 bar；``raw_bar`` 是同一根真实价 bar
        （指标/止损吃 adj，sizing ATR 与换月取价吃 raw）。
        """
        if raw_bar is None:
            # 内置适配器的 sizing/换月/权益都必须吃真实价；缺失即 fail-closed，
            # 不得回退到后复权信号 bar（INV-ADJ-1）。
            raise ValidationError(
                "BuiltinSignalRuntime 信号事件缺少未复权 raw_bar（INV-ADJ-1）"
            )
        if raw_bar.adj:
            raise ValidationError(
                f"{raw_bar.symbol} 信号 raw_bar 混入后复权价（INV-ADJ-1）：{raw_bar.ts}"
            )
        if (bar.symbol, bar.interval_minutes, bar.ts) != (
            raw_bar.symbol,
            raw_bar.interval_minutes,
            raw_bar.ts,
        ):
            raise ValidationError(
                "信号 adj/raw bar 身份不一致（symbol/interval/ts）"
            )
        source = raw_bar
        symbol = source.symbol
        close_ts = source.ts + timedelta(minutes=source.interval_minutes)
        self._daily_pnl.reset_if_new_day(close_ts.date())
        self._signal_history_raw.setdefault(symbol, []).append(source)
        bar_trading_day = trading_day_of(source.ts)
        self._signal_history_adj.setdefault(symbol, []).append(
            self._adjusted.adjusted_bar(symbol, source, bar_trading_day)
        )
        slow = self._is_slow(source.interval_minutes)
        signals = self.generator.on_bars(
            self._signal_history_adj,
            self.instance,
            close_ts,
            {symbol: source},
            adj_mode=self.config.roll_adjust,
        )
        outcomes: list[SignalOutcome] = []
        if slow:
            # 慢执行：signal bar 只登记 pending，不报单/不做 sizing；等到
            # 下一根 execution bar open 用截断视图重确认（INV-B3-20/22）。
            for signal in signals:
                self._queued_signals.setdefault(symbol, []).append(
                    SignalIntent(
                        signal=signal,
                        intent=self._pending_intent(signal),
                        created_ts=close_ts,
                        created_bar_ts=source.ts,
                        signal_interval_minutes=source.interval_minutes,
                        contract=source.contract,
                    )
                )
                outcomes.append(
                    SignalOutcome(
                        signal,
                        PENDING,
                        reason=f"等待下一根执行 bar 重确认（{signal.signal_id}）",
                    )
                )
        else:
            for signal in signals:
                atr = atr_of(self._signal_history_raw.get(signal.symbol, []))
                outcomes.append(
                    self.pipeline.process(
                        signal,
                        self.portfolio,
                        {signal.symbol: source},
                        risk_per_trade_pct=self.config.risk_per_trade_pct,
                        stop_multiplier=self.config.stop_multiplier,
                        atr=atr,
                        price_type=self.order_price_type,
                    )
                )
        self._verdicts.update({symbol: source}, outcomes)
        # 快执行保持基础版未来函数水位：订单集合只可能在该时刻之后才存在，
        # 下一根执行 bar 的起点不得早于信号收盘。慢执行由 pending 截断视图
        # 保证无未来函数，不能设置该水位（否则合法的下一根执行 bar 被误拒）。
        if not slow:
            self._fill_floor[symbol] = close_ts
        self.last_bar_ts = source.ts
        return outcomes

    def on_event_complete(self, ts: datetime) -> None:
        """合并时间戳处理完毕：按最新执行价重估权益（经典 engine step 6）。"""
        del ts
        self.portfolio.equity = self.broker.equity(self._last_prices)
        self.portfolio.update_peak()

    # ---- 慢执行 pending（A2c）----

    def _is_slow(self, signal_minutes: int) -> bool:
        """signal 周期严格小于执行周期才走 pending；相等/更快保持原路径。"""
        execution = self.execution_interval_minutes
        return execution is not None and signal_minutes < execution

    @staticmethod
    def _pending_intent(signal: Signal) -> str:
        """内置 TrendATR 只有「均线开仓」与「ATR 止损平仓」两类意图。"""
        return "CLOSE" if signal.reason.startswith("ATR 止损") else "OPEN"

    def _drain_queued_signals(
        self, symbol: str, *, cutoff: datetime | None
    ) -> None:
        """按 created_ts 入册；cutoff=None 表示区间结束，全部入册后过期。"""
        queued = self._queued_signals.get(symbol)
        if not queued:
            return
        remaining: list[SignalIntent] = []
        for intent in queued:
            if cutoff is not None and intent.created_ts > cutoff:
                remaining.append(intent)
                continue
            self._pending.register(
                intent.signal,
                rule_id=DEFAULT_RULE_ID,
                intent=intent.intent,
                created_ts=intent.created_ts,
                created_bar_ts=intent.created_bar_ts,
                signal_interval_minutes=intent.signal_interval_minutes,
                contract=intent.contract,
            )
        if remaining:
            self._queued_signals[symbol] = remaining
        else:
            self._queued_signals.pop(symbol, None)

    def _process_pending_at_open(self, bar: Bar) -> None:
        """在执行 bar open 处理该品种 pending；open 之后才收盘的信号不参与。"""
        for pending in list(self._pending.active_for(bar.symbol)):
            if pending.status != PENDING:
                continue
            if bar.ts < pending.created_ts:
                # 该执行 bar 在 pending 创建前已开盘，不能用未来信号回填。
                continue
            self._decide_pending(pending, bar)

    def _confirmation_cutoff(self, bar: Bar) -> datetime:
        """重确认截止 = execution bar **open** 时点（A2c-E02 变异探针锚点）。

        禁止改成 ``bar.ts + interval``（执行 bar 收盘）；yes/no 只允许改这里，
        所有重确认都必须经 ``_truncated_signal_history`` 过滤。
        """
        return bar.ts

    def _truncated_signal_history(
        self, symbol: str, cutoff: datetime
    ) -> tuple[list[Bar], list[Bar]]:
        """显式构造 ``signal_close_ts <= cutoff`` 的 raw/adj 截断视图。

        runtime 内存中的全量历史可能已包含 ``(exec_bar.ts, exec_close_ts]``
        的 signal bars（同 ts 先执行后信号），直接取末尾会构成未来函数。
        """
        raw_history = self._signal_history_raw.get(symbol, [])
        count = 0
        for bar in raw_history:
            close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
            if close_ts <= cutoff:
                count += 1
            else:
                break
        adj_history = self._signal_history_adj.get(symbol, [])
        return list(raw_history[:count]), list(adj_history[:count])

    def _decide_pending(self, pending: PendingIntent, bar: Bar) -> None:
        """固定顺序：合约/换月 → 归属 → 截断重确认 → 风控/组合 → 下单。"""
        if (
            pending.contract
            and bar.contract
            and contract_key(pending.contract) != contract_key(bar.contract)
        ):
            # 换月已先执行；跨合约 pending 不得映射到新合约成交。
            self._finish_pending(pending, CANCELLED_ROLL, REASON_CANCELLED_ROLL, bar)
            return
        if pending.signal.instance_id != self.instance.instance_id:
            self._finish_pending(pending, REJECTED, "INSTANCE_MISMATCH", bar)
            return
        if pending.signal.symbol not in self.instruments:
            self._finish_pending(pending, REJECTED, "SYMBOL_NOT_IN_UNIVERSE", bar)
            return

        cutoff = self._confirmation_cutoff(bar)
        raw, adj = self._truncated_signal_history(pending.signal.symbol, cutoff)
        confirmation_input_ts = self._signal_close_ts(raw[-1]) if raw else None
        pending.decision_bar_ts = bar.ts
        pending.confirmation_input_ts = confirmation_input_ts
        pending.exec_bar_open = Decimal(bar.open)
        if not raw:
            self._finish_pending(pending, EXPIRED, REASON_EXPIRED, bar)
            return

        confirmation = self.generator.confirm_pending(
            signal=pending.signal,
            intent=pending.intent,
            bars={pending.signal.symbol: adj},
            instance=self.instance,
            new_bar=raw[-1],
            adj_mode=self.config.roll_adjust,
        )
        if confirmation is None:
            self._finish_pending(pending, EXPIRED, REASON_EXPIRED, bar)
            return
        if not confirmation:
            self._finish_pending(pending, INVALIDATED, REASON_INVALIDATED, bar)
            return

        self._pending.confirm(
            pending,
            decision_bar_ts=bar.ts,
            confirmation_input_ts=confirmation_input_ts,
            exec_bar_open=Decimal(bar.open),
        )
        # 确认通过后才做 sizing/风控；价格锚固定 execution bar open，sizing
        # 与成交同价（不复用执行 bar close/high/low）。
        outcome = self.pipeline.process(
            pending.signal,
            self.portfolio,
            {pending.signal.symbol: bar},
            risk_per_trade_pct=self.config.risk_per_trade_pct,
            stop_multiplier=self.config.stop_multiplier,
            atr=atr_of(raw),
            price_type=self.order_price_type,
            price=Decimal(bar.open),
            signal_id=pending.signal.signal_id,
        )
        if outcome.status == "EXECUTED":
            order_ids = tuple(
                order_id
                for order_id in str(outcome.order_id or "").split(",")
                if order_id
            )
            if order_ids:
                pending.order_ids = order_ids
            else:
                self._pending.finish(
                    pending, REJECTED, "NO_ORDER", order_ids=()
                )
        elif outcome.status == "REJECTED":
            self._pending.finish(
                pending, RISK_REJECTED, outcome.reason or "RISK_REJECTED"
            )
        else:
            self._pending.finish(
                pending, REJECTED, outcome.reason or outcome.status
            )

    def _settle_pending_orders(self, bar: Bar, filled: list[Order]) -> None:
        """broker 撮合后回填成交价/时点；未成交即 REJECTED，不跨 bar 重试。"""
        by_id = {order.order_id: order for order in filled}
        for pending in list(self._pending.confirmed_for(bar.symbol)):
            if not pending.order_ids:
                continue
            orders = [by_id.get(order_id) for order_id in pending.order_ids]
            if all(
                order is not None
                and Decimal(order.filled_quantity) > 0
                for order in orders
            ):
                total_qty = sum(
                    (Decimal(order.filled_quantity) for order in orders if order is not None),
                    Decimal("0"),
                )
                total_value = sum(
                    (
                        Decimal(order.filled_quantity)
                        * Decimal(order.avg_fill_price or 0)
                        for order in orders
                        if order is not None
                    ),
                    Decimal("0"),
                )
                fill_price = (
                    total_value / total_qty if total_qty > 0 else Decimal(bar.open)
                )
                self._pending.finish(
                    pending,
                    FILLED,
                    "FILLED",
                    fill_ts=bar.ts,
                    fill_price=fill_price,
                )
                continue
            reason = "EXECUTION_UNFILLED"
            for order in orders:
                if order is None:
                    continue
                if order.reject_reason:
                    reason = str(order.reject_reason)
                    break
            self._pending.finish(pending, REJECTED, reason)

    def _finish_pending(
        self, pending: PendingIntent, status: str, reason: str, bar: Bar
    ) -> None:
        """写终态审计；决策字段在确认/失效/过期时都要可复核。"""
        if pending.decision_bar_ts is None:
            pending.decision_bar_ts = bar.ts
        if pending.exec_bar_open is None:
            pending.exec_bar_open = Decimal(bar.open)
        self._pending.finish(pending, status, reason)

    @staticmethod
    def _signal_close_ts(bar: Bar) -> datetime:
        return bar.ts + timedelta(minutes=bar.interval_minutes)

    # ---- 换月（经典语义）----

    def _prev_execution_close(self, symbol: str) -> Price | None:
        history = self._execution_history.get(symbol, [])
        if not history:
            return None
        previous = history[-1]
        if previous.adj:
            raise ValidationError(
                f"{symbol} 平旧价取到后复权 bar（INV-ADJ-1）"
            )
        return Price(previous.close)


__all__ = ["BuiltinSignalRuntime"]
