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
from datetime import datetime
from decimal import Decimal

from ....common.types import ZERO, Money, Price, Quantity
from ...application.dtos import Bar, OrderCommand
from ...application.signal_pipeline import SignalOutcome, SignalPipeline
from ...application.strategy import SignalGenerator, make_generator
from ...domain.model.instrument import Instrument, is_contract_of
from ...domain.model.order import Offset, Order, PriceType
from ...domain.model.portfolio import Portfolio, PortfolioConstraints
from ...domain.model.position import Fill
from ...domain.model.signal import Direction
from ...domain.model.strategy import InstanceMode, StrategyInstance, StrategyType
from ...domain.service.risk_engine import RiskEngine
from .backtest_broker import BacktestBroker
from .clock import BacktestClock
from .market_data import BacktestMarketData
from .slippage_model import SlippageModel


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
    slippage_ticks: Decimal = Decimal("1")
    commission_per_lot: Decimal = Decimal("10")
    # 回测默认按“下一根 bar 开盘价 + 滑点”市价成交；实盘链路仍用限价单。
    execution_price_type: PriceType = PriceType.MARKET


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
        total_bars = max(self.market_data.total_bars, 1)
        processed = 0
        last_pct = 0
        next_cancel_check = max(total_bars // 100, 100)

        while ts is not None:
            self.clock.advance(ts)
            bars_now = self.market_data.bars_at_current()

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
            self._apply_fills(filled)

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
        result.trades = list(self.broker.trade_log)
        result.final_equity = Decimal(self.broker.equity(last_prices))
        return result

    # ---- 内部 ----

    def _rollover(self, bars_now: dict[str, Bar]) -> None:
        """换约移仓：主力合约切换时把持仓从旧合约搬到新合约。

        回测用的是主力连续序列（每根 bar 带 contract——来源合约）。当 bar 的
        contract 与已持仓合约不同，说明发生了换约：机械地**平旧开新**
        （数量一致、按当前 bar 真实价成交），手续费与滑点由 broker 正常计入
        ——移仓是真实成本，不计会高估策略收益。
        """
        for symbol, bar in bars_now.items():
            new_contract = getattr(bar, "contract", "") or ""
            if not is_contract_of(symbol, new_contract):
                continue  # 无有效合约信息（TDX L8 / tqsdk 连续合约）时不移仓
            for position in self.instance.open_positions():
                if not is_contract_of(symbol, position.contract):
                    continue
                if position.contract == new_contract:
                    continue
                reverse = Direction.SHORT if position.direction is Direction.LONG else Direction.LONG
                for direction, offset, contract in (
                    (reverse, Offset.CLOSE, position.contract),
                    (position.direction, Offset.OPEN, new_contract),
                ):
                    self.broker.submit(
                        OrderCommand(
                            instance_id=self.instance.instance_id,
                            contract=contract,
                            symbol=symbol,
                            direction=direction,
                            offset=offset,
                            quantity=position.quantity,
                            price_type=PriceType.MARKET,
                            signal_id=f"rollover-{position.contract}-{ts_id(bar)}",
                        )
                    )

    def _apply_fills(self, filled: list[Order]) -> None:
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
                    realized = existing.reduce(fill)
                    self.instance.daily_pnl = Money(
                        Decimal(self.instance.daily_pnl) + Decimal(realized)
                    )
                    if existing.is_flat():
                        self.instance.close_position(order.contract)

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


__all__ = [
    "BacktestCancelled",
    "BacktestConfig",
    "BacktestResult",
    "BacktestEngine",
    "SlippageModel",
]
