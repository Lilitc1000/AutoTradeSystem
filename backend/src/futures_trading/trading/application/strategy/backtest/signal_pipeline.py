"""SignalPipeline：信号 → 组合预检 → 仓位计算 → 风控终检 → 报单。

这是设计文档 4.1 的完整链路，抽成用例层后**回测与实盘共用**：
- 回测：BacktestEngine 调用，order_port = BacktestBroker
- 实盘（M2）：strategy_core 调用，order_port = CTPAdapter

每一步拒绝都记录原因（设计文档 P5：可观测即默认）。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from futures_trading.common.instrument import SHFE_LIKE_EXCHANGES, Instrument, is_contract_of
from futures_trading.common.order_contract import Offset, PriceType

from .....common.contract_key import contract_key
from .....common.market_data_dto import Bar
from .....common.order_dto import OrderCommand
from .....common.types import ZERO, Money, Price, Quantity
from ....domain.model.portfolio import Portfolio
from ....domain.model.signal import Signal
from ....domain.ports import OrderPort
from ....domain.service.position_sizer import SizingConstraints, SizingInput, calculate
from ....domain.service.risk_engine import RiskEngine, RiskSnapshot


@dataclass(frozen=True)
class SignalOutcome:
    """信号处理的最终结果（无论成败都落库）。"""

    signal: Signal
    status: str  # EXECUTED / REJECTED / IGNORED / SIZED_OUT
    reason: str | None = None
    lots: int = 0
    binding_layer: str | None = None
    order_id: str | None = None
    # PENDING 执行时标记 sizing ATR 来源：SNAPSHOT（信号时点 ATR14）/
    # EXECUTION（快照不可得，用执行时 ATR）；普通信号为空。
    atr_source: str | None = None


class SignalPipeline:
    """信号处理管线（无状态，全部上下文显式传入）。"""

    def __init__(
        self,
        risk_engine: RiskEngine,
        order_port: OrderPort,
        instruments: dict[str, Instrument],
    ) -> None:
        self._risk = risk_engine
        self._orders = order_port
        self._instruments = instruments

    def register_instrument(self, symbol: str, instrument: Instrument) -> None:
        """注册/替换品种元数据（与构造时传入的 dict 共用同一对象）。

        ``StrategyRuntime`` 换月后要把 pipeline 的品种合约指向新主力，必须与
        runtime 的 ``instruments`` 共用同一 ``Instrument`` 实例，否则信号回退
        合约与真实持仓分叉。
        """
        self._instruments[symbol] = instrument

    def process(
        self,
        signal: Signal,
        portfolio: Portfolio,
        bars: dict[str, Bar],
        *,
        risk_per_trade_pct: Decimal,
        stop_multiplier: Decimal,
        atr: Decimal,
        price_type: PriceType = PriceType.LIMIT,
        price: Decimal | None = None,
        signal_id: str | None = None,
    ) -> SignalOutcome:
        """处理一条信号；返回可落库的结果。

        price_type 默认 LIMIT（实盘 CTP/SHFE 不支持市价单）；回测引擎传
        MARKET，让“信号后的下一根 bar 开盘价”成为成交价。

        ``price`` 供 PENDING 执行显式传入下一根 final bar 的 ``open``（F-82
        A1-6b / C-7）；为空时回退 ``bar.close``（现有信号路径不变）。
        ``signal_id`` 为 PENDING 执行时的原始信号 ID 覆盖（重建 Signal 的
        ts/reason 可能失真，出口幂等键必须复用原值）。
        """
        instrument = self._instruments.get(signal.symbol)
        if instrument is None:
            return SignalOutcome(signal, "IGNORED", f"品种 {signal.symbol} 未注册")

        bar = bars.get(signal.symbol)
        if bar is None:
            return SignalOutcome(signal, "IGNORED", "当前时刻无该品种行情")

        price = Decimal(bar.close) if price is None else Decimal(price)
        # 合约取值：优先 bar 自带的来源合约（回测的主力连续序列每段对应当时真实的
        # 主力合约——回测必须用"当时"的合约，不能用"当前"主力，否则历史错位）；
        # 无来源合约时（实时/min1）用 Instrument.contract。
        # MainContractService（品种→当前主力）只服务**实盘下单**链路。
        #
        # 合约在此**一次性**归一为内部身份键（strip+小写）再做身份比较：
        # bar 无来源合约（实时/min1）时回退 registry 形式 ``TA505``，若不归一，
        # ``net_direction`` 的键与持仓键 ``ta505`` 对不上 → 净敞口被算成 0，
        # 反向信号会重复开仓、平仓又统计不到可平手数（静默丢单）。
        contract = contract_key(getattr(bar, "contract", "") or instrument.contract)
        if not is_contract_of(signal.symbol, contract):
            contract = contract_key(instrument.contract)

        # ---- 组合预检（P3：策略只产意图，组合裁决）----
        net = portfolio.net_direction(signal.symbol, {contract: Price(price)})
        if net is signal.direction:
            return SignalOutcome(signal, "IGNORED", "组合已持有同向净敞口")
        if net is not None:
            # 组合持有反向净敞口：先平仓（本管线只发平仓指令）
            return self._emit_close(
                signal,
                instrument,
                portfolio,
                contract=contract,
                price_type=price_type,
                price=price,
                signal_id=signal_id,
            )

        # ---- 仓位计算（四层取小；显式固定手数则跳过 ATR 风险预算）----
        instance = portfolio.instances.get(signal.instance_id)
        if instance is None:
            return SignalOutcome(signal, "IGNORED", f"实例 {signal.instance_id} 未注册")
        lots: int
        binding_layer: str | None
        if signal.lots is not None:
            if signal.lots <= 0:
                return SignalOutcome(signal, "SIZED_OUT", "固定手数必须为正整数", binding_layer="FIXED")
            # 与实盘 FIXED 对齐：策略显式 lots 优先，不按 ATR/风险预算重算。
            # 固定手数模式不套用 ATR 四层取小的 exposure/margin 上限（PDF
            # 资金管理由保证金/仓位数约束）；风控终检仍会执行。
            lots = signal.lots
            binding_layer = "FIXED"
        else:
            current_exposure = portfolio.instrument_exposure(signal.symbol, {contract: Price(price)})
            exposure_cap = Decimal(portfolio.equity) * Decimal(portfolio.constraints.instrument_exposure_cap_pct)
            slice_remaining = Decimal(instance.capital_slice) + Decimal(instance.daily_pnl)
            sizing = calculate(
                SizingInput(
                    capital=instance.capital_slice,
                    risk_per_trade_pct=risk_per_trade_pct,
                    atr=Price(atr),
                    stop_multiplier=stop_multiplier,
                    multiplier=instrument.multiplier,
                    tick_size=instrument.tick_size,
                    price=Price(price),
                    margin_rate=instrument.margin_rate,
                    constraints=SizingConstraints(
                        instrument_exposure_cap=Money(exposure_cap),
                        current_instrument_exposure=current_exposure,
                        available_margin=Money(Decimal("1e12")),  # 回测简化：保证金由 L2/L4 约束代管
                        margin_usage_cap_pct=Decimal("1"),
                        strategy_slice_remaining=Money(max(slice_remaining, ZERO)),
                        min_lots=1,
                    ),
                )
            )
            if sizing.lots == 0:
                return SignalOutcome(signal, "SIZED_OUT", "四层约束不足最小手数", binding_layer=None)
            lots = sizing.lots
            binding_layer = sizing.binding_layer

        # ---- 风控终检（硬规则）----
        decision = self._risk.check(
            RiskSnapshot(
                equity=portfolio.equity,
                peak_equity=portfolio.peak_equity,
                slice_equity=instance.capital_slice,
                slice_peak=instance.slice_peak,
                daily_pnl=instance.daily_pnl,
                instruments_reconciled=True,
                market_data_fresh=True,
                api_healthy=True,
                margin_sufficient=True,
                order_has_stop_loss=True,  # 策略内置 ATR 止损（M2 由 trade_gateway 落条件单）
            ),
            is_open=True,
        )
        if not decision.allowed:
            return SignalOutcome(signal, "REJECTED", f"{decision.rule}: {decision.reason}")

        # ---- 报单 ----
        command = OrderCommand(
            instance_id=signal.instance_id,
            contract=contract,
            symbol=signal.symbol,
            direction=signal.direction,
            offset=Offset.OPEN,
            quantity=Quantity(Decimal(lots)),
            price_type=price_type,
            # SHFE 不支持市价单（错误码 79）——实盘默认 LIMIT @ 信号 bar 收盘价；
            # 回测传 MARKET，由 broker 在下一根 bar 开盘价 + 滑点成交。
            limit_price=Price(price) if price_type is PriceType.LIMIT else None,
            signal_id=signal_id or signal.signal_id,
            stop_loss_price=Price(signal.stop_loss) if signal.stop_loss is not None else None,
            take_profit_price=Price(signal.take_profit) if signal.take_profit is not None else None,
            trailing_mode=signal.trailing_mode,
            trail_distance=signal.trail_distance,
        )
        order = self._orders.submit(command)
        return SignalOutcome(
            signal,
            "EXECUTED",
            lots=lots,
            binding_layer=binding_layer,
            order_id=order.order_id,
        )

    def _emit_close(
        self,
        signal: Signal,
        instrument: Instrument,
        portfolio: Portfolio,
        *,
        contract: str,
        price_type: PriceType,
        price: Decimal,
        signal_id: str | None,
    ) -> SignalOutcome:
        """平掉组合中该品种的反向净敞口。

        SHFE 特殊：按持仓**今昨构成拆分**报单（平今 '3' + 平昨 '1'）——
        只用 '1' 平今仓会被柜台以"持仓不足"拒单。非 SHFE 品种用通用
        Offset.CLOSE。价格：LIMIT @ bar 收盘价（实盘），回测 MARKET 由
        broker 在下一根 bar 开盘价成交。
        """
        is_shfe = instrument.exchange in SHFE_LIKE_EXCHANGES
        today_lots = Decimal("0")
        yesterday_lots = Decimal("0")
        for instance in portfolio.instances.values():
            for position in instance.open_positions():
                # 必须用当前 bar 的真实合约匹配；instrument.contract 是注册表
                # 的虚拟主力（rb9999），在回测里永远匹配不到 rb2510。
                # 两侧都走身份键：registry 形式（TA505）与持仓桶（ta505）只有
                # 归一后才会相等，否则「无可平持仓」会静默丢掉平仓单。
                if contract_key(position.contract) == contract_key(contract):
                    today_lots += position.today_quantity
                    yesterday_lots += position.yesterday_quantity
        total_lots = today_lots + yesterday_lots
        if total_lots == ZERO:
            return SignalOutcome(signal, "IGNORED", "无可平持仓")
        target_lots = total_lots
        if signal.close_lots is not None:
            close_lots = signal.close_lots
            if close_lots <= 0:
                return SignalOutcome(signal, "REJECTED", "部分平仓手数必须为正整数")
            target_lots = Decimal(close_lots)
            if target_lots > total_lots:
                return SignalOutcome(
                    signal,
                    "REJECTED",
                    f"部分平仓手数 {close_lots} 超过可平持仓 {total_lots}",
                )
        close_price = Price(price) if price_type is PriceType.LIMIT else None
        order_ids: list[str] = []
        plans: list[tuple[Offset, Decimal]] = []
        closed_today = Decimal("0")
        closed_yesterday = Decimal("0")
        if is_shfe:
            # SHFE 混合今昨：全平与部分平仓一律先平昨再平今，与实盘
            # split_close_plans_for_intent / 人工平仓 / 换月口径一致。
            closed_yesterday = min(target_lots, yesterday_lots)
            closed_today = target_lots - closed_yesterday
            if closed_yesterday > ZERO:
                plans.append((Offset.CLOSE_YESTERDAY, closed_yesterday))
            if closed_today > ZERO:
                plans.append((Offset.CLOSE_TODAY, closed_today))
        else:
            plans.append((Offset.CLOSE, target_lots))
        for offset, lots in plans:
            command = OrderCommand(
                instance_id=signal.instance_id,
                contract=contract,
                symbol=signal.symbol,
                direction=signal.direction,  # 平仓方向与信号一致（与持仓相反）
                offset=offset,
                quantity=Quantity(lots),
                price_type=price_type,
                limit_price=close_price,
                signal_id=signal_id or signal.signal_id,
            )
            order = self._orders.submit(command)
            order_ids.append(order.order_id)
        if signal.close_lots is None:
            reason = f"平掉反向敞口（今{today_lots}/昨{yesterday_lots}）"
        else:
            reason = f"部分平仓 {target_lots}/{total_lots}（今{closed_today}/昨{closed_yesterday}）"
        return SignalOutcome(
            signal,
            "EXECUTED",
            lots=int(target_lots),
            reason=reason,
            order_id=",".join(order_ids),
        )
