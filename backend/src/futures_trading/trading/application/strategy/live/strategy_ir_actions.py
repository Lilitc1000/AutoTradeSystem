"""``IrRuntime`` 的动作执行 mixin（回测内存实现）。

从 ``strategy_ir_runtime`` 原样搬出规则动作执行体：SET_PHASE/SET_REASON/NOOP、
OPEN/CLOSE/CANCEL 单次成交、冷却/手数/止损止盈距离、next_open 意图创建与
取代/取消顺序逐字保留（INV-EX-02/05、INV-ROLL-22）。mixin 不定义
``__init__``/``super()``；依赖属性与跨 mixin 方法在 ``_IrActionsBase`` 类级声明。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal

from futures_trading.common.instrument import Instrument

from .....common.market_data_dto import Bar
from .....common.types import ZERO
from ....domain.strategy_contract import STOP_KINDS, as_decimal
from .strategy_ir_helpers import _as_int, _intent_key
from .strategy_ir_types import IrIntent, IrOwnership, _RuleState


class _IrActionsBase:
    instance_id: str
    _instruments: dict[str, Instrument]
    _execution_tf: str
    _risk_per_trade_pct: Decimal
    _pending: dict[tuple[str, str], IrIntent]
    _ownership: dict[str, IrOwnership]
    _exec_bar_index: dict[str, int]
    _closed: dict[tuple[str, str], list[Bar]]
    _closed_ts: dict[tuple[str, str], list[datetime]]
    _exec_open_ts: dict[str, list[datetime]]
    _bar_sources: OrderedDict[tuple[str, str, datetime], str]
    _cancelled_reasons: dict[str, int]
    equity: Callable[..., Decimal]
    _emit: Callable[..., None]
    _drop_pending: Callable[..., None]


class IrActionsMixin(_IrActionsBase):
    def _execute_actions(
        self,
        actions: list[dict[str, object]],
        state: _RuleState,
        rule: dict[str, object],
        symbol: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
        trade_taken: bool,
    ) -> bool:
        rule_id = str(rule["id"])
        for action in actions:
            action_type = str(action.get("type") or "")
            if action_type == "SET_PHASE":
                state.phase = str(action.get("value") or "")
                self._emit(
                    "PHASE_CHANGED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    payload={"phase": state.phase},
                    reason=state.reason,
                )
                continue
            if action_type == "SET_REASON":
                state.reason = str(action.get("value") or "")
                self._emit(
                    "PHASE_CHANGED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    payload={"phase": state.phase, "reason": state.reason, "change": "reason"},
                    reason=state.reason,
                )
                continue
            if action_type == "NOOP":
                continue
            if action_type in ("OPEN", "CLOSE", "CANCEL"):
                if trade_taken:
                    continue
                trade_taken = self._execute_trade_action(action, state, rule, symbol, bar, tf, event_ts)
        return trade_taken

    def _execute_trade_action(
        self,
        action: dict[str, object],
        state: _RuleState,
        rule: dict[str, object],
        symbol: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
    ) -> bool:
        rule_id = str(rule["id"])
        action_type = str(action["type"])
        if action_type == "CANCEL":
            pending = self._pending.get((symbol, rule_id))
            if pending is not None:
                self._cancel(pending, "ACTION_CANCEL", event_ts)
            return True
        if action_type == "CLOSE":
            ownership = self._ownership.get(symbol)
            if ownership is None or ownership.rule_id != rule_id:
                return True
            if self._cooldown_blocked(state, rule, symbol, "CLOSE"):
                return True
            quantity = ownership.remaining_qty
            requested_lots = action.get("lots")
            if requested_lots is not None:
                requested = Decimal(str(requested_lots))
                if requested > ownership.remaining_qty:
                    self._emit(
                        "INTENT_REJECTED",
                        ts=event_ts,
                        bar_close_ts=event_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={
                            "action": "CLOSE",
                            "error_code": "QUANTITY_EXCEEDS_POSITION",
                            "requested_lots": str(requested),
                            "remaining_qty": str(ownership.remaining_qty),
                        },
                        reason=f"IR 部分平仓 {requested} 手超过当前可平 {ownership.remaining_qty} 手",
                    )
                    return True
                quantity = requested
            self._supersede_rule_intent(symbol, rule_id, event_ts)
            self._create_intent(
                action="CLOSE",
                direction=ownership.direction,
                quantity=quantity,
                symbol=symbol,
                rule_id=rule_id,
                bar=bar,
                tf=tf,
                event_ts=event_ts,
                reason=state.reason,
                contract=ownership.contract,
            )
            return True
        # OPEN
        if state.data_gap:
            self._emit(
                "INTENT_REJECTED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={"action": "OPEN", "error_code": "DATA_GAP"},
                reason="数据缺口禁止开仓",
            )
            return True
        ownership = self._ownership.get(symbol)
        if ownership is not None:
            self._emit(
                "POSITION_HELD_BLOCKED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                payload={
                    "owner_rule": ownership.rule_id,
                    "remaining_qty": str(ownership.remaining_qty),
                },
                reason="同品种已有活动归属，stack=false 不允许加仓/接管",
            )
            return True
        for (pending_symbol, _pending_rule), pending in self._pending.items():
            if pending_symbol == symbol and pending.action == "OPEN":
                self._emit(
                    "POSITION_HELD_BLOCKED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    payload={"pending_rule": pending.rule_id},
                    reason="同品种已有活动 OPEN intent",
                )
                return True
        if self._cooldown_blocked(state, rule, symbol, "OPEN"):
            return True
        quantity = self._open_quantity(action, symbol, bar, tf, event_ts)
        if quantity <= ZERO:
            self._emit(
                "INTENT_REJECTED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={"action": "OPEN", "error_code": "POSITION_SIZE_ZERO"},
                reason="风险预算不足，无法计算开仓手数",
            )
            return True
        self._supersede_rule_intent(symbol, rule_id, event_ts)
        direction = str(action.get("direction") or "LONG")
        stop = action.get("stop")
        take_profit = action.get("take_profit")
        self._create_intent(
            action="OPEN",
            direction=direction,
            quantity=quantity,
            symbol=symbol,
            rule_id=rule_id,
            bar=bar,
            tf=tf,
            event_ts=event_ts,
            reason=state.reason,
            stop=dict(stop) if isinstance(stop, dict) else None,
            take_profit=dict(take_profit) if isinstance(take_profit, dict) else None,
        )
        return True

    def _cooldown_blocked(
        self,
        state: _RuleState,
        rule: dict[str, object],
        symbol: str,
        action: str,
    ) -> bool:
        cooldown = rule.get("cooldown")
        if not isinstance(cooldown, dict):
            return False
        scope = str(cooldown.get("scope") or "entry")
        index = self._exec_bar_index.get(symbol, 0)
        if action == "OPEN" and scope in ("entry", "all"):
            limit = _as_int(cooldown.get("after_open_bars"))
            last = state.cooldown.get("last_open_index")
            return limit > 0 and last is not None and index - last <= limit
        if action == "CLOSE" and scope in ("exit", "all"):
            limit = _as_int(cooldown.get("after_close_bars"))
            last = state.cooldown.get("last_close_index")
            return limit > 0 and last is not None and index - last <= limit
        return False

    def _open_quantity(
        self,
        action: dict[str, object],
        symbol: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
    ) -> Decimal:
        lots = action.get("lots")
        if isinstance(lots, int) and not isinstance(lots, bool):
            return Decimal(_as_int(lots))
        instrument = self._instruments.get(symbol)
        multiplier = Decimal(instrument.multiplier) if instrument is not None else Decimal("1")
        tick_size = Decimal(instrument.tick_size) if instrument is not None else Decimal("1")
        price = Decimal(bar.close)
        stop = action.get("stop")
        if isinstance(stop, dict):
            distance = self._stop_distance(stop, symbol, tf, event_ts, price, tick_size)
        else:
            distance = self._default_stop_distance(symbol, tf, event_ts, price)
        per_lot_risk = distance * multiplier
        if per_lot_risk <= ZERO:
            return Decimal("1")
        budget = self.equity() * self._risk_per_trade_pct
        lots_value = int((budget / per_lot_risk).to_integral_value(rounding=ROUND_FLOOR))
        return Decimal(max(1, lots_value))

    def _stop_distance(
        self,
        stop: Mapping[str, object],
        symbol: str,
        signal_tf: str,
        event_ts: datetime,
        price: Decimal,
        tick_size: Decimal,
    ) -> Decimal:
        kind = str(stop.get("kind") or "")
        if kind == "ATR":
            tf = str(stop.get("tf") or signal_tf)
            period = _as_int(stop.get("period"), 14)
            atr = self._atr_value(symbol, tf, period, event_ts)
            return atr * Decimal(str(stop.get("mult") or 1))
        value = Decimal(str(stop.get("value") or 1))
        if kind == "TICKS":
            return value * tick_size
        if kind == "PERCENT":
            return price * value / Decimal("100")
        return value

    def _take_profit_distance(
        self,
        take_profit: Mapping[str, object],
        *,
        stop_distance: Decimal,
        fill_price: Decimal,
        symbol: str,
        signal_tf: str,
        event_ts: datetime,
        tick_size: Decimal,
    ) -> Decimal:
        """止盈距离：RR = 止损距离 × ratio，其余与 stop 同口径。

        PERCENT 以**成交价**为基准（止盈从实际开仓价起算）；RR 依赖同一动作的
        stop，stop 距离无效（数据不足/未注册）时返回 0，由调用方计入 rejected。
        """
        kind = str(take_profit.get("kind") or "")
        if kind == "RR":
            ratio = as_decimal(take_profit.get("mult"))
            if ratio is None or ratio <= ZERO or stop_distance <= ZERO:
                return ZERO
            return stop_distance * ratio
        if kind in STOP_KINDS:
            return self._stop_distance(take_profit, symbol, signal_tf, event_ts, fill_price, tick_size)
        return ZERO

    def _default_stop_distance(self, symbol: str, tf: str, event_ts: datetime, price: Decimal) -> Decimal:
        atr = self._atr_value(symbol, tf, 14, event_ts)
        return atr if atr > ZERO else price * Decimal("0.01")

    def _atr_value(self, symbol: str, tf: str, period: int, event_ts: datetime) -> Decimal:
        """按 Wilder ATR 计算最近闭合值（开仓动作很少，直接按缓存计算）。"""
        bars = self._closed.get((symbol, tf))
        if not bars:
            return ZERO
        timestamps = self._closed_ts[(symbol, tf)]
        pos = bisect_right(timestamps, event_ts)
        window = bars[max(0, pos - period - 1) : pos]
        if len(window) < 2:
            return ZERO
        trs: list[Decimal] = []
        for previous, current in zip(window, window[1:], strict=False):
            high = Decimal(current.high)
            low = Decimal(current.low)
            prev_close = Decimal(previous.close)
            # sizing/止损距离必须是真实点数：adj bar（ratio 复权）的 TR 按当根
            # bar 的 adj_factor 折算回 raw（跨换月边界的 TR 天然处于新段尺度，
            # 除以当根因子同样成立；真实价/difference 因子恒 1，逐位不变）。
            trs.append(
                max(
                    high - low,
                    abs(high - prev_close),
                    abs(low - prev_close),
                )
                / Decimal(current.adj_factor)
            )
        if not trs:
            return ZERO
        return sum(trs, ZERO) / Decimal(len(trs))

    def _create_intent(
        self,
        *,
        action: str,
        direction: str,
        quantity: Decimal,
        symbol: str,
        rule_id: str,
        bar: Bar,
        tf: str,
        event_ts: datetime,
        reason: str | None,
        stop: dict[str, object] | None = None,
        take_profit: dict[str, object] | None = None,
        contract: str | None = None,
    ) -> None:
        """创建 PENDING intent。

        ``contract`` 显式指定报单合约（换月后 CLOSE 必须平 ownership 所在
        合约，不能跟随新主力信号 bar，否则会把旧仓归属消耗到新合约上）；
        缺省沿用信号 bar 合约，回测虚拟主力仍落 ``{symbol}9999``。
        """
        execution_open_ts = self._next_execution_open(symbol, event_ts, tf)
        # 无下一根执行 bar 时仍创建 intent 以保留完整生命周期；用信号 close 作
        # 占位（不参与撮合），并立即 CANCELLED。
        stored_open_ts = execution_open_ts if execution_open_ts is not None else event_ts
        intent_key = _intent_key(self.instance_id, rule_id, symbol, action, direction, event_ts)
        intent = IrIntent(
            intent_id=f"intent-{intent_key[:16]}",
            intent_key=intent_key,
            rule_id=rule_id,
            symbol=symbol,
            contract=contract or bar.contract or f"{symbol}9999",
            action=action,
            direction=direction,
            quantity=quantity,
            signal_bar_close_ts=event_ts,
            signal_bar_close=Decimal(bar.close),
            signal_timeframe=tf,
            execution_timeframe=self._execution_tf,
            execution_open_ts=stored_open_ts,
            reason=reason,
            stop=dict(stop) if isinstance(stop, dict) else None,
            take_profit=take_profit,
            bar_source=self._bar_sources.get((symbol, tf, bar.ts)),
        )
        self._pending[(symbol, rule_id)] = intent
        self._emit(
            "ACTION_INTENT_CREATED",
            ts=event_ts,
            bar_close_ts=event_ts,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=tf,
            intent=intent,
            payload={
                "action": action,
                "direction": direction,
                "quantity": str(quantity),
                "intent_key": intent_key,
                "execution_open_ts": execution_open_ts,
                "execution_timeframe": self._execution_tf,
                "execution_mode": "next_open",
                **({"protective_order": True} if intent.stop is not None or intent.take_profit is not None else {}),
            },
            reason=reason,
        )
        # 缺 bar：按实际执行 bar 序列找不到下一根即取消（INV-EX-02：不追价、
        # 不静默顺延到第二根）。
        if execution_open_ts is None:
            self._cancel(intent, "EXECUTION_BAR_MISSING", event_ts)

    def _next_execution_open(
        self,
        symbol: str,
        signal_close_ts: datetime,
        signal_timeframe: str | None = None,
    ) -> datetime | None:
        """信号之后紧邻的执行 bar 开盘时刻（按实际 bar 序列，不做分钟整除）。

        必须使用真实执行 bar 的 ``ts`` 序列找最近一根：分钟整除会在午休、
        夜盘、节假日、不连续交易时段产生不存在的开盘时刻，从而误判为
        “缺 bar”或错误顺延。

        C5 P0：1m→1m 时信号 bar 收盘 ``bar.ts+1m`` 就是紧邻下一根执行
        bar 的开盘，必须用 ``>=``；严格 ``>`` 会跳一根到 ``bar.ts+2m``。
        跨周期（15m→1m）与 3m→3m 保持原严格 ``>`` 口径，避免改变既有
        回测/实盘执行时点。找不到下一根返回 ``None``。
        """
        opens = self._exec_open_ts.get(symbol) or []
        immediate_next_bar = signal_timeframe == self._execution_tf == "1m"
        index = bisect_left(opens, signal_close_ts) if immediate_next_bar else bisect_right(opens, signal_close_ts)
        if index >= len(opens):
            return None
        return opens[index]

    def _supersede_rule_intent(
        self,
        symbol: str,
        rule_id: str,
        event_ts: datetime,
        *,
        superseded_by: str = "new_intent",
        reason: str = "反向/新信号取代旧 intent",
    ) -> None:
        pending = self._pending.get((symbol, rule_id))
        if pending is None:
            return
        pending.status = "SUPERSEDED"
        self._drop_pending(pending)
        self._emit(
            "INTENT_SUPERSEDED",
            ts=event_ts,
            bar_close_ts=event_ts,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=pending.signal_timeframe,
            intent=pending,
            payload={"action": pending.action, "superseded_by": superseded_by},
            reason=reason,
        )

    def _cancel_pending_open(
        self,
        symbol: str,
        rule_id: str,
        reason: str,
        event_ts: datetime,
        *,
        timeframe: str | None = None,
    ) -> None:
        """取消本 ``(symbol, rule)`` 的 PENDING OPEN intent（CLOSE 保留）。

        状态机退出/信号失效/数据缺口只让开仓意图失效；已持仓的平仓意图必须
        继续执行（INV-EX-05、设计 §6.3）。``timeframe`` 用于限定同一评估周期
        的信号失效，避免跨周期评估误取消。
        """
        intent = self._pending.get((symbol, rule_id))
        if intent is None or intent.action != "OPEN":
            return
        if timeframe is not None and intent.signal_timeframe != timeframe:
            return
        self._cancel(intent, reason, event_ts)

    def _cancel(self, intent: IrIntent, reason: str, event_ts: datetime) -> None:
        if intent.status != "PENDING":
            return
        intent.status = "CANCELLED"
        self._drop_pending(intent)
        self._cancelled_reasons[reason] = self._cancelled_reasons.get(reason, 0) + 1
        self._emit(
            "INTENT_CANCELLED",
            ts=event_ts,
            bar_close_ts=event_ts,
            symbol=intent.symbol,
            rule_id=intent.rule_id,
            timeframe=intent.signal_timeframe,
            intent=intent,
            severity="WARNING",
            payload={
                "action": intent.action,
                "cancel_reason": reason,
                "execution_open_ts": intent.execution_open_ts,
            },
            reason=reason,
        )
