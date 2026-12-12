"""``IrRuntime`` 的保护单 mixin（回测内存实现）。

从 ``strategy_ir_runtime`` 原样搬出保护单方法体：OPEN 成交后按成交价把
stop/take_profit 距离换算为绝对触发价、按执行 bar 的 high/low 触发并
释放 ownership、手工平仓前精确处理本规则本品种 PENDING intent；止损优先
于止盈、跳空按开盘价成交、无效配置计入 rejected 等语义逐字保留
（INV-EX-05、INV-OWN-04）。mixin 不定义 ``__init__``/``super()``；
依赖属性与跨 mixin 方法在 ``_IrProtectionBase`` 类级声明。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal

from futures_trading.common.instrument import Instrument

from .....common.market_data_dto import Bar
from .....common.types import ZERO
from .strategy_ir_helpers import _bar_close_ts
from .strategy_ir_types import IrIntent, IrOwnership, IrProtection


class _IrProtectionBase:
    _instruments: dict[str, Instrument]
    _execution_tf: str
    _protections: dict[str, IrProtection]
    _protection_stats: dict[str, int]
    _ownership: dict[str, IrOwnership]
    _pending: dict[tuple[str, str], IrIntent]
    _stop_distance: Callable[..., Decimal]
    _take_profit_distance: Callable[..., Decimal]
    _apply_close: Callable[..., None]
    _emit: Callable[..., None]
    _cancel: Callable[..., None]
    _supersede_rule_intent: Callable[..., None]


class IrProtectionMixin(_IrProtectionBase):
    # ------------------------------------------------------------------ 保护单
    def _register_protections(self, intent: IrIntent, fill_price: Decimal, bar: Bar) -> None:
        """OPEN 成交后按成交价把 stop/take_profit 距离换算为绝对触发价。

        - ``stop`` 是距离（ATR/TICKS/PERCENT/FIXED），多头减、空头加；
        - ``take_profit`` 与 stop 同结构（另加 ``RR`` = 止损距离 × ratio），
          多头加、空头减；RR 依赖同一动作的 stop，stop 距离无效时拒绝；
        - 方向必须优于成交价，无效配置计入 ``rejected``，不改变开仓语义；
        - 无未来函数：ATR/PERCENT 只使用 ``signal_bar_close_ts`` 及之前的闭合 bar；
          PERCENT 止盈以成交价为基准（止损沿用信号收盘价）。
        """
        self._protections.pop(intent.symbol, None)
        if intent.stop is None and intent.take_profit is None:
            return
        instrument = self._instruments.get(intent.symbol)
        tick_size = Decimal(instrument.tick_size) if instrument is not None else Decimal("1")
        direction = intent.direction
        stop_price: Decimal | None = None
        stop_kind: str | None = None
        stop_distance = ZERO
        if isinstance(intent.stop, dict):
            stop_distance = self._stop_distance(
                intent.stop,
                intent.symbol,
                intent.signal_timeframe,
                intent.signal_bar_close_ts,
                intent.signal_bar_close,
                tick_size,
            )
            if stop_distance > ZERO:
                candidate = fill_price - stop_distance if direction == "LONG" else fill_price + stop_distance
                if candidate > ZERO:
                    stop_price = candidate
                    stop_kind = str(intent.stop.get("kind") or "")
                    self._protection_stats["registered_stop"] += 1
        take_profit_price: Decimal | None = None
        take_profit_kind: str | None = None
        if isinstance(intent.take_profit, dict):
            tp_distance = self._take_profit_distance(
                intent.take_profit,
                stop_distance=stop_distance,
                fill_price=fill_price,
                symbol=intent.symbol,
                signal_tf=intent.signal_timeframe,
                event_ts=intent.signal_bar_close_ts,
                tick_size=tick_size,
            )
            candidate = ZERO
            if tp_distance > ZERO:
                candidate = fill_price + tp_distance if direction == "LONG" else fill_price - tp_distance
            valid = candidate > ZERO and (
                (direction == "LONG" and candidate > fill_price) or (direction == "SHORT" and candidate < fill_price)
            )
            if valid:
                take_profit_price = candidate
                take_profit_kind = str(intent.take_profit.get("kind") or "")
                self._protection_stats["registered_take_profit"] += 1
            else:
                # 距离无效/方向不优于成交价的止盈会立即“触发”，按无效配置拒绝，
                # 不改变开仓语义；报告 rejected 计数可见。
                self._protection_stats["rejected"] += 1
        elif intent.take_profit is not None:
            # 运行时只接受与 stop 同结构对象；旧绝对价格在 validator 已 422。
            self._protection_stats["rejected"] += 1
        if stop_price is None and take_profit_price is None:
            return
        self._protections[intent.symbol] = IrProtection(
            rule_id=intent.rule_id,
            symbol=intent.symbol,
            contract=intent.contract,
            direction=direction,
            quantity=intent.quantity,
            intent_id=intent.intent_id,
            stop_price=stop_price,
            stop_kind=stop_kind,
            take_profit_price=take_profit_price,
            take_profit_kind=take_profit_kind,
        )
        self._emit(
            "PROTECTION_REGISTERED",
            ts=_bar_close_ts(bar),
            bar_close_ts=_bar_close_ts(bar),
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            payload={
                "fill_price": str(fill_price),
                "stop_price": str(stop_price) if stop_price is not None else None,
                "stop_kind": stop_kind,
                "take_profit_price": (str(take_profit_price) if take_profit_price is not None else None),
                "take_profit_kind": take_profit_kind,
            },
            reason="保护单注册",
        )

    def _check_protections(self, bar: Bar) -> None:
        """按执行 bar 的 high/low 触发保护单（止损优先于止盈）。"""
        protection = self._protections.get(bar.symbol)
        if protection is None:
            return
        ownership = self._ownership.get(bar.symbol)
        if ownership is None or ownership.rule_id != protection.rule_id:
            self._protections.pop(bar.symbol, None)
            return
        is_long = protection.direction == "LONG"
        price: Decimal | None = None
        kind: str | None = None
        if protection.stop_price is not None:
            if is_long and Decimal(bar.low) <= protection.stop_price:
                price = min(Decimal(bar.open), protection.stop_price)
                kind = "STOP_LOSS"
            elif not is_long and Decimal(bar.high) >= protection.stop_price:
                price = max(Decimal(bar.open), protection.stop_price)
                kind = "STOP_LOSS"
        if price is None and protection.take_profit_price is not None:
            if is_long and Decimal(bar.high) >= protection.take_profit_price:
                price = max(Decimal(bar.open), protection.take_profit_price)
                kind = "TAKE_PROFIT"
            elif not is_long and Decimal(bar.low) <= protection.take_profit_price:
                price = min(Decimal(bar.open), protection.take_profit_price)
                kind = "TAKE_PROFIT"
        if price is None or kind is None:
            return
        self._protections.pop(bar.symbol, None)
        intent = IrIntent(
            intent_id=f"protect-{protection.symbol}-{kind.lower()}-{bar.ts.strftime('%Y%m%d%H%M%S')}",
            intent_key=f"protect-{protection.intent_id}-{kind}-{bar.ts.isoformat()}",
            rule_id=protection.rule_id,
            symbol=protection.symbol,
            contract=protection.contract,
            action="CLOSE",
            direction=protection.direction,
            quantity=ownership.remaining_qty,
            signal_bar_close_ts=_bar_close_ts(bar),
            signal_bar_close=price,
            signal_timeframe=self._execution_tf,
            execution_timeframe=self._execution_tf,
            execution_open_ts=bar.ts,
            reason=kind,
            protection=kind,
        )
        instrument = self._instruments.get(protection.symbol)
        multiplier = Decimal(instrument.multiplier) if instrument is not None else Decimal("1")
        self._apply_close(intent, price, multiplier, bar, ownership)
        if kind == "STOP_LOSS":
            self._protection_stats["triggered_stop"] += 1
        else:
            self._protection_stats["triggered_take_profit"] += 1

    def _release_rule_pending_for_manual_close(self, symbol: str, rule_id: str, event_ts: datetime) -> None:
        """手工平仓前精确处理本规则本品种的 PENDING intent（不静默 pop）。

        OPEN → ``CANCELLED``（``MANUAL_CLOSE``）；CLOSE → ``SUPERSEDED``
        （手工平仓已替代该平仓意图）。仅处理当前 pending 对象本身，避免误删
        同 ``(symbol, rule)`` 下已被替换的新 intent。
        """
        pending = self._pending.get((symbol, rule_id))
        if pending is None:
            return
        if pending.action == "OPEN":
            self._cancel(pending, "MANUAL_CLOSE", event_ts)
        elif pending.action == "CLOSE":
            self._supersede_rule_intent(
                symbol,
                rule_id,
                event_ts,
                superseded_by="manual_close",
                reason="手工平仓替代旧 CLOSE intent",
            )
