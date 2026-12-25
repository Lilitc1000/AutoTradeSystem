"""``CodeLiveRuntime`` 的声明动作/请求处理 mixin。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import TYPE_CHECKING

from .....common.instrument_registry import get_instrument
from .....common.market_data_dto import Bar
from .....common.types import ZERO
from .....strategy_sdk import CodeContext, SdkPrivateAccessError, Strategy
from .strategy_live_runtime_helpers import _is_shfe_symbol, _protection_price_error
from .strategy_live_runtime_types import _TF_BY_MINUTES, BAR_SOURCE_MISSING, CLOSE_IN_FLIGHT

if TYPE_CHECKING:
    from .strategy_live_intent_book import LiveIntentBook
    from .strategy_live_runtime_helpers import _SignalRequest
    from .strategy_live_runtime_types import LiveRuntimeSpec


class _CodeRequestsBase:
    spec: LiveRuntimeSpec
    _book: LiveIntentBook
    _symbols: list[str]
    _entrypoint_names: tuple[str, ...]
    _states: dict[tuple[str, str], dict[str, object]]
    _evaluation_tfs: list[str]
    _execution_tf: str
    _decided: dict[tuple[str, str, str], datetime]
    _started: set[tuple[str, str]]
    _ensure_entrypoints: Callable[..., dict[str, Strategy]]
    _bar_sources: Mapping[tuple[str, str, datetime], str]
    _external_positions: set[str]
    _recovering: bool
    _draining: bool
    _live_block_reason: str | None
    _live_block_detail: str | None
    _quote_blocked_detail: dict[tuple[str, str], str | None]
    _emit: Callable[..., None]
    _quote_block_reason: Callable[..., str | None]
    universe_open_denial: Callable[..., str | None]

    @property
    def live_mode(self) -> bool:
        raise NotImplementedError

    _context: Callable[..., CodeContext]


class CodeRequestsMixin(_CodeRequestsBase):
    def _accept_signal_bar(self, bar: Bar, rule_id: str) -> bool:
        """评估门禁 + 去重；返回是否应该调用该规则入口。"""
        if bar.final is not True or bar.provisional or bar.partial:
            return False
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf is None or tf not in self._evaluation_tfs:
            return False
        if rule_id not in self._entrypoint_names:
            return False
        symbol = bar.symbol
        if symbol not in self._symbols:
            return False
        decided_key = (symbol, tf, rule_id)
        previous = self._decided.get(decided_key)
        if previous is not None and bar.ts <= previous:
            return False
        self._decided[decided_key] = bar.ts
        return True

    def _ensure_started(self, rule_id: str, symbol: str, bar: Bar) -> None:
        key = (symbol, rule_id)
        if key in self._started:
            return
        self._started.add(key)
        ctx = self._context(rule_id, symbol, bar)
        try:
            self._ensure_entrypoints()[rule_id].on_start(ctx)
        except SdkPrivateAccessError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单 (symbol,rule) 异常不阻断其他品种
            self._state_error(symbol, rule_id, bar, exc)
            return
        # on_start 只做初始化，不产生交易意图（信号只允许在评估 bar 的 on_bar 产生，
        # 否则 execution_open_ts 可能早于信号收盘，破坏 next_open 语义）。

    def _state_error(self, symbol: str, rule_id: str, bar: Bar, exc: Exception) -> None:
        ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        self._states.setdefault((symbol, rule_id), {})["error_state"] = "ERROR"
        self._emit(
            "STATE_INVALID",
            ts=ts,
            bar_close_ts=ts,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=_TF_BY_MINUTES.get(bar.interval_minutes),
            severity="ERROR",
            payload={"error": type(exc).__name__},
            reason=str(exc)[:200],
        )

    def _handle_requests(
        self,
        requests: Sequence[_SignalRequest],
        symbol: str,
        rule_id: str,
        bar: Bar,
        close_ts: datetime,
    ) -> None:
        """SDK 声明动作 → OrderIntent；所有 ownership/风控门禁仍由父进程执行。"""
        tf = _TF_BY_MINUTES.get(bar.interval_minutes) or self._execution_tf
        ownership = self._book.ownership_for(symbol)
        for request in requests:
            quantity = Decimal("0")
            quantity_mode = "ALL"
            requested_lots: int | None = None
            stop_loss_price: Decimal | None = None
            take_profit_price: Decimal | None = None
            if request.error:
                self._emit(
                    "INTENT_REJECTED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": request.action, "error_code": "ACTION_INVALID"},
                    reason=request.error,
                )
                continue
            if request.action == "CANCEL_ORDER":
                # B-02 P2b：按 client id 撤本实例 resting；PENDING 直接取消，
                # 已挂单只标 cancel_requested_at，由父进程写 CANCEL outbox。
                cancel_status, target = self._book.request_resting_cancel(
                    request.client_order_id,
                    ts=close_ts,
                    reason="ACTION_CANCEL",
                )
                if target is None:
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={
                            "action": "CANCEL_ORDER",
                            "error_code": "RESTING_ORDER_NOT_FOUND",
                            "client_order_id": request.client_order_id,
                        },
                        reason="未找到本实例的 resting 挂单，忽略撤单",
                    )
                elif cancel_status in {"NOT_RESTING", "TERMINAL"}:
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={
                            "action": "CANCEL_ORDER",
                            "error_code": "RESTING_ORDER_NOT_CANCELLABLE",
                            "client_order_id": request.client_order_id,
                        },
                        reason="resting 挂单已终态或不是 resting LIMIT，忽略撤单",
                    )
                continue
            if request.action == "CANCEL":
                self._cancel_request(symbol, rule_id, request.intent_id, close_ts)
                continue
            if request.action not in {"AUTO", "OPEN", "CLOSE", "OPEN_LIMIT"}:
                self._emit(
                    "INTENT_REJECTED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": request.action, "error_code": "ACTION_UNKNOWN"},
                    reason=f"未知动作 {request.action!r}，拒绝创建 intent",
                )
                continue
            if symbol in self._external_positions and ownership is None:
                self._emit(
                    "EXTERNAL_POSITION_BLOCKED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"symbol": symbol},
                    reason="外部持仓默认不接管（adopt_external=false），禁止新开仓",
                )
                continue
            if request.action in {"OPEN", "OPEN_LIMIT"} or (request.action == "AUTO" and ownership is None):
                # 滚动名单信号层门禁：exit-only/blocked/staged/非 active 一律拒绝新开；CLOSE/保护不经过此分支。
                universe_denial = self.universe_open_denial(symbol, bar.ts)
                if universe_denial is not None:
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={
                            "action": request.action,
                            "error_code": universe_denial,
                            "stage": "signal",
                            "gate": "universe",
                        },
                        reason=f"滚动名单门禁：{universe_denial}",
                    )
                    continue
                blocked = self._quote_block_reason(symbol, str(bar.contract or ""))
                if blocked is not None:
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={
                            "action": "OPEN",
                            "error_code": "LIVE_FEED_UNAVAILABLE",
                            "reason_code": blocked,
                            "detail": self._live_block_detail
                            if self._live_block_reason is not None
                            else self._quote_blocked_detail.get((symbol, str(bar.contract or ""))),
                        },
                        reason="行情/交易链路不可用，只允许减仓/保护，禁止新开仓",
                    )
                    continue
                # CTP-C：LIVE 开仓必须能标注 bar 来源；未登记即拒绝，
                # 不允许 NULL bar_source 落库（设计 §7.2）。
                if self.live_mode and self._bar_sources.get((symbol, tf, bar.ts)) is None:
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={
                            "action": "OPEN",
                            "error_code": BAR_SOURCE_MISSING,
                        },
                        reason=("LIVE 开仓 intent 缺少 bar 来源（CTP/TQ 未登记），拒绝创建"),
                    )
                    continue
                if ownership is not None:
                    self._emit(
                        "POSITION_HELD_BLOCKED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        payload={
                            "owner_rule": ownership.rule_id,
                            "remaining_qty": str(ownership.remaining_qty),
                        },
                        reason="同品种已有活动归属，stack=false 不允许加仓/接管",
                    )
                    continue
                if request.direction not in ("LONG", "SHORT"):
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={"action": "OPEN", "error_code": "DIRECTION_INVALID"},
                        reason=f"开仓方向非法：{request.direction!r}",
                    )
                    continue
                is_resting = request.action == "OPEN_LIMIT"
                if is_resting:
                    if request.limit_price is None or request.limit_price <= 0:
                        self._emit(
                            "INTENT_REJECTED",
                            ts=close_ts,
                            bar_close_ts=close_ts,
                            symbol=symbol,
                            rule_id=rule_id,
                            timeframe=tf,
                            severity="WARNING",
                            payload={"action": "OPEN_LIMIT", "error_code": "LIMIT_PRICE_INVALID"},
                            reason="resting LIMIT 需要正的 limit_price",
                        )
                        continue
                    if request.ttl_bars is None or request.ttl_bars <= 0:
                        self._emit(
                            "INTENT_REJECTED",
                            ts=close_ts,
                            bar_close_ts=close_ts,
                            symbol=symbol,
                            rule_id=rule_id,
                            timeframe=tf,
                            severity="WARNING",
                            payload={"action": "OPEN_LIMIT", "error_code": "TTL_INVALID"},
                            reason="resting LIMIT 需要正整数 ttl_bars",
                        )
                        continue
                    if not request.client_order_id:
                        self._emit(
                            "INTENT_REJECTED",
                            ts=close_ts,
                            bar_close_ts=close_ts,
                            symbol=symbol,
                            rule_id=rule_id,
                            timeframe=tf,
                            severity="WARNING",
                            payload={"action": "OPEN_LIMIT", "error_code": "CLIENT_ORDER_ID_MISSING"},
                            reason="resting LIMIT 需要 client_order_id",
                        )
                        continue
                    if self._book.has_client_order_id(request.client_order_id):
                        self._emit(
                            "INTENT_REJECTED",
                            ts=close_ts,
                            bar_close_ts=close_ts,
                            symbol=symbol,
                            rule_id=rule_id,
                            timeframe=tf,
                            severity="WARNING",
                            payload={
                                "action": "OPEN_LIMIT",
                                "error_code": "CLIENT_ORDER_ID_DUPLICATE",
                                "client_order_id": request.client_order_id,
                            },
                            reason="client_order_id 在本实例已使用，拒绝重复挂单",
                        )
                        continue
                action = "OPEN"
                direction = request.direction
                resolved = self._resolve_open_quantity(
                    request,
                    symbol,
                    rule_id,
                    bar,
                    direction,
                    tf,
                    close_ts,
                    reference_price=request.limit_price if is_resting else None,
                )
                if resolved is None:
                    continue
                quantity, quantity_mode, requested_lots = resolved
                stop_loss_price = request.stop_loss
                take_profit_price = request.take_profit
                order_kind = "RESTING_LIMIT" if is_resting else "NEXT_OPEN"
                limit_price = request.limit_price if is_resting else None
                ttl_bars = request.ttl_bars if is_resting else None
                client_order_id = request.client_order_id if is_resting else None
            else:
                # CLOSE / AUTO(已有反向归属)：只平本规则 ownership。
                if ownership is None or ownership.rule_id != rule_id:
                    self._emit(
                        "INTENT_REJECTED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={"action": "CLOSE", "error_code": "NO_POSITION"},
                        reason="没有本规则的活动归属，拒绝平仓 intent",
                    )
                    continue
                if request.action == "AUTO" and ownership.direction == request.direction:
                    self._emit(
                        "POSITION_HELD_BLOCKED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        payload={"owner_rule": ownership.rule_id},
                        reason="同方向已有归属，stack=false 不叠加",
                    )
                    continue
                action = "CLOSE"
                direction = ownership.direction
                remaining = Decimal(ownership.remaining_qty)
                if request.action == "CLOSE" and request.quantity is not None:
                    # B-01：ctx.close(lots=N) 只平 N 手；超过当前归属剩余量
                    # fail-closed，不静默截断/全平（与回测 SignalPipeline 同口径）。
                    if request.quantity <= 0:
                        self._emit(
                            "INTENT_REJECTED",
                            ts=close_ts,
                            bar_close_ts=close_ts,
                            symbol=symbol,
                            rule_id=rule_id,
                            timeframe=tf,
                            severity="WARNING",
                            payload={"action": "CLOSE", "error_code": "CLOSE_QUANTITY_INVALID"},
                            reason="部分平仓手数必须为正整数",
                        )
                        continue
                    if request.quantity > remaining:
                        self._emit(
                            "INTENT_REJECTED",
                            ts=close_ts,
                            bar_close_ts=close_ts,
                            symbol=symbol,
                            rule_id=rule_id,
                            timeframe=tf,
                            severity="WARNING",
                            payload={
                                "action": "CLOSE",
                                "error_code": "QUANTITY_EXCEEDS_POSITION",
                                "requested_lots": str(request.quantity),
                                "remaining_qty": str(remaining),
                            },
                            reason=f"部分平仓 {request.quantity} 手超过当前可平 {remaining} 手",
                        )
                        continue
                    quantity = request.quantity
                    if quantity == remaining:
                        quantity_mode = "ALL"
                        requested_lots = None
                    else:
                        quantity_mode = "FIXED"
                        requested_lots = int(quantity)
                else:
                    quantity = remaining
                    quantity_mode = "ALL"
                    requested_lots = None
                stop_loss_price = None
                take_profit_price = None
                order_kind = "NEXT_OPEN"
                limit_price = None
                ttl_bars = None
                client_order_id = None
            # 换月后新主力 bar 的 contract 与 ownership 不同：CLOSE 必须平
            # ownership 所在合约，否则会把旧仓归属错误消耗到新合约报单上。
            contract = (
                ownership.contract if action == "CLOSE" and ownership is not None else str(bar.contract or "").strip()
            )
            if not contract:
                # C2：live 禁止 {symbol}9999 占位；SHFE 平仓无法拆今昨时必须
                # fail-closed（不建 intent、不下发固定 CLOSE），并留告警事件。
                self._emit(
                    "INTENT_REJECTED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": action, "error_code": "CONTRACT_MISSING"},
                    reason=(
                        "SHFE 平仓行情缺少合约代码，无法拆今昨，fail-closed 取消"
                        if action == "CLOSE" and _is_shfe_symbol(symbol)
                        else "行情缺少合约代码，禁止用 9999 占位报单"
                    ),
                )
                continue
            if (self._recovering or self._draining) and action == "OPEN":
                error_code = "RECOVERY_OPEN_BLOCKED" if self._recovering else "DRAINING_OPEN_BLOCKED"
                reason_text = (
                    "恢复模式只允许保护性平仓，禁止新开仓"
                    if self._recovering
                    else "实例正在 DRAINING，只允许减仓/保护，禁止新开仓"
                )
                self._emit(
                    "INTENT_REJECTED",
                    ts=close_ts,
                    bar_close_ts=close_ts,
                    symbol=symbol,
                    rule_id=rule_id,
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": "OPEN", "error_code": error_code},
                    reason=reason_text,
                )
                continue
            if action == "OPEN":
                # 同 symbol 只允许一个活动 OPEN（与 strategy_order_intents
                # 活动唯一索引 / max_open_per_symbol=1 对齐），**同 rule 的
                # PENDING 也不得被新信号 SUPERSEDED**：1m→1m 时每根信号都
                # 会命中上一根留下的 PENDING，supersede 会让窗口永远追不上
                # （C5 P0）。必须等待执行窗口完成（PENDING→EXECUTING）或
                # 成交/取消后再由下一根信号重新评估。
                owner_intent = self._book.active_open(symbol)
                if owner_intent is not None:
                    if owner_intent.rule_id != rule_id:
                        reason_text = "同品种已有其他规则的活动 OPEN intent，不重复开仓"
                    elif owner_intent.status == "PENDING":
                        reason_text = "本规则已有待执行的 OPEN intent，等待执行窗口完成"
                    else:
                        reason_text = "本规则已有执行中的 OPEN intent，不重复开仓"
                    self._emit(
                        "POSITION_HELD_BLOCKED",
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        payload={
                            "owner_rule": owner_intent.rule_id,
                            "owner_intent_key": owner_intent.intent_key,
                            "owner_status": owner_intent.status,
                        },
                        reason=reason_text,
                    )
                    continue
            if action == "CLOSE":
                # 同 (instance,symbol,CLOSE,account) 只允许一个活动 intent：
                # 旧 CLOSE 处于 PENDING/EXECUTING/UNKNOWN 时再建新 CLOSE 会
                # SUPERSEDE 已发单的旧 intent 并重复平仓，必须显式阻断。
                owner_close = self._book.active_close(symbol)
                if owner_close is not None:
                    self._emit(
                        CLOSE_IN_FLIGHT,
                        ts=close_ts,
                        bar_close_ts=close_ts,
                        symbol=symbol,
                        rule_id=rule_id,
                        timeframe=tf,
                        severity="WARNING",
                        payload={
                            "action": "CLOSE",
                            "owner_rule": owner_close.rule_id,
                            "owner_intent_key": owner_close.intent_key,
                            "owner_status": owner_close.status,
                        },
                        reason="同品种已有活动平仓 intent，不重复平仓",
                    )
                    continue
            self._book.create(
                rule_id=rule_id,
                symbol=symbol,
                contract=contract,
                action=action,
                direction=direction,
                quantity=quantity,
                quantity_mode=quantity_mode,
                requested_lots=requested_lots,
                signal_bar_close_ts=close_ts,
                signal_bar_close=Decimal(bar.close),
                signal_timeframe=tf,
                reason=request.reason or None,
                stop_loss_price=stop_loss_price,
                take_profit_price=take_profit_price,
                bar_source=self._bar_sources.get((symbol, tf, bar.ts)),
                order_kind=order_kind,
                limit_price=limit_price,
                ttl_bars=ttl_bars,
                client_order_id=client_order_id,
            )

    def _resolve_open_quantity(
        self,
        request: _SignalRequest,
        symbol: str,
        rule_id: str,
        bar: Bar,
        direction: str,
        tf: str,
        close_ts: datetime,
        *,
        reference_price: Decimal | None = None,
    ) -> tuple[Decimal, str, int | None] | None:
        """解析 CODE ``ctx.open``/``ctx.open_limit`` 的 lots/保护价，返回 (手数, 模式, 固定手数)。

        - ``lots`` 为整数 → ``FIXED``；``"risk"`` → 用 ``stop_loss`` 距离与
          品种乘数按 ``initial_capital × risk_per_trade_pct`` 计算 ``RISK``；
        - 不支持/无法计算时写 ``INTENT_REJECTED`` 并返回 ``None``，**绝不**
          静默回退 1 手（C3 review P0）；
        - 止损/止盈为绝对价格，方向必须优于信号收盘价，否则拒绝开仓，
          避免成交后保护单立即触发。
        """
        # resting LIMIT 用用户限价代替信号收盘价做保护价/风险预算 sizing；
        # 避免限价远离收盘时仍按旧收盘价算手数或错误接受保护价。
        close = Decimal(reference_price) if reference_price is not None else Decimal(bar.close)

        def reject(error_code: str, reason: str) -> None:
            self._emit(
                "INTENT_REJECTED",
                ts=close_ts,
                bar_close_ts=close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={"action": "OPEN", "error_code": error_code},
                reason=reason,
            )

        protection_error = _protection_price_error(request.stop_loss, request.take_profit, direction, close)
        if protection_error is not None:
            reject("PROTECTION_INVALID", protection_error)
            return None

        lots: object = request.lots if request.lots is not None else "risk"
        if isinstance(lots, bool):
            reject("LOTS_INVALID", "lots 只支持 'risk' 或正整数")
            return None
        if isinstance(lots, int):
            if lots <= 0:
                reject("LOTS_INVALID", "lots 必须为正整数")
                return None
            return Decimal(lots), "FIXED", lots
        if not (isinstance(lots, str) and lots.strip().lower() == "risk"):
            reject("LOTS_INVALID", "lots 只支持 'risk' 或正整数")
            return None
        stop_loss = request.stop_loss
        if stop_loss is None:
            reject(
                "LOTS_RISK_UNSUPPORTED",
                "lots='risk' 需要同时提供 stop_loss 才能按风险预算计算手数",
            )
            return None
        try:
            instrument = get_instrument(symbol, bar.contract or None)
        except KeyError:
            reject(
                "RISK_INSTRUMENT_MISSING",
                f"品种 {symbol!r} 缺少乘数元数据，无法计算风险手数",
            )
            return None
        per_lot_risk = abs(close - stop_loss) * Decimal(instrument.multiplier)
        if per_lot_risk <= ZERO:
            reject("POSITION_SIZE_ZERO", "止损距离为 0，无法计算风险手数")
            return None
        risk_pct = Decimal(self.spec.risk_per_trade_pct)
        if risk_pct <= ZERO:
            reject("RISK_BUDGET_INVALID", "risk_per_trade_pct 必须为正")
            return None
        budget = Decimal(self.spec.initial_capital) * risk_pct
        lots_value = int((budget / per_lot_risk).to_integral_value(rounding=ROUND_FLOOR))
        return Decimal(max(1, lots_value)), "RISK", None

    def _cancel_request(
        self,
        symbol: str,
        rule_id: str,
        intent_id: str | None,
        ts: datetime,
    ) -> None:
        """SDK ``cancel``：只取消本规则本品种的 PENDING intent。"""
        target = None
        for intent in self._book.pending_intents:
            if intent.symbol != symbol or intent.rule_id != rule_id:
                continue
            if intent_id is not None and intent.intent_id != intent_id:
                continue
            target = intent
            break
        if target is None:
            self._emit(
                "INTENT_REJECTED",
                ts=ts,
                bar_close_ts=ts,
                symbol=symbol,
                rule_id=rule_id,
                severity="WARNING",
                payload={"action": "CANCEL", "error_code": "NO_PENDING_INTENT"},
                reason="没有可取消的 PENDING intent",
            )
            return
        self._book.cancel(target.intent_key, "ACTION_CANCEL", ts)
