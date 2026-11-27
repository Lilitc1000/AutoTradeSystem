"""BacktestEngine：事件驱动回测主循环。

时间语义：bar.ts 是起点，事件时间是 ts+interval（收盘）。每个事件：
  1. 只接收当前收盘时刻新完成的 bar（旧 bar 不重复喂）
  2. 换月事件：按事件所属交易日的**首根 bar** 执行（有夜盘 → 21:00，
     无夜盘 → 09:00）；平旧=前一根 close，开新=本根 open
  3. 再撮合上一事件提交的挂单（市价单按本根 open，限价单按 high/low）
  4. 策略只对“有新 bar”的品种产生 Signal（防未来函数）
  5. SignalPipeline：组合预检 → 仓位计算 → 风控终检 → 报单（pending）
  6. 成交回报更新持仓 / 当日盈亏，并按最新价 mark-to-market 权益

换月口径（M-3）：主连在夜盘开盘拼接，事件文件里的 ``ts``（换月日日盘首根
09:00）只是日线 open 的校验时点，不是换月时刻。执行价全部取自主连 bar
序列自身——平旧=执行根前一根 close（旧合约在主连上的最后价），开新=执行根
open（新合约在主连上的首价）；事件 ``old_price/new_price`` 降级为校验值。
因此 basis 通过真实平/开自然进 PnL，roll_cost 仍只含两腿手续费。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from ....common.errors import ValidationError
from ....common.trading_calendar import trading_day_of
from ....common.types import ZERO, Money, Price, Quantity
from ...application.dtos import Bar
from ...application.roll import ROLL_VERDICT_MAX_LAG, RollBook, RollEvent, RollVerdict
from ...application.signal_pipeline import SignalOutcome, SignalPipeline
from ...application.strategy import SignalGenerator, make_generator
from ...domain.model.instrument import (
    SHFE_LIKE_EXCHANGES,
    Instrument,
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

# 事件价与 bar 执行价的偏差超过该比例，说明事件与 bar 对不上（合约/交易日错配），
# 而不是 09:00 与 21:00 的天然 12 小时价差噪声。
SUSPICIOUS_PRICE_DIFF_PCT = 0.05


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


@dataclass
class _PendingRoll:
    """换月事件的成交回填上下文（force_fill 即时成交后仍走同一记账路径）。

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
    # B-6：CLOSE_ONLY 分支只平旧不开新——成交回填完成时行级 status 记
    # CLOSE_ONLY（平旧腿是真实成交），不计入 roll_executed_count。
    close_only: bool = False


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
        # R-11.13：换月由 RollBook 事件游标驱动（与用户策略路径同式），
        # bar.contract 变化不再产生任何交易。游标按 market_data 品种预先建表，
        # 运行期只推进 6 条/品种，避免 173k 根 1m 上重复拷贝事件列表。
        self.roll_book = config.roll_book or RollBook({})
        self._roll_by_symbol: dict[str, list[RollEvent]] = {
            symbol: self.roll_book.events(symbol) for symbol in market_data.symbols
        }
        self._roll_cursor: dict[str, int] = {
            symbol: 0 for symbol in self._roll_by_symbol
        }
        self._last_contract: dict[str, str] = {}
        self._risk_events: list[dict[str, object]] = []
        # M-3：换月执行时点 = 事件所属交易日的首根 bar。按品种记录上一根 bar
        # 的交易日，用于识别“当日首根”；事件交易日按交易历换算并缓存。
        self._bar_trading_day: dict[str, date] = {}
        self._event_trading_day: dict[tuple[str, datetime], date] = {}

        # B-6：换月裁决缓存（最近一根已收信号 bar 的结论，只读不重算）。
        # _verdict_seq 按品种记录已收信号 bar 计数，换月执行根用它判定
        # 裁决时效（> ROLL_VERDICT_MAX_LAG 视同缺失，fail-closed）。
        self._verdict_seq: dict[str, int] = {
            symbol: 0 for symbol in market_data.symbols
        }
        self._last_verdict: dict[str, RollVerdict] = {}

        # 路 A：adj 序列增量平移状态。offset/factor 只按「事件交易日 > bar
        # 交易日」扣减（Q5 交易日口径，与 roll.adjust_bars 逐位一致）；
        # difference 用增量加减（Decimal 精确），ratio 每根按剩余事件重算
        # （避免连除舍入破坏 INV-ADJ-3 逐位一致）。
        if config.roll_adjust not in {"difference", "ratio", "none"}:
            raise ValidationError("roll_adjust 必须是 difference/ratio/none")
        self._adj_timelines: dict[str, list[tuple[date, RollEvent]]] = {}
        self._adj_cursor: dict[str, int] = {}
        self._adj_gap: dict[str, Decimal] = {}
        for symbol, events in self._roll_by_symbol.items():
            if config.roll_adjust == "none" or not events:
                self._adj_timelines[symbol] = []
                self._adj_cursor[symbol] = 0
                self._adj_gap[symbol] = ZERO
                continue
            timeline = [
                (self._trading_day_of_event(symbol, event), event)
                for event in events
            ]
            self._adj_timelines[symbol] = timeline
            self._adj_cursor[symbol] = 0
            self._adj_gap[symbol] = sum(
                (event.gap for _, event in timeline), ZERO
            )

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
        # 路 A（INV-ADJ-1/3）：history 只存真实价（平旧价取数）；history_adj
        # 存后复权价（只喂指标）。两份序列不得混用——撮合/账本侧见 adj=True
        # 即 fail-fast。
        history: dict[str, list[Bar]] = {symbol: [] for symbol in self.market_data.symbols}
        history_adj: dict[str, list[Bar]] = {
            symbol: [] for symbol in self.market_data.symbols
        }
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
            #    同时按品种记录“当日首根”，供换月执行时点判定（M-3）。
            bar_tds: dict[str, date] = {}
            day_first: dict[str, bool] = {}
            if bars_now:
                bar_tds = {
                    symbol: trading_day_of(bar.ts) for symbol, bar in bars_now.items()
                }
                event_trading_day = max(bar_tds.values())
                if current_trading_day is None:
                    current_trading_day = event_trading_day
                elif event_trading_day != current_trading_day:
                    self._roll_to_new_trading_day()
                    current_trading_day = event_trading_day
                for symbol, trading_day in bar_tds.items():
                    if self._bar_trading_day.get(symbol) != trading_day:
                        day_first[symbol] = True
                    self._bar_trading_day[symbol] = trading_day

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
                    self._adjusted_bar(symbol, bar, bar_tds[symbol])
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
            if current_day is not None and ts.date() != current_day:
                self.instance.daily_pnl = Money(ZERO)
            current_day = ts.date()

            # 2. 换月先于本根 bar 的其它撮合执行：换月成交价就是本根 open，
            #    同日该品种的旧挂单被撤，不再按新价错配（M-3）。
            self._rollover(bars_now, bar_tds, day_first, prev_close)
            self._drain_broker_rejections()

            # 3. 先撮合上一事件提交的挂单：本根 bar 的 open 就是信号后的
            #    第一个可成交价；限价单再用 high/low 判断是否穿透。
            filled = self.broker.on_bar_all(bars_now)
            self._drain_broker_rejections()
            self._apply_fills(filled, bars_now)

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
                step_outcomes.append(outcome)
                result.outcomes.append(outcome)

            # 5.5 B-6：信号处理步后更新换月裁决缓存（最近一根已收信号 bar
            # 的结论）。换月执行根（下一事件的 step 2）只读这里写下的结论，
            # 自身不参与信号计算——无未来函数（INV-B6-1）。
            self._update_verdicts(bars_now, step_outcomes)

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
        result.risk_events = [dict(row) for row in self._risk_events]
        return result

    # ---- 内部 ----

    def _adjusted_bar(self, symbol: str, bar: Bar, bar_td: date) -> Bar:
        """按游标增量给出该 bar 的后复权形态（无平移时原样返回）。

        difference：pending_gap 初始 = 全部事件 gap 之和，事件交易日 <= bar
        交易日时扣减（加减精确，与 ``adjust_bars`` 全量求和逐位一致）；
        ratio：每根按剩余事件重算因子（避免连除舍入）。
        """
        timeline = self._adj_timelines.get(symbol)
        if not timeline:
            return bar
        cursor = self._adj_cursor[symbol]
        while cursor < len(timeline) and timeline[cursor][0] <= bar_td:
            cursor += 1
        self._adj_cursor[symbol] = cursor
        later = timeline[cursor:]
        if not later:
            self._adj_gap[symbol] = ZERO
            return bar
        if self.config.roll_adjust == "difference":
            offset = sum((event.gap for _, event in later), ZERO)
            self._adj_gap[symbol] = offset
            if offset == ZERO:
                return bar
            return replace(
                bar,
                open=Price(Decimal(bar.open) + offset),
                high=Price(Decimal(bar.high) + offset),
                low=Price(Decimal(bar.low) + offset),
                close=Price(Decimal(bar.close) + offset),
                adj=True,
            )
        factor = Decimal("1")
        for _, event in later:
            if event.old_price != 0:
                factor *= event.new_price / event.old_price
        if factor == 1:
            return bar
        return replace(
            bar,
            open=Price(Decimal(bar.open) * factor),
            high=Price(Decimal(bar.high) * factor),
            low=Price(Decimal(bar.low) * factor),
            close=Price(Decimal(bar.close) * factor),
            adj=True,
            adj_factor=factor,
        )

    def _roll_to_new_trading_day(self) -> None:
        """交易日切换：实例与 broker 的今仓同时转昨仓（两处持仓必须同源）。"""
        for position in self.instance.positions.values():
            position.roll_new_year()
        self.broker.roll_positions_to_new_day()

    def _update_verdicts(
        self, bars_now: dict[str, Bar], outcomes: list[SignalOutcome]
    ) -> None:
        """B-6：每根已收信号 bar 后按品种更新裁决缓存（INV-B6-2 只读既有结论）。

        推导规则（与 CODE 内核 strategy_runtime 同构）：本根产出 EXECUTED
        平仓（信号方向与持仓反向）→ FLAT；EXECUTED 开仓 → HOLD(信号方向)；
        无 EXECUTED 时回退当前持仓——有仓 HOLD(持仓方向)，空仓 FLAT。
        """
        by_symbol: dict[str, list[SignalOutcome]] = {}
        for outcome in outcomes:
            by_symbol.setdefault(outcome.signal.symbol, []).append(outcome)
        for symbol, bar in bars_now.items():
            self._verdict_seq[symbol] = self._verdict_seq.get(symbol, 0) + 1
            self._last_verdict[symbol] = self._derive_verdict(
                symbol,
                bar.ts + timedelta(minutes=bar.interval_minutes),
                by_symbol.get(symbol, []),
            )

    def _derive_verdict(
        self, symbol: str, ts: datetime, outcomes: list[SignalOutcome]
    ) -> RollVerdict:
        seq = self._verdict_seq.get(symbol, 0)
        executed = [
            outcome for outcome in outcomes if outcome.status == "EXECUTED"
        ]
        if executed:
            last = executed[-1]
            position = self._symbol_position(symbol)
            if position is not None and position.direction is not last.signal.direction:
                # EXECUTED 平仓：本根已提交平仓指令（INV-B6-1 只读该结论）。
                return RollVerdict("FLAT", None, ts, seq)
            return RollVerdict("HOLD", last.signal.direction, ts, seq)
        position = self._symbol_position(symbol)
        if position is not None:
            return RollVerdict("HOLD", position.direction, ts, seq)
        return RollVerdict("FLAT", None, ts, seq)

    def _symbol_position(self, symbol: str) -> Position | None:
        """该品种当前的实例持仓（含 rb9999 主连标签，取第一个）。"""
        for position in self.instance.open_positions():
            if _belongs_to(symbol, position.contract):
                return position
        return None

    def _rollover(
        self,
        bars_now: dict[str, Bar],
        bar_tds: dict[str, date],
        day_first: dict[str, bool],
        prev_close: dict[str, Price],
    ) -> None:
        """换月执行时点：事件所属交易日的**首根 bar**（M-3）。

        ``event.ts`` 是换月交易日首根 bar 时刻（B-8：有夜盘品种 = 前一交易日
        21:00，无夜盘品种 = 09:00），用途只是事件锚点，**不是换月时刻**；
        主连在换月交易日首根拼接。因此按 ``trading_day_of`` 归属交易日，在该
        品种当日第一根 bar 上执行（对 ts 时刻不敏感，不写死 09:00/21:00）。
        """
        for symbol, events in self._roll_by_symbol.items():
            cursor = self._roll_cursor[symbol]
            bar = bars_now.get(symbol)
            if bar is None:
                continue
            bar_trading_day = bar_tds[symbol]
            while cursor < len(events):
                event = events[cursor]
                event_trading_day = self._trading_day_of_event(symbol, event)
                if event_trading_day < bar_trading_day:
                    # 该交易日没有任何 bar（数据缺口）：一次性跳过，不阻塞后续事件。
                    self._skip_roll(symbol, event, "SKIPPED_NO_BAR")
                    cursor += 1
                    continue
                if event_trading_day > bar_trading_day:
                    break
                if not day_first.get(symbol, False):
                    # 当日首根已过（引擎从盘中起跑且事件未消费）：留待次日判定。
                    break
                self._roll_symbol(
                    symbol,
                    event,
                    bar,
                    prev_close.get(symbol),
                )
                cursor += 1
            self._roll_cursor[symbol] = cursor

    def _trading_day_of_event(self, symbol: str, event: RollEvent) -> date:
        """事件所属交易日（与 bar 同源：common.trading_calendar.trading_day_of）。

        日历不可用/日期越界时直接抛错（P2-1：与 roll.adjust_bars 的
        fail-closed 口径统一），不再退化自然日——自然日口径会把夜盘品种的
        换月边界错划一天，静默产生与 adjust_bars 不同的复权序列。
        """
        key = (symbol, event.ts)
        cached = self._event_trading_day.get(key)
        if cached is None:
            cached = trading_day_of(event.ts)
            self._event_trading_day[key] = cached
        return cached

    def _roll_symbol(
        self,
        symbol: str,
        event: RollEvent,
        bar: Bar,
        prev_close: Price | None,
    ) -> None:
        """单条换月事件：校验单合约不变量 → RollPolicy → force_fill 平旧开新。

        执行价全部取自主连 bar 序列自身：平旧 = 执行根前一根 bar 的 close
        （旧合约在主连上的最后价），开新 = 执行根 open（新合约在主连上的首价）。
        数据首根无前一根时平旧价退化为本根 open（basis=0，不臆造价差）。
        """
        old_price = Decimal(prev_close) if prev_close is not None else Decimal(bar.open)
        new_price = Decimal(bar.open)
        positions = [
            position
            for position in self.instance.open_positions()
            if _belongs_to(symbol, position.contract)
        ]
        row = self._roll_event_row(
            symbol,
            event,
            bar.ts,
            old_price,
            new_price,
            positions[0] if positions else None,
        )
        if not positions:
            # 空仓不成交、不计成本（报告仍保留事件行，便于核对 roll_count）。
            row["status"] = "SKIPPED_NO_POSITION"
            self._roll_events.append(row)
            return
        if len(positions) > 1:
            self._reject_roll(
                row,
                "CONTRACT_CONFLICT",
                f"{symbol} 同时存在多个合约持仓 {[p.contract for p in positions]}",
            )
            return
        position = positions[0]
        label = bar.contract or self._last_contract.get(symbol) or position.contract
        if label != position.contract:
            # 未归一数据中途换标签：宁可拒绝该笔，也不产生同品种双合约持仓。
            self._reject_roll(
                row,
                "CONTRACT_CONFLICT",
                f"{symbol} 持仓 {position.contract} 与当前标签 {label} 不一致",
            )
            return
        broker_position = self.broker.positions.get(
            (self.instance.instance_id, position.contract)
        )
        if (
            broker_position is None
            or broker_position.quantity != position.quantity
            or broker_position.direction is not position.direction
        ):
            self._reject_roll(
                row,
                "POSITION_MISMATCH",
                f"{symbol}/{position.contract} 实例与撮合账本持仓不一致",
            )
            return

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
                # 决策用事件里的真实旧/新合约（报告可逐条对齐事件文件）；
                # 成交仍落在归一后的单标签上，避免同品种双合约持仓。
                old_contract=event.old_contract,
                new_contract=event.new_contract,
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
        row["qty"] = str(decision.planned_qty)
        row["close_qty"] = str(decision.close_qty)
        row["open_qty"] = str(decision.open_qty)
        row["reduced_qty"] = str(decision.reduced_qty)
        row["blocked_reasons"] = list(decision.blocked_reasons)
        row["cost_basis_source"] = decision.cost_basis_source
        if decision.manual_required or not decision.executable or decision.close_qty <= ZERO:
            # 数据不合法/归属不一致：只写事件行，不提交半成品计划（INV-ROLL-20）。
            row["status"] = decision.initial_status
            self._roll_events.append(row)
            return

        # B-6：换月前问一次最近一根已收信号 bar 的裁决（持仓校验后、force_fill
        # 前）。同向持有 → 原子换月（零空窗）；平仓/反向/缺失/超时 → 只平旧
        # （CLOSE_ONLY），不开新腿、本轮不再重试，等策略信号重开（INV-B6-3/4）。
        verdict = self._last_verdict.get(symbol)
        lag = (
            self._verdict_seq.get(symbol, 0) - verdict.seq
            if verdict is not None
            else 0
        )
        row["verdict_action"] = verdict.action if verdict is not None else None
        row["verdict_direction"] = (
            verdict.direction.value
            if verdict is not None and verdict.direction is not None
            else None
        )
        row["verdict_ts"] = (
            verdict.ts.isoformat()
            if verdict is not None and verdict.ts is not None
            else None
        )
        close_only = True
        reason = "VERDICT_MISSING"
        if verdict is None:
            pass
        elif lag > ROLL_VERDICT_MAX_LAG:
            reason = "VERDICT_STALE"
        elif verdict.action != "HOLD" or verdict.direction is not position.direction:
            reason = "SIGNAL_EXIT"
        else:
            close_only = False
            reason = ""

        self.broker.cancel_pending(symbol)
        stamp = f"{symbol}-{bar.ts.strftime('%Y%m%d%H%M')}"
        close_orders = [
            self._roll_order(
                order_id=f"ROLL-C-{stamp}-{index}",
                contract=position.contract,
                symbol=symbol,
                direction=position.direction.opposite,
                offset=_ROLL_OFFSET_TO_ORDER[leg.offset],
                quantity=leg.quantity,
                limit_price=old_price,
            )
            for index, leg in enumerate(decision.close_legs)
        ]
        open_orders = [] if close_only else [
            self._roll_order(
                order_id=f"ROLL-O-{stamp}-{index}",
                contract=label,
                symbol=symbol,
                direction=position.direction,
                offset=Offset.OPEN,
                quantity=leg.quantity,
                limit_price=new_price,
            )
            for index, leg in enumerate(decision.open_legs)
            if leg.leg_group == ROLL_LEG_GROUP_STRATEGY
        ]
        for order in close_orders:
            self.broker.force_fill(order, order.quantity, Price(old_price), bar.ts)
        for order in open_orders:
            self.broker.force_fill(order, order.quantity, Price(new_price), bar.ts)

        row["status"] = "EXECUTING"
        if close_only:
            # 未开新腿：事件行 open 侧清零，成交回填完成后 status=CLOSE_ONLY。
            row["open_qty"] = "0"
            row["reason"] = reason
        else:
            row["reason"] = None
        pending = _PendingRoll(
            event=row,
            close_order_ids=[order.order_id for order in close_orders],
            open_order_ids=[order.order_id for order in open_orders],
            close_only=close_only,
        )
        self._pending_rolls.append(pending)
        self._roll_events.append(row)
        self._apply_fills([*close_orders, *open_orders])
        if close_only:
            exec_ts = bar.ts.isoformat()
            detail = (
                f"{symbol} 换月只平旧（{reason}）"
                f" verdict={row['verdict_action']}/{row['verdict_direction']}/"
                f"{row['verdict_ts']}"
            )
            # 平旧腿是真实成交（手续费进 roll_cost），INFO 留痕含裁决快照。
            self._record_risk(
                "ROLL_CLOSE_ONLY", detail, ts=exec_ts, severity="INFO"
            )
            if reason != "SIGNAL_EXIT":
                self._record_risk(
                    "RISK_ROLL_VERDICT_MISSING",
                    f"{symbol} 换月裁决{reason}，fail-closed 只平旧不开新"
                    f"（{detail}）",
                    ts=exec_ts,
                    severity="P1",
                )
        # 换月根就是拼接根：本根 close 已是新合约价位，last_prices 无需改写。
        # 旧仓已在「前一根 close」平掉，不会再被新价 mark 出 12 小时假浮亏。

    def _roll_event_row(
        self,
        symbol: str,
        event: RollEvent,
        exec_ts: datetime | None,
        old_price: Decimal,
        new_price: Decimal,
        position: Position | None,
    ) -> dict[str, object]:
        """事件行（字段与用户策略/实盘 roll_plans 同构，报告可逐条复核）。

        ``old_price/new_price`` 是**实际执行价**（来自 bar 序列）。事件价（09:00）与
        执行价（当日首根 bar，有夜盘即前一日 21:00）天然相差约 12 小时，因此偏差
        只记录（``event_price_diff`` / ``event_price_diff_pct``），不做阈值判定；
        仅当偏差超过 5%（合约或交易日错配的信号）才记 ``price_check="suspicious"``。
        """
        diff_old, diff_new, pct_old, pct_new = self._event_price_diff(
            event, old_price, new_price
        )
        basis = new_price - old_price
        row: dict[str, object] = {
            "symbol": symbol,
            "old_contract": event.old_contract,
            "new_contract": event.new_contract,
            "ts": event.ts.isoformat(),
            "event_ts": event.ts.isoformat(),
            "decision_ts": event.ts.isoformat(),
            "exec_ts": exec_ts.isoformat() if exec_ts is not None else "",
            "exec_bar_ts": exec_ts.isoformat() if exec_ts is not None else "",
            "qty": str(position.quantity) if position is not None else "0",
            "direction": str(position.direction) if position is not None else "",
            "close_qty": "0",
            "open_qty": "0",
            "close_price": None,
            "open_price": None,
            "reduced_qty": "0",
            "cost": "NOT_APPLICABLE",
            "cost_basis_source": None,
            "filled_close_qty": "0",
            "filled_open_qty": "0",
            "trigger_source": "backtest",
            "status": "PENDING",
            "blocked_reasons": [],
            # 平旧=前一根 close，开新=本根 open；basis 只记录，不进 roll_cost，
            # 也不单列进权益（已由真实平/开自然体现在 PnL 里）。
            "old_price": str(old_price),
            "new_price": str(new_price),
            "price_source": "bars",
            "basis": str(basis),
            "gap": str(basis),
            "event_old_price": str(event.old_price),
            "event_new_price": str(event.new_price),
            "event_price_diff": {"old": float(diff_old), "new": float(diff_new)},
            "event_price_diff_pct": {"old": pct_old, "new": pct_new},
            "verified": event.verified,
        }
        if (
            abs(pct_old) > SUSPICIOUS_PRICE_DIFF_PCT
            or abs(pct_new) > SUSPICIOUS_PRICE_DIFF_PCT
        ):
            row["price_check"] = "suspicious"
        return row

    def _event_price_diff(
        self,
        event: RollEvent,
        old_price: Decimal,
        new_price: Decimal,
    ) -> tuple[Decimal, Decimal, float, float]:
        """bar 执行价相对事件价的偏差（仅记录；不阻断、不判 mismatch）。

        事件价是换月交易日 09:00 的日线价，执行价是当日首根 bar 的开盘
        （有夜盘 = 前一日 21:00），两者天然相差约 12 小时，正常偏差可达数十 tick。
        """
        event_old = Decimal(event.old_price)
        event_new = Decimal(event.new_price)
        diff_old = old_price - event_old
        diff_new = new_price - event_new

        def _pct(diff: Decimal, base: Decimal) -> float:
            if base == 0:
                return 0.0
            return round(float(diff / base), 4)

        return diff_old, diff_new, _pct(diff_old, event_old), _pct(diff_new, event_new)

    def _skip_roll(self, symbol: str, event: RollEvent, status: str) -> None:
        """事件所属交易日在行情里没有任何 bar：一次性跳过并留痕（不重试）。"""
        row = self._roll_event_row(
            symbol,
            event,
            None,
            Decimal(event.old_price),
            Decimal(event.new_price),
            None,
        )
        row["status"] = status
        row["price_source"] = "event"
        self._roll_events.append(row)

    def _roll_order(
        self,
        *,
        order_id: str,
        contract: str,
        symbol: str,
        direction: Direction,
        offset: Offset,
        quantity: Quantity,
        limit_price: Decimal,
    ) -> Order:
        return Order(
            order_id=order_id,
            idempotency_key=order_id,
            instance_id=self.instance.instance_id,
            contract=contract,
            symbol=symbol,
            direction=direction,
            offset=offset,
            quantity=quantity,
            price_type=PriceType.LIMIT,
            limit_price=Price(limit_price),
        )

    def _reject_roll(
        self, row: dict[str, object], code: str, detail: str
    ) -> None:
        """拒绝该笔换月并记风险事件；不抛 InvariantViolationError（F5/U3）。"""
        row["status"] = "REJECTED"
        existing = row.get("blocked_reasons")
        reasons = list(existing) if isinstance(existing, list) else []
        reasons.append(code)
        row["blocked_reasons"] = reasons
        self._roll_events.append(row)
        self._record_risk(code, detail, ts=str(row.get("exec_bar_ts") or ""))

    def _record_risk(
        self, code: str, detail: str, *, ts: str = "", severity: str = ""
    ) -> None:
        row: dict[str, object] = {"code": code, "detail": detail, "ts": ts}
        # B-6：新增事件带 severity（P1=裁决缺失 fail-closed / INFO=close-only
        # 留痕）；既有不变量事件保持无 severity 字段，消费方不受影响。
        if severity:
            row["severity"] = severity
        self._risk_events.append(row)

    def _drain_broker_rejections(self) -> None:
        """把撮合层拒单（设计 A-3）转成 risk_events，保证报告可见。

        拒单在 broker 入账前完成，instance 侧本来就不会收到该笔成交；
        这里只做审计回报，绝不再触发任何账本修改。
        """
        for row in self.broker.drain_rejected_fills():
            ts = row.get("ts")
            self._record_risk(
                str(row.get("reason") or "OPPOSITE_POSITION"),
                f"{row.get('symbol')}/{row.get('contract')} 已有反向持仓，"
                f"拒绝 {row.get('direction')} OPEN（order={row.get('order_id')}）",
                ts=ts.isoformat() if isinstance(ts, datetime) else str(ts or ""),
            )

    def _apply_fills(
        self, filled: list[Order], bars_now: dict[str, Bar] | None = None
    ) -> None:
        # INV-6：同一时刻 CLOSE 类必须先于 OPEN 应用（稳定排序，同类保持提交序）。
        # 换月平旧/开新写在同一事件里，券商顺序不可依赖，这里兜底防御。
        for order in sorted(
            filled, key=lambda item: item.offset is Offset.OPEN
        ):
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
                # 同合约反向 OPEN：broker 已按设计 A-3 拒单，这里再兜底一次，
                # 保证直接构造 Engine/绕过归一化也不让 position_for 抛不变量。
                same = self.instance.positions.get(order.contract)
                if (
                    same is not None
                    and not same.is_flat()
                    and same.direction is not order.direction
                ):
                    self._record_risk(
                        "OPPOSITE_POSITION",
                        f"{order.symbol}/{order.contract} 已有反向持仓，"
                        f"拒绝开仓 {order.direction}",
                    )
                    continue
                conflict = [
                    position
                    for position in self.instance.open_positions()
                    if position.contract != order.contract
                    and _belongs_to(order.symbol, position.contract)
                ]
                if conflict:
                    # INV-4：同品种同刻只允许一个合约标签；拒绝入账并记录，
                    # 不让 position_for 抛 InvariantViolationError 冒到任务状态。
                    self._record_risk(
                        "CONTRACT_CONFLICT",
                        f"{order.symbol} 已有持仓 {conflict[0].contract}，"
                        f"拒绝开仓 {order.contract}",
                    )
                    continue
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
                event["exec_ts"] = bar.ts.isoformat()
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
                pending.close_only
                or planned_open <= ZERO
                or open_qty >= planned_open
            ):
                # B-6：CLOSE_ONLY 行级 status——平旧腿是真实成交，不用
                # SKIPPED_*（误导对账），也不记 EXECUTED（未完成完整换月）。
                event["status"] = "CLOSE_ONLY" if pending.close_only else "EXECUTED"
                self._pending_rolls.remove(pending)
            elif close_qty > ZERO or open_qty > ZERO:
                event["status"] = "PARTIAL"
            return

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


def _belongs_to(symbol: str, contract: str) -> bool:
    """contract 是否属于 symbol（含 rb9999 主连标签，大小写不敏感）。"""
    if not symbol or not contract:
        return False
    prefix = symbol.strip().lower()
    value = contract.strip().lower()
    return value.startswith(prefix) and value[len(prefix) :].isdigit()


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
