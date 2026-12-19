"""``StrategyRuntime`` 的成交/本地保护单 mixin（CODE 回测/影子）。

从 ``strategy_runtime`` 原样搬出：trade_id 幂等、开/平仓记账、本地保护单
注册/触发/移动止损与保护性平仓。记账顺序与今昨仓扣减语义不变。mixin 不
定义 ``__init__`` / ``super()``；依赖在 ``_FillsBase`` 类级声明。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument import Instrument
from futures_trading.common.order_contract import Direction, Offset, PriceType

from .....common.contract_key import contract_key as _contract_key
from .....common.types import Money, Price, Quantity
from .....strategy_sdk import Bar
from ....domain.model.order import Order
from ....domain.model.portfolio import Portfolio
from ....domain.model.position import Fill
from ....domain.model.strategy import StrategyInstance
from ....infrastructure.backtest.backtest_broker import BacktestBroker
from .strategy_runtime_types import _LocalProtection


class _FillsBase:
    instance_id: str
    instance: StrategyInstance
    instruments: dict[str, Instrument]
    portfolio: Portfolio
    broker: BacktestBroker | None
    external_fills: bool
    _protections: list[_LocalProtection]
    _seen_trade_ids: set[str]
    _trade_id_queue: deque[str]
    _contract_symbols: dict[str, str]
    log: Callable[..., None]
    _symbol_of: Callable[[str], str]


class FillsMixin(_FillsBase):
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
            contract = _contract_key(getattr(order, "contract", ""))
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
                # 平今成交必须扣今仓桶，否则本地今昨仓与柜台相反。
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
            self.portfolio.equity = Money(Decimal(self.instance.capital_slice) + Decimal(self.instance.daily_pnl))
            if trade_id:
                self._remember_trade_id(trade_id)
            self._protect_from_fill(order)

    def _protect_from_fill(self, order: Any) -> None:
        if self.external_fills:
            return
        if order.offset is not Offset.OPEN:
            parent = getattr(order, "order_id", "")
            contract = _contract_key(getattr(order, "contract", ""))
            position = self.instance.positions.get(contract)
            if position is None or position.is_flat():
                # 换月平旧（以及显式平仓）后旧保护单的 parent 不是本次平仓单；
                # 只按 parent 清会留下旧合约/旧方向保护单，后续触发时已无持仓
                # （InsufficientPositionError，2026-12-16 P0）。平到 0 仓即清该合约全部保护。
                self._protections = [
                    p for p in self._protections if p.parent_id != parent and _contract_key(p.contract) != contract
                ]
            else:
                self._protections = [p for p in self._protections if p.parent_id != parent]
                # B-01：部分平仓后剩余仓位仍在，保护单数量必须缩到剩余持仓，
                # 否则后续触发会用原始数量尝试超量平仓。只缩不增（同 B-020 口径）。
                remaining = Decimal(position.quantity)
                for protection in self._protections:
                    if _contract_key(protection.contract) == contract:
                        protection.quantity = min(protection.quantity, remaining)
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

    def _close_from_protection(self, protection: _LocalProtection, price: Decimal, bar: Bar) -> None:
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
        self._protections = [p for p in self._protections if p.parent_id != protection.parent_id]
        self.log(
            f"回测保护单触发 {protection.kind} {protection.contract} qty={protection.quantity} price={price}",
            "WARNING",
            bar.ts,
        )
