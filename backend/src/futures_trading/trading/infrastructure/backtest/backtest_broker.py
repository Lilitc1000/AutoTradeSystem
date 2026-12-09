"""BacktestBroker：系统内置虚拟账户 + 模拟撮合。

实现 OrderPort 语义（submit/cancel/query），但完全本地运行：
- submit：创建 PENDING 挂单（不立即成交）
- on_bar：按 bar 撮合——市价单按 bar.open ± 滑点成交；
  限价买单在 bar.low <= limit 时成交，限价卖单在 bar.high >= limit 时成交
- 成交驱动 Position 变化；手续费从虚拟余额扣除

成本口径（Wave RC-A2）：
- 生产回测必须注入 ``CostModel``（``run_backtest`` 强制）；手续费/滑点/保证金
  全部走 domain 唯一出口 ``CostModel``，平今/平昨按 ``Position`` 今昨桶；
- 开仓前校验可用保证金（权益 − 已占用 − 本笔手续费），不足时 ``REJECTED``
  并计数，不静默缩量（INV-COST-9）；
- 不保留旧 1 tick/10 元默认口径。

与 CTPAdapter 的关键差异仅在数据来源与撮合方，domain 层无感知。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal

from futures_trading.common.cost_contract import CloseBucket, CostSource
from futures_trading.common.instrument import Instrument
from futures_trading.common.order_contract import Direction, Offset, PriceType

from ....common.errors import ValidationError
from ....common.market_data_dto import Bar
from ....common.order_dto import OrderCommand
from ....common.trading_calendar import trading_day_of
from ....common.types import ZERO, Money, Price, Quantity
from ...domain.errors import InsufficientPositionError
from ...domain.model.order import Order, OrderStatus
from ...domain.model.position import Fill, Position
from ...domain.service.cost_model import CostModel, cost_snapshot_hash, profile_report_value


def _merge_fee_details(
    details: list[dict[str, object]],
) -> dict[str, object] | None:
    """合并同笔成交的今昨桶明细；不同费率项不冒充单值（置 None）。"""
    if not details:
        return None
    if len(details) == 1:
        return details[0]
    merged = dict(details[0])
    merged["close_bucket"] = None  # 混合桶：前端显示“不适用”，不冒充平今/平昨
    merged["per_lot"] = None
    merged["rate"] = None
    for key in (
        "commission_mode",
        "broker_per_lot_fee",
        "broker_rate",
        "min_commission_per_order",
    ):
        values = {str(detail.get(key)) for detail in details}
        if len(values) > 1:
            merged[key] = None
    merged["exchange_fee"] = str(
        sum(Decimal(str(detail["exchange_fee"])) for detail in details)
    )
    merged["total"] = str(sum(Decimal(str(detail["total"])) for detail in details))
    merged["min_applied"] = any(bool(detail.get("min_applied")) for detail in details)
    return merged


class BacktestBroker:
    """回测专用虚拟账户 + 模拟撮合器。"""

    def __init__(
        self,
        initial_capital: Money,
        *,
        cost_model: CostModel | None = None,
        instruments: Mapping[str, Instrument] | None = None,
    ) -> None:
        """
        cost_model: 必传（手续费/滑点/保证金唯一出口）。
        instruments: symbol 或 contract -> Instrument 映射（乘数查询用）。

        回测 API 以 symbol 建表，测试/实盘适配有时以 contract 建表；这里把
        symbol 和 contract 都注册进索引，避免“乘数查不到回落到 1”的失真。
        缺失即 fail-closed，禁止静默回退旧 1 tick/10 元。
        """
        if Decimal(initial_capital) <= ZERO:
            raise ValidationError("initial_capital 必须为正")
        if cost_model is None:
            raise ValidationError("回测必须提供 CostModel（手续费/滑点/保证金唯一出口）")
        self.balance = Money(Decimal(initial_capital))
        self.initial_capital = Money(Decimal(initial_capital))
        self._cost_model: CostModel = cost_model
        self._instruments: dict[str, Instrument] = {}
        for key, instrument in (instruments or {}).items():
            self._instruments[key] = instrument
            self._instruments[instrument.symbol] = instrument
            self._instruments[instrument.contract] = instrument
        self._contract_symbol: dict[str, str] = {}
        self._mark: dict[str, Decimal] = {}  # contract/symbol -> 最近价格（保证金/权益）
        self.orders: dict[str, Order] = {}
        self.positions: dict[tuple[str, str], Position] = {}  # (instance_id, contract) -> Position
        self.trade_log: list[dict[str, object]] = []  # 成交流水（审计/报告用）
        self._order_seq = 0
        # A2 成本累计（报告 cost 块）
        self.commission_total = ZERO
        self.slippage_total = ZERO
        self.margin_peak = ZERO
        self.margin_insufficient_rejects = 0
        # INV-4 / 设计 A-3：同品种或同合约已有反向持仓时，OPEN 在撮合层
        # 直接拒单，绝不静默加进同桶（否则 broker 账本多出持仓、instance 侧
        # 未接受，两份账本分叉）。
        self.opposite_position_rejects = 0
        self._rejected_fills: list[dict[str, object]] = []

    # ---- OrderPort 语义 ----

    def submit(self, command: OrderCommand) -> Order:
        """创建挂单（PENDING），等待 on_bar 撮合。"""
        if command.price_type is PriceType.LIMIT and command.limit_price is None:
            raise ValidationError("限价单必须提供 limit_price")
        self._order_seq += 1
        order = Order(
            order_id=f"BT-{self._order_seq:06d}",
            idempotency_key=command.idempotency_key,
            instance_id=command.instance_id,
            contract=command.contract,
            symbol=command.symbol,
            direction=command.direction,
            offset=command.offset,
            quantity=command.quantity,
            price_type=command.price_type,
            limit_price=command.limit_price,
            signal_id=command.signal_id,
            stop_loss_price=command.stop_loss_price,
            take_profit_price=command.take_profit_price,
            trailing_mode=command.trailing_mode,
            trail_distance=command.trail_distance,
            status=OrderStatus.PENDING,
        )
        # 幂等：同键订单已存在则直接返回既有订单
        for existing in self.orders.values():
            if existing.idempotency_key == order.idempotency_key:
                return existing
        # 本地撮合器无网络延迟：挂单即送达
        order.submit()
        self.orders[order.order_id] = order
        return order

    def cancel(self, order_id: str) -> Order:
        order = self._require(order_id)
        order.cancel()
        return order

    def query(self, order_id: str) -> Order | None:
        return self.orders.get(order_id)

    def force_fill(
        self,
        order: Order,
        quantity: Quantity,
        price: Price,
        ts: datetime,
    ) -> Order:
        """换月等平台维护场景：按指定价格立即成交（绕过 bar 撮合）。"""
        reason = self._opposite_open_reason(order)
        if reason is not None:
            self.orders[order.order_id] = order
            self._reject_opposite_open(order, reason, ts)
            return order
        order.submit()
        order.fill(quantity, price)
        self.orders[order.order_id] = order
        bar = Bar(
            symbol=order.symbol,
            interval_minutes=1,
            ts=ts,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=Quantity(ZERO),
            contract=order.contract,
        )
        self._apply_fill(order, quantity, price, bar)
        return order

    # ---- 不变量兜底（INV-4 / 设计 A-3）----

    def _symbol_of(self, contract: str) -> str:
        symbol = self._contract_symbol.get(contract)
        if symbol:
            return symbol
        instrument = self._instruments.get(contract)
        return instrument.symbol if instrument is not None else ""

    def _opposite_open_reason(self, order: Order) -> str | None:
        """同品种或同合约已有反向持仓时返回拒单原因，否则 None。

        必须在任何入账（fill/手续费/持仓）之前调用：拒绝即完全不写账本，
        保证 broker 与 instance 不会出现「一边已入账、一边未接受」的分叉。
        """
        if order.offset is not Offset.OPEN:
            return None
        for position in self.positions.values():
            if position.instance_id != order.instance_id or position.is_flat():
                continue
            same_contract = position.contract == order.contract
            same_symbol = (
                order.symbol != ""
                and self._symbol_of(position.contract) == order.symbol
            )
            if not (same_contract or same_symbol):
                continue
            if position.direction is not order.direction:
                return "OPPOSITE_POSITION"
        return None

    def _reject_opposite_open(self, order: Order, reason: str, ts: datetime) -> None:
        order.reject(reason)
        self.opposite_position_rejects += 1
        self._rejected_fills.append(
            {
                "order_id": order.order_id,
                "symbol": order.symbol,
                "contract": order.contract,
                "direction": str(order.direction),
                "reason": reason,
                "ts": ts,
            }
        )

    def drain_rejected_fills(self) -> list[dict[str, object]]:
        """取出并清空撮合层拒单记录（引擎转成 risk_events 回报）。"""
        rows = self._rejected_fills
        self._rejected_fills = []
        return rows

    def roll_positions_to_new_day(self) -> None:
        """交易日切换：今仓转昨仓，未成交平今单随持仓桶迁移为平昨。

        引擎按 ``trading_day_of`` 推进时调用。上一交易日提交、尚未撮合的
        ``CLOSE_TODAY`` 单在新交易日已不存在今仓；若不迁移，撮合时会被
        ``_split_close`` 以“平今超过今仓”拒绝（跨日行情缺口场景）。
        """
        for position in self.positions.values():
            position.roll_new_year()
        for order in self.orders.values():
            if not order.is_final and order.offset is Offset.CLOSE_TODAY:
                order.offset = Offset.CLOSE_YESTERDAY

    def cancel_pending(self, symbol: str) -> int:
        """换月前撤销该品种旧合约的未成交挂单，避免按新 bar 错配。"""
        count = 0
        for order in self.orders.values():
            if order.symbol == symbol and not order.is_final:
                order.cancel()
                count += 1
        return count

    # ---- 撮合 ----

    def on_bar(self, bar: Bar) -> list[Order]:
        """用一根 K 线撮合全部待成交订单，返回本根 bar 成交的订单列表。"""
        if bar.adj:
            # INV-ADJ-1（fail-fast，路 A 设计 §1 Q2）：复权价永不进入撮合，
            # 成交/手续费/滑点必须全部基于真实价。
            raise ValidationError(
                f"{bar.symbol} 撮合收到后复权 bar（INV-ADJ-1）：{bar.ts}"
            )
        self._mark_prices(bar)
        # 持仓期间也按最新价重估保证金峰值（不只在开仓成交时）。
        self._update_margin_peak(bar)
        filled: list[Order] = []
        for order in list(self.orders.values()):
            if order.is_final:
                continue
            if order.symbol != bar.symbol:
                continue
            price = self._execution_price(order, bar)
            if price is None:
                continue
            reason = self._opposite_open_reason(order)
            if reason is not None:
                self._reject_opposite_open(order, reason, bar.ts)
                continue
            quantity = order.remaining_quantity
            if not self._margin_available(order, price, quantity, bar):
                # INV-COST-9：保证金不足拒绝该笔并计数，不静默缩量。
                order.reject("MARGIN_INSUFFICIENT")
                self.margin_insufficient_rejects += 1
                continue
            order.fill(quantity, price)
            self._apply_fill(order, quantity, price, bar)
            filled.append(order)
        return filled

    def on_bar_all(self, bars: dict[str, Bar]) -> list[Order]:
        """多品种同时刻撮合（回测引擎用）。"""
        filled: list[Order] = []
        for bar in bars.values():
            filled.extend(self.on_bar(bar))
        return filled

    def _execution_price(self, order: Order, bar: Bar) -> Price | None:
        """返回本根 bar 上该订单的成交价；不可成交返回 None。"""
        if order.price_type is PriceType.MARKET:
            # 市价单：按 bar 开盘价 + 成本模型滑点（默认 NONE → 原价）
            return self._cost_model.slippage_price(
                Price(Decimal(bar.open)), order.direction, self._tick_size(order)
            )
        # 限价单：价格穿透判定
        limit = Decimal(order.limit_price) if order.limit_price is not None else None
        if limit is None:
            return None
        if order.direction is Direction.LONG:
            # 限价买入：bar 最低价不高于限价才成交
            if Decimal(bar.low) <= limit:
                return Price(limit)
        else:
            if Decimal(bar.high) >= limit:
                return Price(limit)
        return None

    def _apply_fill(self, order: Order, quantity: Quantity, price: Price, bar: Bar) -> None:
        multiplier = self._multiplier(order.contract, order.symbol)
        self._contract_symbol[order.contract] = order.symbol
        key = (order.instance_id, order.contract)
        position = self.positions.get(key)
        if position is None:
            position = Position(
                instance_id=order.instance_id,
                contract=order.contract,
                direction=order.direction,
                multiplier=multiplier,
            )
            self.positions[key] = position
        fill = Fill(quantity=quantity, price=price)
        close_bucket: CloseBucket | None = None
        today_qty = ZERO
        yesterday_qty = ZERO
        realized: Decimal | None = None
        fee_detail: dict[str, object] | None = None
        if order.offset is Offset.OPEN:
            commission, fee_detail = self._commission(order, price, quantity, bar, None)
            position.add(fill)
            self.balance = Money(Decimal(self.balance) - Decimal(commission))
            self._update_margin_peak(bar)
        else:
            today_qty, yesterday_qty = self._split_close(order, position, Decimal(quantity))
            if order.offset is Offset.CLOSE_TODAY:
                close_bucket = CloseBucket.TODAY
            elif order.offset is Offset.CLOSE_YESTERDAY:
                close_bucket = CloseBucket.YESTERDAY
            else:
                # 通用 CLOSE：按今昨桶拆分计费（无今仓时退化为平昨）。
                close_bucket = CloseBucket.TODAY if today_qty > ZERO else CloseBucket.YESTERDAY
            commission, fee_detail = self._commission_split(
                order, price, bar, today_qty, yesterday_qty
            )
            realized = ZERO
            if today_qty > ZERO:
                realized += Decimal(position.reduce(Fill(Quantity(today_qty), price), close_today=True))
            if yesterday_qty > ZERO:
                realized += Decimal(position.reduce(Fill(Quantity(yesterday_qty), price), close_today=False))
            self.balance = Money(Decimal(self.balance) + realized - Decimal(commission))
        slippage_cost = self._slippage_cost(order, price, quantity, multiplier, bar)
        self.slippage_total += slippage_cost
        self.trade_log.append(
            {
                "order_id": order.order_id,
                "instance_id": order.instance_id,
                "symbol": order.symbol,
                "contract": order.contract,
                "direction": str(order.direction),
                "offset": str(order.offset),
                "quantity": quantity,
                "price": price,
                "commission": commission,
                "slippage_cost": slippage_cost,
                "fee_detail": fee_detail,
                "close_bucket": close_bucket.value if close_bucket is not None else None,
                "pnl": realized,  # 仅平仓成交有值（毛盈亏，未扣手续费）
                # 成交发生在当前 bar 的开盘/限价穿透时刻；用 bar.ts（起点）
                # 而不是 order.updated_at（物理时钟），否则回测所有成交都堆在“今天”。
                "ts": bar.ts,
                "bar_ts": bar.ts,
                "balance": self.balance,
            }
        )

    # ---- 查询 ----

    def equity(self, last_prices: dict[str, Price]) -> Money:
        """账户权益 = 虚拟余额 + 全部持仓浮动盈亏。

        last_prices 可能按 symbol（回测引擎）或 contract（测试/实盘适配）索引，
        两边都查，避免浮盈被静默忽略。
        """
        floating = Decimal("0")
        for position in self.positions.values():
            if position.is_flat():
                continue
            price = last_prices.get(position.contract)
            if price is None:
                symbol = self._contract_symbol.get(position.contract, "")
                price = last_prices.get(symbol)
            if price is not None:
                floating += Decimal(position.unrealized_pnl(price))
        return Money(Decimal(self.balance) + floating)

    def filled_orders(self) -> list[Order]:
        return [o for o in self.orders.values() if o.status is OrderStatus.FILLED]

    # ---- 内部 ----

    def _require(self, order_id: str) -> Order:
        order = self.orders.get(order_id)
        if order is None:
            raise ValidationError(f"订单 {order_id} 不存在")
        return order

    def _instrument(self, contract: str, symbol: str = "") -> Instrument | None:
        return self._instruments.get(contract) or self._instruments.get(symbol)

    def _tick_size(self, order: Order) -> Decimal:
        instrument = self._instrument(order.contract, order.symbol)
        tick = getattr(instrument, "tick_size", None)
        return Decimal(tick) if tick is not None else Decimal("1")

    def _multiplier(self, contract: str, symbol: str = "") -> Decimal:
        instrument = self._instrument(contract, symbol)
        multiplier = getattr(instrument, "multiplier", None)
        return Decimal(multiplier) if multiplier is not None else Decimal("1")

    # ---- 成本（A2） ----

    def _mark_prices(self, bar: Bar) -> None:
        """记录最近价格：保证金占用/权益重估/保证金峰值共用。"""
        self._mark[bar.symbol] = Decimal(bar.close)
        if bar.contract:
            self._mark[bar.contract] = Decimal(bar.close)

    def _commission(
        self,
        order: Order,
        price: Price,
        quantity: Quantity,
        bar: Bar,
        close_bucket: CloseBucket | None,
    ) -> tuple[Money, dict[str, object] | None]:
        """单笔成交手续费 + 明细：统一走 CostModel。"""
        qty = Decimal(quantity)
        instrument = self._instrument(order.contract, order.symbol)
        if instrument is None:
            # INV-COST-2：乘数必须来自 Instrument，不回落 1。
            raise ValidationError(f"成交缺少 {order.symbol}/{order.contract} 的合约元数据（乘数）")
        commission_detail = self._cost_model.commission_detail(
            order.offset,
            close_bucket,
            Decimal(price),
            qty,
            instrument.multiplier,
            symbol=order.symbol,
            trade_date=trading_day_of(bar.ts),
        )
        fee = Money(commission_detail.total)
        detail = commission_detail.to_dict()
        self.commission_total += Decimal(fee)
        return fee, detail

    def _commission_split(
        self,
        order: Order,
        price: Price,
        bar: Bar,
        today_qty: Decimal,
        yesterday_qty: Decimal,
    ) -> tuple[Money, dict[str, object] | None]:
        """平仓按今昨桶分别计费；明细合并为单笔披露（混合桶不冒充平昨）。"""
        fee = ZERO
        details: list[dict[str, object]] = []
        if today_qty > ZERO:
            part, detail = self._commission(
                order, price, Quantity(today_qty), bar, CloseBucket.TODAY
            )
            fee += Decimal(part)
            if detail is not None:
                details.append(detail)
        if yesterday_qty > ZERO:
            part, detail = self._commission(
                order, price, Quantity(yesterday_qty), bar, CloseBucket.YESTERDAY
            )
            fee += Decimal(part)
            if detail is not None:
                details.append(detail)
        return Money(fee), _merge_fee_details(details)

    def _split_close(
        self, order: Order, position: Position, quantity: Decimal
    ) -> tuple[Decimal, Decimal]:
        """按订单开平标志 + Position 今昨构成拆分平仓量；矛盾即 fail-closed。"""
        today_available = Decimal(position.today_quantity)
        yesterday_available = Decimal(position.yesterday_quantity)
        if order.offset is Offset.CLOSE_TODAY:
            if quantity > today_available:
                raise InsufficientPositionError(
                    f"平今量 {quantity} 超过今仓 {today_available}（{position.contract}）"
                )
            return quantity, ZERO
        if order.offset is Offset.CLOSE_YESTERDAY:
            if quantity > yesterday_available:
                raise InsufficientPositionError(
                    f"平昨量 {quantity} 超过昨仓 {yesterday_available}（{position.contract}）"
                )
            return ZERO, quantity
        # INV-COST-5：无法判定桶时 fail-closed，不默认按平昨/平今。
        today_qty = min(today_available, quantity)
        yesterday_qty = quantity - today_qty
        if yesterday_qty > yesterday_available:
            raise InsufficientPositionError(
                f"平仓量 {quantity} 超过持仓（今 {today_available}/昨 {yesterday_available}）"
            )
        return today_qty, yesterday_qty

    def _slippage_cost(
        self, order: Order, price: Price, quantity: Quantity, multiplier: Decimal, bar: Bar
    ) -> Decimal:
        """逐笔滑点成本 = |成交价 − 计划价| × 乘数 × 数量（限价单不滑点）。"""
        if order.price_type is not PriceType.MARKET:
            return ZERO
        intended = Decimal(bar.open)
        return abs(Decimal(price) - intended) * multiplier * Decimal(quantity)

    def _occupied_margin(self, trade_date: date) -> Decimal:
        total = ZERO
        for position in self.positions.values():
            if position.is_flat():
                continue
            price = self._mark.get(position.contract)
            if price is None:
                price = Decimal(position.avg_price) if position.avg_price is not None else None
            symbol = self._contract_symbol.get(position.contract, "")
            if price is None or not symbol:
                continue
            total += Decimal(
                self._cost_model.margin_required(
                    price,
                    Decimal(position.quantity),
                    position.multiplier,
                    trade_date,
                    symbol=symbol,
                )
            )
        return total

    def _margin_available(
        self, order: Order, price: Price, quantity: Quantity, bar: Bar
    ) -> bool:
        """开仓前保证金可用性校验；平仓不校验。"""
        if order.offset is not Offset.OPEN:
            return True
        instrument = self._instrument(order.contract, order.symbol)
        if instrument is None:
            raise ValidationError(f"开仓缺少 {order.symbol}/{order.contract} 的合约元数据（乘数）")
        trade_date = trading_day_of(bar.ts)
        required = self._cost_model.margin_required(
            Decimal(price),
            Decimal(quantity),
            instrument.multiplier,
            trade_date,
            symbol=order.symbol,
        )
        fee = self._cost_model.commission(
            Offset.OPEN,
            None,
            Decimal(price),
            Decimal(quantity),
            instrument.multiplier,
            symbol=order.symbol,
            trade_date=trade_date,
        )
        equity = Decimal(
            self.equity({key: Price(value) for key, value in self._mark.items()})
        )
        occupied = self._occupied_margin(trade_date)
        return equity - occupied >= Decimal(required) + Decimal(fee)

    def _update_margin_peak(self, bar: Bar) -> None:
        self.margin_peak = max(
            self.margin_peak, self._occupied_margin(trading_day_of(bar.ts))
        )

    def cost_summary(self, *, roll_cost: Decimal = ZERO) -> dict[str, object]:
        """报告 cost 块（设计 §7）。"""
        profiles = tuple(self._cost_model.profiles)
        capital = Decimal(self.initial_capital)
        utilization = (
            (Decimal(self.margin_peak) / capital * Decimal("100")).quantize(Decimal("0.01"))
            if capital > ZERO
            else ZERO
        )
        return {
            "snapshot_hash": cost_snapshot_hash(self._cost_model),
            "profile_versions": [
                {
                    "symbol": profile.symbol,
                    "version": profile.version,
                    "effective_from": profile.effective_from.isoformat(),
                    "source": profile.source.value,
                }
                for profile in profiles
            ],
            "commission_mode": profile_report_value(profiles, "commission_mode", enum=True),
            "broker_per_lot_fee": profile_report_value(profiles, "broker_per_lot_fee"),
            "commission_total": str(self.commission_total),
            "slippage_mode": self._cost_model.slippage.mode.value,
            "slippage_total": str(self.slippage_total),
            "roll_cost": str(roll_cost),
            "margin_peak": str(self.margin_peak),
            "margin_peak_utilization_pct": str(utilization),
            "margin_insufficient_rejects": self.margin_insufficient_rejects,
            # 未校准（EXCHANGE_DEFAULT）只可相对比较；BROKER_SETTLEMENT 才视为已校准。
            "comparable": bool(profiles)
            and all(profile.source is CostSource.BROKER_SETTLEMENT for profile in profiles),
        }
