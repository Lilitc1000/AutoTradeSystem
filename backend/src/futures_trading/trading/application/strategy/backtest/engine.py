"""BacktestEngine：事件驱动回测主循环。

时间语义：bar.ts 是起点，事件时间是 ts+interval（收盘）。每个事件：
  1. 只接收当前收盘时刻新完成的 bar（旧 bar 不重复喂）
  2. 换月事件：按事件所属交易日的**首根 bar** 执行（有夜盘 → 21:00，
     无夜盘商品 → 09:00，金融 CFFEX → 09:30）；平旧=前一根 close，开新=本根 open
  3. 再撮合上一事件提交的挂单（市价单按本根 open，限价单按 high/low）
  4. 策略只对“有新 bar”的品种产生 Signal（防未来函数）
  5. SignalPipeline：组合预检 → 仓位计算 → 风控终检 → 报单（pending）
  6. 成交回报更新持仓 / 当日盈亏，并按最新价 mark-to-market 权益

换月口径（M-3）：主连在夜盘开盘拼接，事件文件里的 ``ts``（换月交易日首根：
夜盘品种 21:00 / 无夜盘商品 09:00 / 金融 CFFEX 09:30）只是日线 open 的
校验时点，不是换月时刻。执行价全部取自主连 bar
序列自身——平旧=执行根前一根 close（旧合约在主连上的最后价），开新=执行根
open（新合约在主连上的首价）；事件 ``old_price/new_price`` 降级为校验值。
因此 basis 通过真实平/开自然进 PnL，roll_cost 仍只含两腿手续费。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from futures_trading.common.instrument import Instrument
from futures_trading.common.order_contract import PriceType

from .....common.errors import ValidationError
from .....common.market_data_dto import Bar
from .....common.trading_calendar import trading_day_of
from .....common.types import ZERO, Money, Price, Quantity
from ....domain.model.portfolio import Portfolio, PortfolioConstraints
from ....domain.model.strategy import InstanceMode, StrategyInstance, StrategyType
from ....domain.service.cost_model import CostModel
from ....domain.service.risk_engine import RiskEngine
from ....infrastructure.backtest.backtest_broker import BacktestBroker
from ....infrastructure.backtest.clock import BacktestClock
from ....infrastructure.backtest.market_data import BacktestMarketData
from ...roll import RollBook, RollEvent, RollFillLedger
from ..signals import SignalGenerator, make_generator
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
from .signal_pipeline import SignalOutcome, SignalPipeline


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
    # R-11.13：换月事件源（已按回测日期区间裁剪）。None/空 = 无换月数据，
    # 报告据此标记 NOT_APPLICABLE，不再用 bar.contract 变化猜换月。
    roll_book: RollBook | None = None
    # 路 A（设计 §1 Q1）：指标序列后复权口径。2026-11-27 起默认 **ratio**
    # （对齐 TB 官方选择：收益率类指标换月点连续）；difference/none 保留为
    # 合法配置项。ratio 同段内因子恒定 → MA 交叉/真实止损/手数逐位不变
    # （缩放不变性）；sizing ATR 改吃 raw history（真实点数）。
    # 只影响喂给 generator 的 adj 序列；撮合/平旧价/equity 永远吃 raw。
    roll_adjust: str = "ratio"
    # 任务周期（报告 period/execution_interval 用）；空则从 bars 推导。
    interval: str = ""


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
    # A2c 慢执行审计/统计；快执行保持空列表/全零，不进入既有六域。
    pending_audit: list[dict[str, object]] = field(default_factory=list)
    pending_stats: dict[str, int] = field(default_factory=dict)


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
        self._roll_events: list[dict[str, object]] = []
        self._pending_rolls: list[RollFillLedger] = []
        # R-11.13：换月由 RollBook 事件游标驱动（与用户策略路径同式），
        # bar.contract 变化不再产生任何交易。游标按 market_data 品种预先建表，
        # 运行期只推进 6 条/品种，避免 173k 根 1m 上重复拷贝事件列表。
        self.roll_book = config.roll_book or RollBook({})
        self._roll_by_symbol: dict[str, list[RollEvent]] = {
            symbol: self.roll_book.events(symbol) for symbol in market_data.symbols
        }
        self._last_contract: dict[str, str] = {}
        self._risk_events = RiskEventLog()

        self.instance = StrategyInstance(
            instance_id="bt-1",
            strategy_id=config.strategy_type.value.lower(),
            param_version=config.param_version,
            mode=InstanceMode.BACKTEST,
            capital_slice=Money(config.initial_capital),
            slice_peak=Money(config.initial_capital),
        )
        # B-6：换月裁决缓存（最近一根已收信号 bar 的结论，只读不重算）。
        self._verdicts = VerdictTracker(self.instance)
        self._fills = InstanceFillApplier(
            self.instance,
            self.instruments,
            self._risk_events,
            RollFillBook(self._pending_rolls, self.broker.trade_log),
        )
        # M-3：换月执行时点 = 事件所属交易日的首根 bar；游标/调度/裁决/
        # 报告行由共享 ``BuiltinRollCoordinator`` 统一编排。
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
        # 路 A：adj 序列增量平移状态（A2b 共享 ``AdjustedBarSeries``）。
        self._adjusted = AdjustedBarSeries(
            self._roll_by_symbol,
            config.roll_adjust,
            self._rolls.event_trading_day,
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
        # 路 A（INV-ADJ-1/3）：history 只存真实价（平旧价取数）；history_adj
        # 存后复权价（只喂指标）。两份序列不得混用——撮合/账本侧见 adj=True
        # 即 fail-fast。
        history: dict[str, list[Bar]] = {symbol: [] for symbol in self.market_data.symbols}
        history_adj: dict[str, list[Bar]] = {
            symbol: [] for symbol in self.market_data.symbols
        }
        last_prices: dict[str, Price] = {}
        daily_pnl = DailyPnlTracker(self.instance, ts.date() if ts else None)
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
            bar_tds: dict[str, date] = {}
            if bars_now:
                bar_tds = {
                    symbol: trading_day_of(bar.ts) for symbol, bar in bars_now.items()
                }
                event_trading_day = max(bar_tds.values())
                if current_trading_day is None:
                    current_trading_day = event_trading_day
                elif event_trading_day != current_trading_day:
                    roll_positions_to_new_day(self.instance, self.broker)
                    current_trading_day = event_trading_day

            # 1. 只把“当前收盘时刻新完成”的 bar 放入策略历史，旧 bar 不重复喂。
            #    prev_close 保留本根之前最后一根 close（换月平旧价）。
            prev_close: dict[str, Price] = {}
            for symbol, bar in bars_now.items():
                if history[symbol]:
                    prev_bar = history[symbol][-1]
                    if prev_bar.adj:
                        # INV-ADJ-1（fail-fast）：换月平旧价必须真实价。
                        raise ValidationError(
                            f"{symbol} 平旧价取到后复权 bar（INV-ADJ-1）"
                        )
                    prev_close[symbol] = Price(prev_bar.close)
                history[symbol].append(bar)
                history_adj[symbol].append(
                    self._adjusted.adjusted_bar(symbol, bar, bar_tds[symbol])
                )
                if bar.adj:
                    # INV-ADJ-1（fail-fast）：mark-to-market 权益必须真实价。
                    raise ValidationError(
                        f"{symbol} 权益标记收到后复权 bar（INV-ADJ-1）"
                    )
                last_prices[symbol] = bar.close
                if bar.contract:
                    last_prices[bar.contract] = bar.close
                    self._last_contract[symbol] = bar.contract

            # 跨自然日重置当日盈亏（单日亏损限额按日计——不清零会误拒后续所有开仓）
            daily_pnl.reset_if_new_day(ts.date())

            # 2. 换月先于本根 bar 的其它撮合执行：换月成交价就是本根 open，
            #    同日该品种的旧挂单被撤，不再按新价错配（M-3）。
            self._roll_events.extend(
                self._rolls.advance(bars_now, prev_close.get)
            )
            self._risk_events.drain_broker_rejections(self.broker)

            # 3. 先撮合上一事件提交的挂单：本根 bar 的 open 就是信号后的
            #    第一个可成交价；限价单再用 high/low 判断是否穿透。
            filled = self.broker.on_bar_all(bars_now)
            self._risk_events.drain_broker_rejections(self.broker)
            self._fills.apply_fills(filled, bars_now)

            # 4. 策略信号（只处理当前有新 bar 的品种，历史窗口截至当前时刻；
            #    指标吃后复权序列，换月点连续——路 A INV-ADJ-3）
            # adj_mode 传给策略：ratio 复权时止损均价须按乘法因子折算（P1-1）
            signals = self.generator.on_bars(
                history_adj, self.instance, ts, bars_now,
                adj_mode=self.config.roll_adjust,
            )
            step_outcomes: list[SignalOutcome] = []

            # 5. 信号管线（组合预检 → 仓位 → 风控 → 报单；订单进入 pending）
            # sizing ATR 吃 **raw** history（真实点数）：止损距离直入手数公式，
            # 不得用 adj 序列（ratio 下会被因子缩放）。difference 下 adj 序列
            # 的段内 TR 与 raw 逐位相等（常数偏移在 TR 内抵消），baseline 不变。
            for signal in signals:
                atr = atr_of(history.get(signal.symbol, []))
                outcome = self.pipeline.process(
                    signal,
                    self.portfolio,
                    bars_now,
                    risk_per_trade_pct=self.config.risk_per_trade_pct,
                    stop_multiplier=self.config.stop_multiplier,
                    atr=atr,
                    price_type=self.config.execution_price_type,
                )
                step_outcomes.append(outcome)
                result.outcomes.append(outcome)

            # 5.5 B-6：信号处理步后更新换月裁决缓存（最近一根已收信号 bar
            # 的结论）。换月执行根（下一事件的 step 2）只读这里写下的结论，
            # 自身不参与信号计算——无未来函数（INV-B6-1）。
            self._verdicts.update(bars_now, step_outcomes)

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
        result.roll_events = [dict(row) for row in self._roll_events]
        result.risk_events = [dict(row) for row in self._risk_events.rows]
        return result

    # ---- 内部 ----



__all__ = [
    "BacktestCancelled",
    "BacktestConfig",
    "BacktestResult",
    "BacktestEngine",
]
