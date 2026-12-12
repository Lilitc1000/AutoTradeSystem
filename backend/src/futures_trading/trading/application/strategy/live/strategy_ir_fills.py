"""``IrRuntime`` 的成交/账务 mixin（回测内存实现）。

从 ``strategy_ir_runtime`` 原样搬出成交方法体，盈亏/手续费/保证金/流水/意图终态
语义不变（INV-EX-01、INV-COST-9）；普通开平与换月开平共用账务公共部分。
mixin 不定义 ``__init__``/``super()``；依赖属性与跨 mixin 方法在
``_IrFillsBase`` 类级声明。
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal

from futures_trading.common.cost_contract import CloseBucket
from futures_trading.common.instrument import Instrument
from futures_trading.common.order_contract import Direction, Offset

from .....common.errors import ValidationError
from .....common.market_data_dto import Bar
from .....common.types import ZERO, Price
from ....domain.service.cost_model import CostModel
from .strategy_ir_helpers import _bar_close_ts
from .strategy_ir_types import IrIntent, IrOwnership, LookaheadViolation, _Position, _RuleState


class _IrFillsBase:
    instance_id: str
    _execution_tf: str
    _instruments: dict[str, Instrument]
    _ownership: dict[str, IrOwnership]
    _positions: dict[str, _Position]
    _states: dict[tuple[str, str], _RuleState]
    _exec_bar_index: dict[str, int]
    _balance: Decimal
    _trades: list[dict[str, object]]
    _cost_model: CostModel | None
    _commission_total: Decimal
    _slippage_total: Decimal
    _margin_rejects: int
    _execution_checks: int
    _emit: Callable[..., None]
    _cancel: Callable[..., None]
    _drop_pending: Callable[..., None]
    _state_key: Callable[..., tuple[str, str]]
    _margin_available: Callable[..., bool]
    _update_margin_peak: Callable[..., None]
    _commission: Callable[..., tuple[Decimal, dict[str, object] | None]]
    _close_bucket: Callable[..., CloseBucket]
    _register_protections: Callable[..., None]


class IrFillsMixin(_IrFillsBase):
    def _execute_intent(self, intent: IrIntent, bar: Bar) -> None:
        # INV-EX-01：执行只能发生在信号 bar 之后；成交 bar 的开盘不得早于信号收盘。
        if bar.ts < intent.signal_bar_close_ts or _bar_close_ts(bar) < intent.signal_bar_close_ts:
            raise LookaheadViolation(
                f"执行 bar 早于信号：{intent.symbol} bar.ts={bar.ts.isoformat()} "
                f"signal_close={intent.signal_bar_close_ts.isoformat()}",
                violations=[
                    {
                        "symbol": intent.symbol,
                        "rule_id": intent.rule_id,
                        "bar_ts": bar.ts,
                        "signal_bar_close_ts": intent.signal_bar_close_ts,
                    }
                ],
            )
        self._execution_checks += 1
        state = self._states.get(self._state_key(intent.symbol, intent.rule_id))
        if intent.action == "OPEN" and state is not None and state.data_gap:
            # 数据缺口只允许平仓（设计 §5.6）：执行前再校验一次，防止缺口在
            # intent 创建后由其他评估周期置位而漏取消。
            self._cancel(intent, "DATA_GAP", _bar_close_ts(bar))
            return
        if bar.volume is None or Decimal(bar.volume) <= ZERO or Decimal(bar.open) <= ZERO:
            self._cancel(intent, "MARKET_NOT_TRADABLE", _bar_close_ts(bar))
            return
        if (
            Decimal(bar.high) <= ZERO
            or Decimal(bar.low) <= ZERO
            or Decimal(bar.close) <= ZERO
            or Decimal(bar.high) < Decimal(bar.low)
        ):
            self._cancel(intent, "MARKET_ABNORMAL", _bar_close_ts(bar))
            return
        instrument = self._instruments.get(intent.symbol)
        multiplier = Decimal(instrument.multiplier) if instrument is not None else Decimal("1")
        tick_size = Decimal(instrument.tick_size) if instrument is not None else Decimal("1")
        if intent.action == "OPEN":
            if intent.symbol in self._ownership:
                self._cancel(intent, "POSITION_HELD_BLOCKED", _bar_close_ts(bar))
                return
            side = Direction.LONG if intent.direction == "LONG" else Direction.SHORT
            price = self._execution_price(Decimal(bar.open), side, tick_size)
            if not self._apply_open(intent, price, multiplier, bar):
                return
            self._slippage_total += abs(price - Decimal(bar.open)) * multiplier * intent.quantity
            return
        ownership = self._ownership.get(intent.symbol)
        if ownership is None or ownership.rule_id != intent.rule_id:
            self._cancel(intent, "NO_POSITION", _bar_close_ts(bar))
            return
        side = Direction.SHORT if intent.direction == "LONG" else Direction.LONG
        price = self._execution_price(Decimal(bar.open), side, tick_size)
        quantity = min(intent.quantity, ownership.remaining_qty)
        self._apply_close(intent, price, multiplier, bar, ownership)
        self._slippage_total += abs(price - Decimal(bar.open)) * multiplier * quantity

    def _fill_open(self, intent: IrIntent, price: Decimal, multiplier: Decimal, bar: Bar) -> bool:
        """开仓账务公共部分：保证金/持仓/手续费/成交流水/意图终态。

        不处理 ownership、cooldown 与状态事件——普通开仓见 ``_apply_open``，
        换月开新见 ``_apply_roll_open``（INV-ROLL-11）。保证金不足返回 False
        并取消 intent（INV-COST-9：拒绝该笔并计数，不静默缩量）。
        """
        quantity = intent.quantity
        if not self._margin_available(intent, price, multiplier, bar):
            self._margin_rejects += 1
            self._cancel(intent, "MARGIN_INSUFFICIENT", _bar_close_ts(bar))
            return False
        direction = Direction.LONG if intent.direction == "LONG" else Direction.SHORT
        self._positions[intent.contract] = _Position(
            symbol=intent.symbol,
            contract=intent.contract,
            direction=direction,
            quantity=quantity,
            avg_price=price,
            multiplier=multiplier,
        )
        commission, fee_detail = self._commission(intent, Offset.OPEN, price, quantity, multiplier, bar, None)
        self._balance -= Decimal(commission)
        self._trades.append(
            self._trade_row(
                intent,
                "OPEN",
                price,
                quantity,
                commission,
                None,
                bar,
                slippage_cost=abs(price - Decimal(bar.open)) * multiplier * quantity,
                fee_detail=fee_detail,
            )
        )
        self._update_margin_peak(bar)
        intent.status = "EXECUTED"
        self._drop_pending(intent)
        return True

    def _apply_open(self, intent: IrIntent, price: Decimal, multiplier: Decimal, bar: Bar) -> bool:
        if not self._fill_open(intent, price, multiplier, bar):
            return False
        quantity = intent.quantity
        self._ownership[intent.symbol] = IrOwnership(
            rule_id=intent.rule_id,
            contract=intent.contract,
            direction=intent.direction,
            opened_qty=quantity,
            remaining_qty=quantity,
            acquired_at=bar.ts,
        )
        self._states[self._state_key(intent.symbol, intent.rule_id)].cooldown["last_open_index"] = (
            self._exec_bar_index.get(intent.symbol, 0)
        )
        self._emit(
            "INTENT_EXECUTED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            payload={
                "action": "OPEN",
                "price": str(price),
                "quantity": str(quantity),
                "execution_price_source": "bar_open",
                "signal_bar_close_ts": intent.signal_bar_close_ts,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=intent.reason,
        )
        self._emit(
            "OWNERSHIP_ACQUIRED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            payload={
                "contract": intent.contract,
                "direction": intent.direction,
                "quantity": str(quantity),
            },
            reason=intent.reason,
        )
        self._register_protections(intent, price, bar)
        return True

    def _fill_close(
        self,
        intent: IrIntent,
        price: Decimal,
        multiplier: Decimal,
        bar: Bar,
        quantity: Decimal,
        close_bucket: CloseBucket,
    ) -> tuple[Decimal, Decimal] | None:
        """平仓账务公共部分：盈亏/手续费/持仓/成交流水/意图终态。

        不处理 ownership 递减、释放与 cooldown——普通平仓见 ``_apply_close``，
        换月平旧见 ``_apply_roll_close``（INV-ROLL-11）。
        """
        position = self._positions.get(intent.contract)
        if position is None or quantity <= ZERO:
            self._cancel(intent, "NO_POSITION", _bar_close_ts(bar))
            return None
        diff = price - position.avg_price
        if position.direction is Direction.SHORT:
            diff = -diff
        realized = diff * quantity * multiplier
        commission, fee_detail = self._commission(intent, Offset.CLOSE, price, quantity, multiplier, bar, close_bucket)
        self._balance += realized - Decimal(commission)
        position.quantity -= quantity
        if position.quantity <= ZERO:
            self._positions.pop(intent.contract, None)
        self._trades.append(
            self._trade_row(
                intent,
                "CLOSE",
                price,
                quantity,
                commission,
                realized,
                bar,
                slippage_cost=abs(price - Decimal(bar.open)) * multiplier * quantity,
                fee_detail=fee_detail,
            )
        )
        intent.status = "EXECUTED"
        self._drop_pending(intent)
        return quantity, realized

    def _apply_close(
        self,
        intent: IrIntent,
        price: Decimal,
        multiplier: Decimal,
        bar: Bar,
        ownership: IrOwnership,
    ) -> None:
        quantity = min(intent.quantity, ownership.remaining_qty)
        filled = self._fill_close(intent, price, multiplier, bar, quantity, self._close_bucket(ownership, bar))
        if filled is None:
            return
        quantity, realized = filled
        ownership.remaining_qty -= quantity
        state = self._states[self._state_key(intent.symbol, intent.rule_id)]
        state.cooldown["last_close_index"] = self._exec_bar_index.get(intent.symbol, 0)
        payload = {
            "action": "CLOSE",
            "price": str(price),
            "quantity": str(quantity),
            "realized_pnl": str(realized),
            "execution_price_source": "bar_open",
            "signal_bar_close_ts": intent.signal_bar_close_ts,
            "execution_open_ts": intent.execution_open_ts,
        }
        if intent.protection is not None:
            payload["protection"] = intent.protection
        self._emit(
            "INTENT_EXECUTED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            payload=payload,
            reason=intent.reason,
        )
        if ownership.remaining_qty <= ZERO:
            ownership.remaining_qty = ZERO
            ownership.released_at = _bar_close_ts(bar)
            ownership.release_reason = "FLAT"
            self._ownership.pop(intent.symbol, None)
            self._emit(
                "OWNERSHIP_RELEASED",
                ts=_bar_close_ts(bar),
                bar_close_ts=_bar_close_ts(bar),
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                intent=intent,
                payload={"release_reason": "FLAT", "contract": intent.contract},
                reason="平到 0 释放归属",
            )

    def _trade_row(
        self,
        intent: IrIntent,
        offset: str,
        price: Decimal,
        quantity: Decimal,
        commission: Decimal,
        realized: Decimal | None,
        bar: Bar,
        *,
        slippage_cost: Decimal = ZERO,
        fee_detail: dict[str, object] | None = None,
    ) -> dict[str, object]:
        return {
            "order_id": intent.intent_id,
            "instance_id": self.instance_id,
            "symbol": intent.symbol,
            "contract": intent.contract,
            "direction": intent.direction,
            "offset": offset,
            "quantity": quantity,
            "price": price,
            "commission": commission,
            "slippage_cost": slippage_cost,
            "fee_detail": fee_detail,
            "pnl": realized,
            "ts": bar.ts,
            "bar_ts": bar.ts,
            "balance": self._balance,
            "intent_id": intent.intent_id,
            "signal_bar_close_ts": intent.signal_bar_close_ts,
            "protection": intent.protection,
        }

    def _execution_price(self, intended: Decimal, direction: Direction, tick_size: Decimal) -> Decimal:
        """成交价：CostModel 滑点（默认 NONE → 原价）。缺少模型即 fail-closed。"""
        if self._cost_model is None:
            raise ValidationError("IR 回测必须注入 CostModel（成本口径不能静默回退）")
        return Decimal(self._cost_model.slippage_price(Price(intended), direction, tick_size))
