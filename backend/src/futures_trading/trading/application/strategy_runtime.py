"""StrategyRuntime：用户策略的实盘/仿真运行内核（无 IO）。

职责：
- 加载用户代码 + 参数，维护多品种/多周期历史；
- 用 SDK Context 调用 on_bar，收集交易意图；
- 复用 SignalPipeline（仓位/风控/报单）；
- 支持从 PG 成交投影恢复持仓，恢复模式只允许保护性平仓。

网络/Redis/PG 由 strategy_supervisor 壳负责，本类可单测。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from ...common.instrument_registry import get_instrument
from ...common.types import ZERO, Money, Price, Quantity
from ...strategy_sdk import (
    Bar,
    Context,
    LoadedStrategy,
    PositionView,
    load_strategy,
    position_view,
)
from ..domain.model.instrument import Instrument, is_contract_of
from ..domain.model.order import Offset, Order, PriceType
from ..domain.model.portfolio import Portfolio, PortfolioConstraints
from ..domain.model.position import Fill, Position
from ..domain.model.signal import Direction
from ..domain.model.strategy import InstanceMode, StrategyInstance
from ..domain.service.risk_engine import RiskEngine
from ..infrastructure.backtest.backtest_broker import BacktestBroker
from ..infrastructure.backtest.slippage_model import SlippageModel
from ..infrastructure.messaging.bus_order_port import BusOrderPort
from .projections import trading_day_start
from .roll import RollEvent
from .signal_pipeline import SignalOutcome, SignalPipeline

HISTORY_LIMIT = 5000


@dataclass
class _LocalProtection:
    """回测/影子模式下的本地保护单（不落 PG）。"""

    parent_id: str
    instance_id: str
    contract: str
    symbol: str
    direction: Direction
    quantity: Decimal
    kind: str
    trigger: Decimal | None
    trailing_mode: str = "NONE"
    trail_distance: Decimal | None = None
    trail_reference: Decimal | None = None


class StrategyRuntimeError(Exception):
    """策略运行异常（supervisor 记录并进入恢复/重试）。"""


def _minutes(interval: str) -> int:
    if interval == "day":
        return 1440
    if interval.endswith("h"):
        return int(interval[:-1]) * 60
    return int(interval.removesuffix("m"))


def _interval_name(minutes: int) -> str:
    if minutes == 1440:
        return "day"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


class StrategyRuntime:
    """单实例策略运行内核。"""

    def __init__(
        self,
        *,
        instance_id: str,
        strategy_code: str,
        params: Mapping[str, Any],
        subscriptions: Iterable[Mapping[str, str]],
        mode: str,
        capital_slice: Decimal,
        slice_peak: Decimal,
        daily_pnl: Decimal = ZERO,
        state: Mapping[str, Any] | None = None,
        recovering: bool = False,
        risk_per_trade_pct: Decimal = Decimal("0.01"),
        stop_multiplier: Decimal = Decimal("2"),
        execution_interval_minutes: int | None = None,
        order_price_type: PriceType = PriceType.LIMIT,
    ) -> None:
        self.instance_id = instance_id
        self.loaded: LoadedStrategy = load_strategy(strategy_code)
        self.strategy = self.loaded.strategy
        self.params = dict(params)
        self.mode = InstanceMode(mode.upper())
        self.subscriptions: dict[tuple[str, int], str] = {}
        for item in subscriptions:
            symbol = str(item.get("symbol", ""))
            interval = str(item.get("interval", ""))
            if not symbol or not interval:
                raise StrategyRuntimeError("订阅必须包含 symbol/interval")
            self.subscriptions[(symbol, _minutes(interval))] = interval
        if not self.subscriptions:
            raise StrategyRuntimeError("策略实例没有订阅")

        symbols = list(dict.fromkeys(symbol for symbol, _ in self.subscriptions))
        self.instruments: dict[str, Instrument] = {}
        for symbol in symbols:
            self.instruments[symbol] = get_instrument(symbol)

        capital = Money(Decimal(capital_slice))
        peak = Money(max(Decimal(slice_peak), Decimal(capital_slice)))
        self.instance = StrategyInstance(
            instance_id=instance_id,
            strategy_id=self.loaded.class_name,
            param_version=1,
            mode=self.mode,
            capital_slice=capital,
            slice_peak=peak,
            daily_pnl=Money(Decimal(daily_pnl)),
        )
        self.portfolio = Portfolio(
            equity=Money(Decimal(capital_slice) + Decimal(daily_pnl)),
            peak_equity=peak,
            constraints=PortfolioConstraints(),
        )
        self.portfolio.register(self.instance)

        self.external_fills = self.mode is not InstanceMode.SHADOW
        self.broker: BacktestBroker | None = None
        if self.external_fills:
            self.order_port: BusOrderPort | BacktestBroker = BusOrderPort()
        else:
            self.broker = BacktestBroker(
                initial_capital=capital,
                slippage=SlippageModel(),
                instruments=self.instruments,
            )
            self.order_port = self.broker
        self.pipeline = SignalPipeline(RiskEngine(), self.order_port, self.instruments)

        self.bars: dict[tuple[str, int], list[Bar]] = {
            key: [] for key in self.subscriptions
        }
        self.state: dict[str, Any] = dict(state or {})
        self.recovering = recovering
        self._trading_day = trading_day_start(datetime.now(UTC))
        self.last_bar_ts: datetime | None = None
        self.logs: list[tuple[str, str, datetime]] = []
        self._protections: list[_LocalProtection] = []
        # P1-2：SIM/LIVE 成交按柜台 trade_id 幂等，重复回报不重复加仓/计盈亏。
        # 有界（5000 条）防常驻进程内存无限增长。
        self._seen_trade_ids: set[str] = set()
        self._trade_id_queue: deque[str] = deque(maxlen=5000)
        self._last_prices: dict[str, Price] = {}
        self._contract_symbols: dict[str, str] = {}
        self.risk_per_trade_pct = Decimal(risk_per_trade_pct)
        self.stop_multiplier = Decimal(stop_multiplier)
        # 仅回测多周期引擎使用：信号周期之外，用独立执行周期撮合。
        self.execution_interval_minutes = execution_interval_minutes
        self.order_price_type = order_price_type

    # ---- 恢复/启动 ----

    def restore_positions(self, positions: Iterable[Mapping[str, Any]]) -> None:
        """从 PG 成交投影恢复持仓（不重复产生历史成交）。"""
        for row in positions:
            symbol = str(row.get("symbol", ""))
            contract = str(row.get("contract", ""))
            direction = Direction(str(row.get("direction", "LONG")))
            quantity = Decimal(str(row.get("quantity", "0")))
            avg_price = Decimal(str(row.get("avg_price", "0") or 0))
            if quantity <= 0 or avg_price <= 0 or not contract:
                continue
            instrument = self.instruments.get(symbol)
            if instrument is None:
                self.log(f"恢复持仓跳过未注册品种 {symbol}", "WARNING")
                continue
            position = Position(
                instance_id=self.instance_id,
                contract=contract,
                direction=direction,
                multiplier=instrument.multiplier,
            )
            position.add(Fill(Quantity(quantity), Price(avg_price)))
            today = Decimal(str(row.get("today_quantity", "0") or 0))
            position.today_quantity = Quantity(min(max(today, ZERO), quantity))
            self.instance.positions[contract] = position
            self._contract_symbols[contract] = symbol
            # 恢复后让 SignalPipeline 的回退合约与真实持仓一致；否则实时
            # 主连 payload 的 KQ/RBL8 被替换成 rb9999 后无法平掉 rb2510。
            self.instruments[symbol] = get_instrument(symbol, contract=contract)
            self.pipeline._instruments[symbol] = self.instruments[symbol]  # noqa: SLF001
            self.log(f"恢复持仓 {contract} {direction.value} {quantity} @ {avg_price}")

    def preload(self, bars_by_key: Mapping[tuple[str, int], Iterable[Bar]]) -> None:
        for key, bars in bars_by_key.items():
            if key not in self.subscriptions:
                continue
            self.bars[key] = list(bars)[-HISTORY_LIMIT:]
            if self.bars[key]:
                last = self.bars[key][-1]
                self._last_prices[last.symbol] = last.close
                if last.contract:
                    self._last_prices[last.contract] = last.close
                    if is_contract_of(last.symbol, last.contract):
                        self._contract_symbols[last.contract] = last.symbol

    def start(self) -> None:
        """调用 on_start；恢复模式标记贯穿到首次 live bar。"""
        ctx = self._context(self._start_bar())
        try:
            self.strategy.on_start(ctx)
        except Exception as exc:  # noqa: BLE001 - 用户代码异常
            raise StrategyRuntimeError(f"on_start 异常：{type(exc).__name__}: {exc}") from exc

    def recover(self) -> list[SignalOutcome]:
        """恢复模式：用最后一根已收盘 bar 允许策略发出保护性平仓。

        buy/sell 在 SDK Context 中被抑制，close 允许；历史 bar 不会重复
        作为正常信号回放。
        """
        self.recovering = True
        self.start()
        outcomes: list[SignalOutcome] = []
        last_bar = self._last_bar()
        if last_bar is not None:
            outcomes = self._call_strategy(last_bar)
        self.recovering = False
        return outcomes

    def stop(self) -> None:
        ctx = self._context(self._start_bar())
        try:
            self.strategy.on_stop(ctx)
        except Exception as exc:  # noqa: BLE001
            self.log(f"on_stop 异常：{type(exc).__name__}: {exc}", "ERROR")

    # ---- 事件 ----

    def _maybe_roll_trading_day(self, ts: datetime) -> None:
        """SIM/LIVE 跨 21:00 交易日边界：今仓转昨仓、日盈亏归零。"""
        if not self.external_fills:
            return
        moment = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
        day = trading_day_start(moment)
        if day <= self._trading_day:
            return
        for position in self.instance.positions.values():
            position.roll_new_year()
        self.instance.daily_pnl = Money(ZERO)
        self.portfolio.equity = Money(Decimal(self.instance.capital_slice))
        self._trading_day = day
        self.log(f"交易日切换 {day.date()}：今仓转昨仓，daily_pnl 归零", "INFO")

    def on_bar(self, bar: Bar) -> list[SignalOutcome]:
        key = (bar.symbol, bar.interval_minutes)
        if key not in self.subscriptions:
            return []
        bar = self._normalize_contract(bar)
        self._maybe_roll_trading_day(bar.ts)
        self._append(bar)
        outcomes = self._call_strategy(bar)
        if not self.external_fills and self.broker is not None:
            filled = self.broker.on_bar(bar)
            self._apply_fills(filled)
            self.portfolio.equity = self.broker.equity(self._last_prices)
            self.portfolio.update_peak()
            self._process_protections(bar)
        self.last_bar_ts = bar.ts
        return outcomes

    def on_signal_bar(self, bar: Bar) -> list[SignalOutcome]:
        """回测多周期：信号 bar 收盘 → 只产意图/报单，不立刻撮合。"""
        key = (bar.symbol, bar.interval_minutes)
        if key not in self.subscriptions:
            return []
        bar = self._normalize_contract(bar)
        self._maybe_roll_trading_day(bar.ts)
        self._append(bar)
        outcomes = self._call_strategy(bar)
        self.last_bar_ts = bar.ts
        return outcomes

    def roll_position(self, event: RollEvent) -> int:
        """按换月事件平旧开新（仅 SHADOW/BacktestBroker）。

        event: RollEvent（避免 application 反向依赖 roll 类型时用鸭子类型）。
        返回处理的持仓数量。
        """
        if self.broker is None or self.external_fills:
            return 0
        symbol = event.symbol
        old_contract = event.old_contract
        new_contract = event.new_contract
        old_price = Price(event.old_price)
        new_price = Price(event.new_price)
        ts = event.ts
        handled = 0
        self.broker.cancel_pending(symbol)
        for position in list(self.instance.open_positions()):
            if position.contract != old_contract or not position.contract.startswith(symbol):
                continue
            qty = position.quantity
            stamp = f"{symbol}-{ts.strftime('%Y%m%d%H%M')}"
            close_order = Order(
                order_id=f"ROLL-C-{stamp}",
                idempotency_key=f"roll-close:{stamp}",
                instance_id=self.instance_id,
                contract=old_contract,
                symbol=symbol,
                direction=position.direction.opposite,
                offset=Offset.CLOSE,
                quantity=qty,
                price_type=PriceType.LIMIT,
                limit_price=old_price,
            )
            open_order = Order(
                order_id=f"ROLL-O-{stamp}",
                idempotency_key=f"roll-open:{stamp}",
                instance_id=self.instance_id,
                contract=new_contract,
                symbol=symbol,
                direction=position.direction,
                offset=Offset.OPEN,
                quantity=qty,
                price_type=PriceType.LIMIT,
                limit_price=new_price,
            )
            self.broker.force_fill(close_order, qty, old_price, ts)
            self.broker.force_fill(open_order, qty, new_price, ts)
            self._apply_fills([close_order, open_order])
            self._contract_symbols[new_contract] = symbol
            self.instruments[symbol] = get_instrument(symbol, contract=new_contract)
            self.pipeline._instruments[symbol] = self.instruments[symbol]  # noqa: SLF001
            self.log(
                f"换月 {old_contract}->{new_contract} qty={qty} "
                f"old={old_price} new={new_price} gap={new_price - old_price}",
                "WARNING",
                ts,
            )
            handled += 1
        self.portfolio.equity = self.broker.equity(self._last_prices)
        self.portfolio.update_peak()
        return handled

    def on_execution_bar(self, bar: Bar) -> None:
        """回测多周期：执行 bar 收盘 → 先撮合上一事件挂单，再记账。"""
        bar = self._normalize_contract(bar)
        self._append(bar)
        if not self.external_fills and self.broker is not None:
            filled = self.broker.on_bar(bar)
            self._apply_fills(filled)
            self.portfolio.equity = self.broker.equity(self._last_prices)
            self.portfolio.update_peak()
            self._process_protections(bar)
        self.last_bar_ts = bar.ts

    def apply_fill(self, order: Any) -> None:
        """SIM/LIVE：trade.fill 回报应用到本地持仓。"""
        self._apply_fills([order])

    def drain_orders(self) -> list[Any]:
        if isinstance(self.order_port, BusOrderPort):
            return self.order_port.drain()
        return []

    def pop_logs(self) -> list[tuple[str, str, datetime]]:
        logs = self.logs
        self.logs = []
        return logs

    # ---- Context API ----

    def history(self, symbol: str, minutes: int, n: int) -> list[Bar]:
        bars = self.bars.get((symbol, minutes), [])
        return bars[-n:] if n > 0 else list(bars)

    def position(self, symbol: str) -> PositionView | None:
        candidates = [
            position
            for position in self.instance.open_positions()
            if self._symbol_of(position.contract) == symbol
        ]
        if not candidates:
            return None
        if len(candidates) == 1:
            return position_view(candidates[0], symbol)
        quantity = sum((Decimal(p.quantity) for p in candidates), ZERO)
        if quantity <= 0:
            return None
        avg = (
            sum((Decimal(p.avg_price or 0) * Decimal(p.quantity) for p in candidates), ZERO)
            / quantity
        )
        direction = Direction.LONG if candidates[0].direction is Direction.LONG else Direction.SHORT
        return PositionView(
            symbol=symbol,
            contract=candidates[0].contract,
            direction=direction,
            quantity=quantity,
            avg_price=avg,
        )

    def positions(self) -> list[PositionView]:
        return [
            position_view(position, self._symbol_of(position.contract))
            for position in self.instance.open_positions()
        ]

    @property
    def equity(self) -> Decimal:
        if self.broker is not None:
            return Decimal(self.broker.equity(self._last_prices))
        return Decimal(self.portfolio.equity)

    @property
    def available_margin(self) -> Decimal:
        return self.equity

    def log(self, message: str, level: str = "INFO", ts: datetime | None = None) -> None:
        self.logs.append((level.upper(), message, ts or datetime.now()))

    def save_state(self, state: Mapping[str, Any]) -> None:
        self.state = dict(state)

    # ---- 内部 ----

    def _call_strategy(self, bar: Bar) -> list[SignalOutcome]:
        ctx = self._context(bar)
        try:
            self.strategy.on_bar(ctx, bar)
        except Exception as exc:  # noqa: BLE001
            raise StrategyRuntimeError(f"on_bar 异常：{type(exc).__name__}: {exc}") from exc
        outcomes: list[SignalOutcome] = []
        for signal in ctx.signals:
            atr = self._atr(signal.symbol, bar.interval_minutes)
            outcome = self.pipeline.process(
                signal,
                self.portfolio,
                {bar.symbol: bar},
                risk_per_trade_pct=self.risk_per_trade_pct,
                stop_multiplier=self.stop_multiplier,
                atr=atr,
                price_type=self.order_price_type,
            )
            outcomes.append(outcome)
        return outcomes

    def _atr(self, symbol: str, minutes: int) -> Decimal:
        bars = self.bars.get((symbol, minutes), [])
        if len(bars) < 2:
            return Decimal("1")
        window = bars[-20:]
        ranges = [
            max(
                Decimal(bar.high) - Decimal(bar.low),
                abs(Decimal(bar.high) - Decimal(bar.close)),
                abs(Decimal(bar.low) - Decimal(bar.close)),
            )
            for bar in window
        ]
        atr = sum(ranges, ZERO) / Decimal(len(ranges))
        return atr if atr > ZERO else Decimal("1")

    def _context(self, bar: Bar) -> Context:
        return Context(
            runtime=self,
            bar=bar,
            params=self.params,
            state=self.state,
            recovering=self.recovering,
            now=bar.ts + timedelta(minutes=bar.interval_minutes),
        )

    def _start_bar(self) -> Bar:
        last = self._last_bar()
        if last is not None:
            return last
        key = next(iter(self.subscriptions))
        minutes = key[1]
        return Bar(
            symbol=key[0],
            interval_minutes=minutes,
            ts=datetime.now(),
            open=Price(ZERO),
            high=Price(ZERO),
            low=Price(ZERO),
            close=Price(ZERO),
            volume=Quantity(ZERO),
        )

    def _last_bar(self) -> Bar | None:
        for bars in self.bars.values():
            if bars:
                return bars[-1]
        return None

    def _append(self, bar: Bar) -> None:
        key = (bar.symbol, bar.interval_minutes)
        bars = self.bars.setdefault(key, [])
        if bars and bars[-1].ts == bar.ts:
            bars[-1] = bar
        else:
            bars.append(bar)
        if len(bars) > HISTORY_LIMIT:
            del bars[:-HISTORY_LIMIT]
        self._last_prices[bar.symbol] = bar.close
        if bar.contract:
            self._last_prices[bar.contract] = bar.close
            if is_contract_of(bar.symbol, bar.contract):
                self._contract_symbols[bar.contract] = bar.symbol

    def _normalize_contract(self, bar: Bar) -> Bar:
        """实时主连 payload 的 contract 不是可下单合约时，换成当前主力。

        tq_stream 优先发 underlying_symbol；旧数据/异常时用本地主力映射，
        查不到则保留 9999 占位（仍比 KQ/RBL8 这类连续序列安全）。
        """
        if is_contract_of(bar.symbol, bar.contract):
            return bar
        instrument = self.instruments.get(bar.symbol)
        if instrument is not None:
            contract = instrument.contract
        else:
            # 延迟导入：main_contract_service 依赖 pandas；沙箱 worker 的
            # 常规路径只需要静态品种元数据，避免为极少数兜底场景常驻
            # OpenBLAS/pandas 内存。
            from .main_contract_service import resolve as resolve_main_contract

            contract = resolve_main_contract(bar.symbol)
        return replace(bar, contract=contract) if contract else bar

    def _symbol_of(self, contract: str) -> str:
        known = self._contract_symbols.get(contract)
        if known:
            return known
        return "".join(ch for ch in contract if not ch.isdigit())

    def _remember_trade_id(self, trade_id: str) -> None:
        if trade_id in self._seen_trade_ids:
            return
        if self._trade_id_queue.maxlen and len(self._trade_id_queue) >= self._trade_id_queue.maxlen:
            oldest = self._trade_id_queue[0]
            self._seen_trade_ids.discard(oldest)
        self._trade_id_queue.append(trade_id)
        self._seen_trade_ids.add(trade_id)

    def _apply_fills(self, filled: list[Any]) -> None:
        for order in filled:
            trade_id = str(getattr(order, "trade_id", "") or "").strip()
            if trade_id and trade_id in self._seen_trade_ids:
                self.log(f"重复成交回报已忽略 trade_id={trade_id}", "WARNING")
                continue
            if getattr(order, "avg_fill_price", None) is None:
                continue
            contract = str(getattr(order, "contract", ""))
            symbol = str(getattr(order, "symbol", "")) or self._symbol_of(contract)
            instrument = self.instruments.get(symbol)
            if instrument is None:
                self.log(f"成交无法匹配品种 {contract}", "WARNING")
                continue
            fill = Fill(
                quantity=Quantity(Decimal(str(order.filled_quantity))),
                price=Price(Decimal(str(order.avg_fill_price))),
            )
            self._contract_symbols[contract] = symbol
            if order.offset is Offset.OPEN:
                position = self.instance.position_for(contract, order.direction, instrument.multiplier)
                position.add(fill)
            else:
                existing = self.instance.positions.get(contract)
                if existing is None or existing.is_flat():
                    self.log(f"平仓找不到持仓 {contract}", "WARNING")
                    continue
                # W2-03：平今成交必须扣今仓桶，否则本地今昨仓与柜台相反。
                # 本地今仓不足（恢复/日切偏差）时退化为只扣总量，避免异常
                # 杀死成交回报消费；今昨桶差异留给对账暴露。
                close_today = order.offset is Offset.CLOSE_TODAY
                if close_today and Decimal(existing.today_quantity) < Decimal(fill.quantity):
                    self.log(
                        f"平今成交超过本地今仓 {contract} "
                        f"fill={fill.quantity} today={existing.today_quantity}，"
                        "按总量扣减（今昨桶待对账修复）",
                        "WARNING",
                    )
                    close_today = False
                realized = existing.reduce(fill, close_today=close_today)
                self.instance.daily_pnl = Money(Decimal(self.instance.daily_pnl) + Decimal(realized))
                if existing.is_flat():
                    self.instance.close_position(contract)
            self.portfolio.equity = Money(
                Decimal(self.instance.capital_slice) + Decimal(self.instance.daily_pnl)
            )
            if trade_id:
                self._remember_trade_id(trade_id)
            self._protect_from_fill(order)

    def _protect_from_fill(self, order: Any) -> None:
        if self.external_fills:
            return
        if order.offset is not Offset.OPEN:
            parent = getattr(order, "order_id", "")
            self._protections = [
                p for p in self._protections if p.parent_id != parent
            ]
            return
        stop = getattr(order, "stop_loss_price", None)
        take = getattr(order, "take_profit_price", None)
        if stop is None and take is None:
            return
        parent = str(getattr(order, "order_id", ""))
        direction = order.direction
        contract = str(order.contract)
        symbol = str(order.symbol)
        qty = Decimal(str(order.filled_quantity))
        for kind, price in (("STOP_LOSS", stop), ("TAKE_PROFIT", take)):
            if price is None:
                continue
            self._protections.append(
                _LocalProtection(
                    parent_id=parent,
                    instance_id=self.instance_id,
                    contract=contract,
                    symbol=symbol,
                    direction=direction,
                    quantity=qty,
                    kind=kind,
                    trigger=Decimal(str(price)),
                    trailing_mode=str(getattr(order, "trailing_mode", "NONE")),
                    trail_distance=getattr(order, "trail_distance", None),
                )
            )

    def _process_protections(self, bar: Bar) -> None:
        if self.broker is None or self.external_fills:
            return
        for protection in list(self._protections):
            if protection not in self._protections:
                continue
            if protection.contract != bar.contract and protection.symbol != bar.symbol:
                continue
            is_long = protection.direction is Direction.LONG
            trigger = protection.trigger
            price: Decimal | None = None
            if protection.kind == "STOP_LOSS" and trigger is not None:
                if is_long and Decimal(bar.low) <= trigger:
                    price = min(Decimal(bar.open), trigger)
                elif not is_long and Decimal(bar.high) >= trigger:
                    price = max(Decimal(bar.open), trigger)
            elif protection.kind == "TAKE_PROFIT" and trigger is not None:
                if is_long and Decimal(bar.high) >= trigger:
                    price = max(Decimal(bar.open), trigger)
                elif not is_long and Decimal(bar.low) <= trigger:
                    price = min(Decimal(bar.open), trigger)
            if price is not None:
                self._close_from_protection(protection, price, bar)
                continue
            if protection.trailing_mode not in {"NONE", "TICKS", "PERCENT"} or protection.trail_distance is None:
                continue
            if is_long:
                reference = max(protection.trail_reference or Decimal(bar.high), Decimal(bar.high))
                distance = (
                    protection.trail_distance * self.instruments[bar.symbol].tick_size
                    if protection.trailing_mode == "TICKS"
                    else reference * protection.trail_distance / Decimal("100")
                )
                protection.trigger = max(protection.trigger or reference, reference - distance)
                protection.trail_reference = reference
            else:
                reference = min(protection.trail_reference or Decimal(bar.low), Decimal(bar.low))
                distance = (
                    protection.trail_distance * self.instruments[bar.symbol].tick_size
                    if protection.trailing_mode == "TICKS"
                    else reference * protection.trail_distance / Decimal("100")
                )
                protection.trigger = min(protection.trigger or reference, reference + distance)
                protection.trail_reference = reference

    def _close_from_protection(
        self, protection: _LocalProtection, price: Decimal, bar: Bar
    ) -> None:
        assert self.broker is not None
        order = Order(
            order_id=f"PROT-{protection.parent_id}-{protection.kind}",
            idempotency_key=f"protect:{protection.parent_id}:{protection.kind}",
            instance_id=self.instance_id,
            contract=protection.contract,
            symbol=protection.symbol,
            direction=protection.direction.opposite,
            offset=Offset.CLOSE,
            quantity=Quantity(protection.quantity),
            price_type=PriceType.MARKET,
        )
        self.broker.force_fill(order, Quantity(protection.quantity), Price(price), bar.ts)
        self._apply_fills([order])
        self._protections = [
            p for p in self._protections if p.parent_id != protection.parent_id
        ]
        self.log(
            f"回测保护单触发 {protection.kind} {protection.contract} "
            f"qty={protection.quantity} price={price}",
            "WARNING",
            bar.ts,
        )


__all__ = ["HISTORY_LIMIT", "StrategyRuntime", "StrategyRuntimeError", "_interval_name", "_minutes"]
