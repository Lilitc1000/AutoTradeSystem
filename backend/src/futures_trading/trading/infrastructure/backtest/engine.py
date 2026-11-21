"""BacktestEngine：事件驱动回测主循环。

时间语义：bar.ts 是起点，事件时间是 ts+interval（收盘）。每个事件：
  1. 只接收当前收盘时刻新完成的 bar（旧 bar 不重复喂）
  2. 先撮合上一事件提交的挂单（市价单按本根 open，限价单按 high/low）
  3. 换约移仓
  4. 策略只对“有新 bar”的品种产生 Signal（防未来函数）
  5. SignalPipeline：组合预检 → 仓位计算 → 风控终检 → 报单（pending）
  6. 成交回报更新持仓 / 当日盈亏，并按最新价 mark-to-market 权益
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from ....common.trading_calendar import trading_day_of
from ....common.types import ZERO, Money, Price, Quantity
from ...application.dtos import Bar, OrderCommand
from ...application.signal_pipeline import SignalOutcome, SignalPipeline
from ...application.strategy import SignalGenerator, make_generator
from ...domain.model.instrument import (
    SHFE_LIKE_EXCHANGES,
    Instrument,
    is_contract_of,
)
from ...domain.model.order import Offset, Order, PriceType
from ...domain.model.portfolio import Portfolio, PortfolioConstraints
from ...domain.model.position import Fill, Position
from ...domain.model.signal import Direction
from ...domain.model.strategy import InstanceMode, StrategyInstance, StrategyType
from ...domain.roll_policy import (
    ROLL_LEG_GROUP_STRATEGY,
    ROLL_OFFSET_CLOSE,
    ROLL_OFFSET_CLOSE_TODAY,
    ROLL_OFFSET_CLOSE_YESTERDAY,
    RollInput,
    RollPolicy,
)
from ...domain.service.cost_model import CostModel
from ...domain.service.risk_engine import RiskEngine
from .backtest_broker import BacktestBroker
from .clock import BacktestClock
from .market_data import BacktestMarketData


@dataclass(frozen=True)
class BacktestConfig:
    """回测配置（一次运行的完整快照，保证可复现）。"""

    strategy_type: StrategyType = StrategyType.TREND_ATR
    param_version: int = 1
    universe: tuple[str, ...] = ()
    params: dict[str, object] = field(default_factory=dict)
    initial_capital: Decimal = Decimal("1000000")
    risk_per_trade_pct: Decimal = Decimal("0.01")
    stop_multiplier: Decimal = Decimal("2")
    constraints: PortfolioConstraints = field(default_factory=PortfolioConstraints)
    # A2：成本口径唯一出口。生产回测必须由 backtest_service 用 DB profile 构建；
    # None 时 run_backtest fail-closed，不再读取旧 1 tick/10 元默认（INV-COST-16）。
    cost_model: CostModel | None = None
    # 回测默认按“下一根 bar 开盘价 + 滑点”市价成交；实盘链路仍用限价单。
    execution_price_type: PriceType = PriceType.MARKET
    # 换月新仓的策略单品种上限余额（None 表示不缩量）。超限部分只缩新仓，
    # 旧仓仍全部平掉（INV-ROLL-4/23）；差额写 ROLL_REDUCED_BY_POSITION_LIMIT。
    position_cap_per_symbol: Quantity | None = None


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


@dataclass
class _PendingRoll:
    """已提交、等待下一根 bar 成交的换月事件（用于回填成交价/执行 bar）。

    ``*_seen`` 按订单记录已计入的累计成交量，``*_notional`` 记录成交额；
    SHFE 平今/平昨双桶必须累计并做成交额加权，不能互相覆盖。
    """

    event: dict[str, object]
    close_order_ids: list[str] = field(default_factory=list)
    open_order_ids: list[str] = field(default_factory=list)
    close_seen: dict[str, Decimal] = field(default_factory=dict)
    open_seen: dict[str, Decimal] = field(default_factory=dict)
    close_notional: Decimal = Decimal("0")
    open_notional: Decimal = Decimal("0")


def ts_id(bar: Bar) -> str:
    """bar 时间戳的紧凑字符串（用于移仓单的确定性 idempotency key）。"""
    return bar.ts.strftime("%Y%m%d%H%M")


class BacktestEngine:
    """回测引擎（单实例单组合的 M1 范围；多实例循环同构）。"""

    def __init__(
        self,
        config: BacktestConfig,
        market_data: BacktestMarketData,
        broker: BacktestBroker,
        instruments: dict[str, Instrument],
        clock: BacktestClock | None = None,
    ) -> None:
        self.config = config
        self.market_data = market_data
        self.broker = broker
        self.instruments = instruments
        self.clock = clock or BacktestClock(market_data.timeline[0])
        self.risk_engine = RiskEngine()
        self.pipeline = SignalPipeline(self.risk_engine, broker, instruments)
        self.roll_policy = RollPolicy()
        self._roll_events: list[dict[str, object]] = []
        self._pending_rolls: list[_PendingRoll] = []
        self._roll_blocked: set[tuple[str, str, str]] = set()

        self.instance = StrategyInstance(
            instance_id="bt-1",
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
        self.generator: SignalGenerator = make_generator(
            config.strategy_type.value, config.params
        )

    # ---- 主循环 ----

    def run(
        self,
        *,
        progress_callback: Callable[[int], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> BacktestResult:
        result = BacktestResult()
        ts: datetime | None = self.market_data.at_beginning()
        history: dict[str, list[Bar]] = {symbol: [] for symbol in self.market_data.symbols}
        last_prices: dict[str, Price] = {}
        current_day = ts.date() if ts else None
        current_trading_day: date | None = None
        total_bars = max(self.market_data.total_bars, 1)
        processed = 0
        last_pct = 0
        next_cancel_check = max(total_bars // 100, 100)

        while ts is not None:
            self.clock.advance(ts)
            bars_now = self.market_data.bars_at_current()

            # 0. 交易日切换：今仓 → 昨仓（21:00 夜盘归下一交易日，周五夜盘
            #    归下周一）。归属统一走 common.trading_calendar.trading_day_of，
            #    与行情分桶/实盘日切同源；必须在撮合本根 bar 之前日切。
            if bars_now:
                event_trading_day = max(
                    trading_day_of(bar.ts) for bar in bars_now.values()
                )
                if current_trading_day is None:
                    current_trading_day = event_trading_day
                elif event_trading_day != current_trading_day:
                    self._roll_to_new_trading_day()
                    current_trading_day = event_trading_day

            # 1. 只把“当前收盘时刻新完成”的 bar 放入策略历史，旧 bar 不重复喂。
            for symbol, bar in bars_now.items():
                history[symbol].append(bar)
                last_prices[symbol] = bar.close
                if bar.contract:
                    last_prices[bar.contract] = bar.close

            # 跨自然日重置当日盈亏（单日亏损限额按日计——不清零会误拒后续所有开仓）
            if current_day is not None and ts.date() != current_day:
                self.instance.daily_pnl = Money(ZERO)
            current_day = ts.date()

            # 2. 先撮合上一事件提交的挂单：本根 bar 的 open 就是信号后的
            #    第一个可成交价；限价单再用 high/low 判断是否穿透。
            filled = self.broker.on_bar_all(bars_now)
            self._apply_fills(filled, bars_now)

            # 3. 换约移仓（本事件发现 contract 变化 + 有持仓 → 平旧开新，
            #    订单同样等下一根 bar 成交）
            self._rollover(bars_now)

            # 4. 策略信号（只处理当前有新 bar 的品种，历史窗口截至当前时刻）
            signals = self.generator.on_bars(history, self.instance, ts, bars_now)

            # 5. 信号管线（组合预检 → 仓位 → 风控 → 报单；订单进入 pending）
            for signal in signals:
                atr = self._atr_of(history.get(signal.symbol, []))
                outcome = self.pipeline.process(
                    signal,
                    self.portfolio,
                    bars_now,
                    risk_per_trade_pct=self.config.risk_per_trade_pct,
                    stop_multiplier=self.config.stop_multiplier,
                    atr=atr,
                    price_type=self.config.execution_price_type,
                )
                result.outcomes.append(outcome)

            # 6. 记账（持仓按最新价 mark-to-market；pending 订单未成交不计）
            equity = self.broker.equity(last_prices)
            self.portfolio.equity = equity
            self.portfolio.update_peak()
            result.equity_curve.append((ts, Decimal(equity)))
            result.bars_processed += len(bars_now)
            processed += len(bars_now)

            if progress_callback is not None:
                pct = min(100, processed * 100 // total_bars)
                if pct > last_pct:
                    last_pct = pct
                    progress_callback(pct)
            if cancel_check is not None and processed >= next_cancel_check:
                if cancel_check():
                    raise BacktestCancelled(f"回测已被取消（已处理 {processed}/{total_bars} 根）")
                next_cancel_check = processed + max(total_bars // 100, 100)

            ts = self.market_data.advance()

        if progress_callback is not None and last_pct < 100:
            progress_callback(100)
        self._finalize_pending_rolls()
        result.trades = list(self.broker.trade_log)
        result.final_equity = Decimal(self.broker.equity(last_prices))
        result.roll_events = [dict(row) for row in self._roll_events]
        return result

    # ---- 内部 ----

    def _roll_to_new_trading_day(self) -> None:
        """交易日切换：实例与 broker 的今仓同时转昨仓（两处持仓必须同源）。"""
        for position in self.instance.positions.values():
            position.roll_new_year()
        self.broker.roll_positions_to_new_day()

    def _rollover(self, bars_now: dict[str, Bar]) -> None:
        """换约移仓：bar 的 contract 变化 → ``RollPolicy`` 决策 → 提交平旧/开新。

        语义保留“事件 bar 提交、下一根 bar 开盘成交”（与既有经典回测一致）：
        本事件发现来源合约变化，只提交 MARKET 单，等待下一根 bar 的 open 撮合；
        因此 16:30 后不会立即成交。数量/方向/缩量/保护单判定全部由
        ``RollPolicy`` 产出（INV-ROLL-18/22），这里只做执行映射。
        """
        for symbol, bar in bars_now.items():
            new_contract = getattr(bar, "contract", "") or ""
            if not is_contract_of(symbol, new_contract):
                continue  # 无有效合约信息（TDX L8 / tqsdk 连续合约）时不移仓
            for position in list(self.instance.open_positions()):
                if not is_contract_of(symbol, position.contract):
                    continue
                if position.contract == new_contract:
                    continue
                decision_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
                instrument = self.instruments.get(symbol) or self.instruments.get(
                    position.contract
                )
                shfe_like = (
                    instrument.exchange in SHFE_LIKE_EXCHANGES
                    if instrument is not None
                    else None
                )
                decision = self.roll_policy.decide(
                    RollInput(
                        symbol=symbol,
                        old_contract=position.contract,
                        new_contract=new_contract,
                        direction=position.direction,
                        net_qty=position.quantity,
                        strategy_qty=position.quantity,
                        manual_qty=Quantity(ZERO),
                        today_qty=position.today_quantity,
                        yesterday_qty=position.yesterday_quantity,
                        position_cap_remaining=self.config.position_cap_per_symbol,
                        cost_basis_price=position.avg_price,
                        quote_ready=True,
                        shfe_like=shfe_like,
                    )
                )
                event: dict[str, object] = {
                    "symbol": symbol,
                    "old_contract": position.contract,
                    "new_contract": new_contract,
                    "ts": decision_ts.isoformat(),
                    "event_ts": decision_ts.isoformat(),
                    "decision_ts": decision_ts.isoformat(),
                    "exec_bar_ts": None,
                    "qty": str(decision.planned_qty),
                    "direction": str(position.direction),
                    "close_qty": str(decision.close_qty),
                    "open_qty": str(decision.open_qty),
                    "close_price": None,
                    "open_price": None,
                    "reduced_qty": str(decision.reduced_qty),
                    "cost": "NOT_APPLICABLE",
                    "cost_basis_source": decision.cost_basis_source,
                    "filled_close_qty": "0",
                    "filled_open_qty": "0",
                    "trigger_source": "backtest",
                    "status": decision.initial_status,
                    "blocked_reasons": list(decision.blocked_reasons),
                }
                key = (symbol, position.contract, new_contract)
                if decision.manual_required or not decision.executable or decision.close_qty <= ZERO:
                    # 数据不合法/归属不一致：记录一次并停止，不静默跳过，
                    # 也不提交半成品计划（设计 §3 INV-ROLL-20）。
                    if key not in self._roll_blocked:
                        self._roll_blocked.add(key)
                        self._roll_events.append(event)
                    continue
                pending = _PendingRoll(event=event)
                reverse = (
                    Direction.SHORT if position.direction is Direction.LONG else Direction.LONG
                )
                # 先平旧：顺序写入 broker.orders，保证下一根 bar 先撮合平仓。
                for close_leg in decision.close_legs:
                    offset = _ROLL_OFFSET_TO_ORDER[close_leg.offset]
                    order = self.broker.submit(
                        OrderCommand(
                            instance_id=self.instance.instance_id,
                            contract=position.contract,
                            symbol=symbol,
                            direction=reverse,
                            offset=offset,
                            quantity=close_leg.quantity,
                            price_type=PriceType.MARKET,
                            signal_id=(
                                f"rollover-close-{position.contract}-{ts_id(bar)}"
                                f"-{close_leg.offset}"
                            ),
                        )
                    )
                    pending.close_order_ids.append(order.order_id)
                for open_leg in decision.open_legs:
                    if open_leg.leg_group != ROLL_LEG_GROUP_STRATEGY:
                        continue
                    order = self.broker.submit(
                        OrderCommand(
                            instance_id=self.instance.instance_id,
                            contract=new_contract,
                            symbol=symbol,
                            direction=position.direction,
                            offset=Offset.OPEN,
                            quantity=open_leg.quantity,
                            price_type=PriceType.MARKET,
                            signal_id=f"rollover-open-{new_contract}-{ts_id(bar)}",
                        )
                    )
                    pending.open_order_ids.append(order.order_id)
                event["status"] = "EXECUTING"
                self._roll_events.append(event)
                self._pending_rolls.append(pending)

    def _apply_fills(
        self, filled: list[Order], bars_now: dict[str, Bar] | None = None
    ) -> None:
        for order in filled:
            if order.avg_fill_price is None:
                continue
            instrument = self.instruments.get(order.symbol) or self.instruments.get(order.contract)
            if instrument is None:
                continue
            fill = Fill(
                quantity=Quantity(order.filled_quantity),
                price=Price(order.avg_fill_price),
            )
            if order.offset is Offset.OPEN:
                position = self.instance.position_for(
                    order.contract, order.direction, instrument.multiplier
                )
                position.add(fill)
            else:
                existing = self.instance.positions.get(order.contract)
                if existing is not None and not existing.is_flat():
                    realized = self._reduce_instance_position(existing, order, fill)
                    self.instance.daily_pnl = Money(
                        Decimal(self.instance.daily_pnl) + Decimal(realized)
                    )
                    if existing.is_flat():
                        self.instance.close_position(order.contract)
            self._record_roll_fill(order, bars_now)

    @staticmethod
    def _reduce_instance_position(
        position: Position, order: Order, fill: Fill
    ) -> Decimal:
        """实例持仓按订单开平标志扣减（与 broker 今昨桶同序，禁止只减总量）。"""
        if order.offset is Offset.CLOSE_TODAY:
            return Decimal(position.reduce(fill, close_today=True))
        if order.offset is Offset.CLOSE_YESTERDAY:
            return Decimal(position.reduce(fill, close_today=False))
        quantity = Decimal(fill.quantity)
        today_qty = min(Decimal(position.today_quantity), quantity)
        realized = ZERO
        if today_qty > ZERO:
            realized += Decimal(
                position.reduce(
                    Fill(Quantity(today_qty), fill.price), close_today=True
                )
            )
        rest = quantity - today_qty
        if rest > ZERO:
            realized += Decimal(
                position.reduce(Fill(Quantity(rest), fill.price), close_today=False)
            )
        return realized

    def _record_roll_fill(
        self, order: Order, bars_now: dict[str, Bar] | None = None
    ) -> None:
        """把换月订单的实际成交价/执行 bar 回填到事件（报告可复核）。"""
        for pending in self._pending_rolls:
            event = pending.event
            if order.order_id not in (*pending.close_order_ids, *pending.open_order_ids):
                continue
            bar = bars_now.get(order.symbol) if bars_now else None
            if bar is not None:
                event["exec_bar_ts"] = bar.ts.isoformat()
            is_close = order.order_id in pending.close_order_ids
            seen = pending.close_seen if is_close else pending.open_seen
            previous = seen.get(order.order_id, ZERO)
            current = Decimal(order.filled_quantity)
            price = order.avg_fill_price
            if current > previous and price is not None:
                delta = current - previous
                seen[order.order_id] = current
                if is_close:
                    pending.close_notional += delta * Decimal(price)
                else:
                    pending.open_notional += delta * Decimal(price)
            close_qty = sum(pending.close_seen.values(), ZERO)
            open_qty = sum(pending.open_seen.values(), ZERO)
            event["cost"] = str(self._roll_cost_of(pending)) if (
                close_qty > ZERO or open_qty > ZERO
            ) else event.get("cost", "NOT_APPLICABLE")
            if close_qty > ZERO:
                event["filled_close_qty"] = str(close_qty)
                event["close_price"] = str(pending.close_notional / close_qty)
            if open_qty > ZERO:
                event["filled_open_qty"] = str(open_qty)
                event["open_price"] = str(pending.open_notional / open_qty)
            planned_close = Decimal(str(event.get("close_qty") or "0"))
            planned_open = Decimal(str(event.get("open_qty") or "0"))
            if close_qty >= planned_close and (
                planned_open <= ZERO or open_qty >= planned_open
            ):
                event["status"] = "EXECUTED"
                self._pending_rolls.remove(pending)
            elif close_qty > ZERO or open_qty > ZERO:
                event["status"] = "PARTIAL"
            return

    def _finalize_pending_rolls(self) -> None:
        """最后一根 bar 提交、已无后续 bar 撮合的换月按实际成交收敛终态。

        回测结束时不得把事件留在 ``EXECUTING``：没有任何成交 → ``UNFILLED``；
        部分成交 → ``PARTIAL``；全部成交 → ``EXECUTED``（成交数量写入事件，
        报告可见），避免“看似执行中”的假终态。
        """
        for pending in list(self._pending_rolls):
            event = pending.event
            close_filled = sum(
                (self._filled_qty(order_id) for order_id in pending.close_order_ids),
                ZERO,
            )
            open_filled = sum(
                (self._filled_qty(order_id) for order_id in pending.open_order_ids),
                ZERO,
            )
            event["filled_close_qty"] = str(close_filled)
            event["filled_open_qty"] = str(open_filled)
            if close_filled > ZERO and pending.close_notional > ZERO:
                event["close_price"] = str(pending.close_notional / close_filled)
            if open_filled > ZERO and pending.open_notional > ZERO:
                event["open_price"] = str(pending.open_notional / open_filled)
            if close_filled > ZERO or open_filled > ZERO:
                event["cost"] = str(self._roll_cost_of(pending))
            planned_close = Decimal(str(event.get("close_qty") or "0"))
            planned_open = Decimal(str(event.get("open_qty") or "0"))
            if close_filled >= planned_close and (
                planned_open <= ZERO or open_filled >= planned_open
            ):
                event["status"] = "EXECUTED"
            elif close_filled > ZERO or open_filled > ZERO:
                event["status"] = "PARTIAL"
            else:
                event["status"] = "UNFILLED"
            self._pending_rolls.remove(pending)

    def _filled_qty(self, order_id: str) -> Decimal:
        order = self.broker.query(order_id)
        return Decimal(order.filled_quantity) if order is not None else ZERO

    def _roll_cost_of(self, pending: _PendingRoll) -> Decimal:
        """换月事件手续费合计（平旧 + 开新两腿，来自 broker 成交流水）。"""
        order_ids = {*pending.close_order_ids, *pending.open_order_ids}
        return sum(
            (
                Decimal(str(trade.get("commission", 0)))
                for trade in self.broker.trade_log
                if trade.get("order_id") in order_ids
            ),
            ZERO,
        )

    @staticmethod
    def _atr_of(history: list[Bar]) -> Decimal:
        if len(history) < 2:
            return Decimal("1")  # 无足够历史时给非零值，让仓位计算可用
        trs = [
            max(
                Decimal(b.high) - Decimal(b.low),
                abs(Decimal(b.high) - Decimal(b.close)),
                abs(Decimal(b.low) - Decimal(b.close)),
            )
            for b in history[-20:]
        ]
        atr = sum(trs, Decimal("0")) / Decimal(len(trs))
        return atr if atr > ZERO else Decimal("1")


_ROLL_OFFSET_TO_ORDER = {
    ROLL_OFFSET_CLOSE: Offset.CLOSE,
    ROLL_OFFSET_CLOSE_TODAY: Offset.CLOSE_TODAY,
    ROLL_OFFSET_CLOSE_YESTERDAY: Offset.CLOSE_YESTERDAY,
}


__all__ = [
    "BacktestCancelled",
    "BacktestConfig",
    "BacktestResult",
    "BacktestEngine",
]
