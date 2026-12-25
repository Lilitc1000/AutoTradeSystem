"""CODE live 运行时的 intent book。

存储/只读投影/create/执行窗口/过期与状态内部操作；成交与订单回执拆到
``strategy_live_intent_fills`` / ``strategy_live_intent_orders`` mixin。
行为与拆分前 ``LiveIntentBook`` 逐字等价。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from .....common.market_data_dto import Bar
from ....domain.strategy_contract import timeframe_minutes
from ....infrastructure.market_data.bar_aggregation import next_interval_open
from .strategy_ir_helpers import _bar_close_ts, _intent_key
from .strategy_live_intent_fills import LiveIntentFillsMixin
from .strategy_live_intent_orders import LiveIntentOrdersMixin
from .strategy_live_runtime_types import (
    ACTIVE_INTENT_STATUSES,
    LateFill,
    LiveIntent,
    OwnershipView,
    _BookEntry,
    _ExternalCloseLedger,
    _OrderLegs,
    _OwnershipState,
)


class LiveIntentBook(LiveIntentFillsMixin, LiveIntentOrdersMixin):
    """CODE 路径的 intent 生命周期（单根窗口/去重/ownership/FLAT 释放）。

    IR 路径已经由 ``IrRuntime`` 内置同一语义；本类只服务 CODE，避免两套
    运行时共用内部私有属性。所有状态变化都通过 ``emit`` 回调写事件。

    跨 rule 语义（与 ``strategy_order_intents`` 活动唯一索引
    ``(instance_id, symbol, action, account)`` 对齐）：

    - ``_active`` 只按 ``(symbol, rule_id)`` 记录每条规则自己的活动 intent，
      新信号只会取代**同规则**旧 intent（``SUPERSEDED``）；
    - 同 symbol **跨 rule** 的 OPEN 唯一性由 ``active_open(symbol)`` 提供，
      调用方（``CodeLiveRuntime``）在创建 OPEN 前检查；不同 rule 不得同时
      持有活动 OPEN，否则持久化会撞唯一索引、真实柜面会重复开仓。
    """

    # 与 DB 活动唯一索引的 status 集合一致（含 UNKNOWN，恢复期不可信任时
    # 仍应阻止新 OPEN/CLOSE，避免撞索引/重复开平仓）。赋值右侧解析到模块
    # 常量（类命名空间此时尚未定义同名属性），保持单一来源。
    ACTIVE_INTENT_STATUSES: tuple[str, ...] = ACTIVE_INTENT_STATUSES

    def __init__(
        self,
        *,
        instance_id: str,
        account_id: int | None,
        execution_timeframe: str,
        execution_opens: Mapping[str, Sequence[datetime]],
        emit: Callable[..., None],
    ) -> None:
        self.instance_id = instance_id
        self.account_id = account_id
        self.execution_timeframe = execution_timeframe
        self._exec_minutes = timeframe_minutes(execution_timeframe)
        self._exec_opens = {symbol: list(opens) for symbol, opens in execution_opens.items()}
        self._exec_close_ts = {
            symbol: {ts + timedelta(minutes=self._exec_minutes) for ts in opens}
            for symbol, opens in self._exec_opens.items()
        }
        self._emit = emit
        self._entries: dict[str, _BookEntry] = {}
        self._active: dict[tuple[str, str], str] = {}
        self._ownership: dict[str, _OwnershipState] = {}
        self._released_ownership: list[OwnershipView] = []
        self._filled_qty: dict[str, Decimal] = {}
        # 订单身份映射（一个 intent 可能拆多条报单，见 SHFE 平今/平昨）。
        self._order_legs: dict[str, _OrderLegs] = {}
        self._order_intent: dict[str, str] = {}
        self._order_ack_at: dict[str, datetime] = {}
        self._late_fills: list[LateFill] = []
        self._live = False
        self._revisions: dict[str, int] = {}
        self._delivered: dict[str, int] = {}
        self._cancelled_reasons: dict[str, int] = {}
        # R-23.4：外部/手工平仓成交去重（按 order_id 累计量，进程内有界）。
        self._external_close = _ExternalCloseLedger()

    def enable_live(self) -> None:
        self._live = True

    @property
    def released_ownership(self) -> tuple[OwnershipView, ...]:
        return tuple(self._released_ownership)

    # ---- 只读 ----
    @property
    def intents(self) -> tuple[LiveIntent, ...]:
        return tuple(entry.intent for entry in self._entries.values())

    @property
    def pending_intents(self) -> tuple[LiveIntent, ...]:
        return tuple(entry.intent for entry in self._entries.values() if entry.intent.status == "PENDING")

    @property
    def ownership_view(self) -> dict[str, OwnershipView]:
        return {
            symbol: OwnershipView(
                symbol=item.symbol,
                contract=item.contract,
                rule_id=item.rule_id,
                direction=item.direction,
                opened_qty=item.opened_qty,
                remaining_qty=item.remaining_qty,
                acquired_at=item.acquired_at,
            )
            for symbol, item in self._ownership.items()
        }

    @property
    def cancelled_reasons(self) -> dict[str, int]:
        return dict(self._cancelled_reasons)

    def drain_intents(self) -> list[LiveIntent]:
        changed: list[LiveIntent] = []
        for key, entry in self._entries.items():
            revision = self._revisions.get(key, 0)
            if self._delivered.get(key) == revision:
                continue
            changed.append(entry.intent)
            self._delivered[key] = revision
        return changed

    def ownership_for(self, symbol: str) -> OwnershipView | None:
        item = self._ownership.get(symbol)
        if item is None:
            return None
        return OwnershipView(
            symbol=item.symbol,
            contract=item.contract,
            rule_id=item.rule_id,
            direction=item.direction,
            opened_qty=item.opened_qty,
            remaining_qty=item.remaining_qty,
            acquired_at=item.acquired_at,
        )

    def active_open(self, symbol: str) -> LiveIntent | None:
        """返回同 symbol 任意 rule 的活动 OPEN intent（跨 rule 唯一性检查）。

        ``PENDING``/``EXECUTING``/``UNKNOWN`` 都算活动态；不同 rule 不得并存，
        同 rule 的重复信号由 ``create`` 的 SUPERSEDED 语义处理。
        """
        for entry in self._entries.values():
            intent = entry.intent
            if intent.symbol != symbol or intent.action != "OPEN":
                continue
            if intent.status in self.ACTIVE_INTENT_STATUSES:
                return intent
        return None

    def active_close(self, symbol: str, *, exclude_key: str | None = None) -> LiveIntent | None:
        """同 symbol 任意 rule 的活动 CLOSE intent（含 UNKNOWN，防重复平仓）。

        与 :meth:`active_open` 同一活动状态集合；``exclude_key`` 供执行窗口
        排除自身。调用方在创建 CLOSE 与执行 CLOSE 前都必须先查。
        """
        for entry in self._entries.values():
            intent = entry.intent
            if intent.symbol != symbol or intent.action != "CLOSE":
                continue
            if intent.status not in self.ACTIVE_INTENT_STATUSES:
                continue
            if exclude_key is not None and intent.intent_key == exclude_key:
                continue
            return intent
        return None

    # ---- 写入 ----
    def create(
        self,
        *,
        rule_id: str,
        symbol: str,
        contract: str,
        action: str,
        direction: str,
        quantity: Decimal,
        quantity_mode: str | None = None,
        requested_lots: int | None = None,
        signal_bar_close_ts: datetime,
        signal_bar_close: Decimal,
        signal_timeframe: str,
        reason: str | None,
        stop_loss_price: Decimal | None = None,
        take_profit_price: Decimal | None = None,
        bar_source: str | None = None,
        order_kind: str = "NEXT_OPEN",
        limit_price: Decimal | None = None,
        ttl_bars: int | None = None,
        client_order_id: str | None = None,
    ) -> LiveIntent:
        """创建 intent；``intent_key`` 重复直接返回既有记录（不重复发单）。

        ``bar_source`` 是产生该 intent 的 bar 来源（CTP-C），随 intent 落库；
        缺省 None 只服务回测/直接驱动，不改变原有幂等语义。
        """
        base_key = _intent_key(
            self.instance_id,
            rule_id,
            symbol,
            action,
            direction,
            signal_bar_close_ts,
        )
        if order_kind not in {"NEXT_OPEN", "RESTING_LIMIT"}:
            raise ValueError(f"未知 order_kind: {order_kind!r}")
        if order_kind == "RESTING_LIMIT":
            if (
                action != "OPEN"
                or limit_price is None
                or limit_price <= 0
                or ttl_bars is None
                or ttl_bars <= 0
                or not client_order_id
            ):
                raise ValueError("RESTING_LIMIT 需要 OPEN/正 limit_price/正 ttl_bars/client_order_id")
            import hashlib

            key = hashlib.sha256(f"{base_key}|{client_order_id}".encode()).hexdigest()
        else:
            key = base_key
        existing = self._entries.get(key)
        if existing is not None:
            return existing.intent
        active_key = self._active.get((symbol, rule_id))
        if active_key is not None and active_key != key:
            self._transition(active_key, "SUPERSEDED", "新信号取代旧 intent", signal_bar_close_ts)
        execution_open_ts = self.next_execution_open(symbol, signal_bar_close_ts, signal_timeframe)
        intent = LiveIntent(
            intent_id=f"intent-{key[:16]}",
            intent_key=key,
            instance_id=self.instance_id,
            account_id=self.account_id,
            rule_id=rule_id,
            symbol=symbol,
            contract=contract,
            action=action,
            direction=direction,
            quantity=Decimal(quantity),
            quantity_mode=quantity_mode or ("RISK" if action == "OPEN" else "ALL"),
            requested_lots=requested_lots,
            signal_bar_close_ts=signal_bar_close_ts,
            signal_bar_close=Decimal(signal_bar_close),
            signal_timeframe=signal_timeframe,
            execution_timeframe=self.execution_timeframe,
            execution_open_ts=execution_open_ts or signal_bar_close_ts,
            status="PENDING",
            reason=reason,
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
            bar_source=bar_source,
            order_kind=order_kind,
            limit_price=limit_price,
            ttl_bars=ttl_bars,
            ttl_remaining=ttl_bars if order_kind == "RESTING_LIMIT" else None,
            client_order_id=client_order_id,
        )
        self._entries[key] = _BookEntry(intent=intent)
        self._active[(symbol, rule_id)] = key
        self._touch(intent)
        self._emit(
            "ACTION_INTENT_CREATED",
            ts=signal_bar_close_ts,
            bar_close_ts=signal_bar_close_ts,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=signal_timeframe,
            payload={
                "action": action,
                "direction": direction,
                "quantity": str(quantity),
                "quantity_mode": intent.quantity_mode,
                "requested_lots": intent.requested_lots,
                "stop_loss_price": (str(stop_loss_price) if stop_loss_price is not None else None),
                "take_profit_price": (str(take_profit_price) if take_profit_price is not None else None),
                "intent_key": key,
                "execution_open_ts": execution_open_ts,
                "execution_timeframe": self.execution_timeframe,
                "execution_mode": "resting_limit" if order_kind == "RESTING_LIMIT" else "next_open",
                **(
                    {
                        "order_kind": order_kind,
                        "limit_price": (str(limit_price) if limit_price is not None else None),
                        "ttl_bars": ttl_bars,
                        "client_order_id": client_order_id,
                    }
                    if order_kind == "RESTING_LIMIT"
                    else {}
                ),
            },
            reason=reason,
            intent=intent,
        )
        if execution_open_ts is None:
            self.cancel(key, "EXECUTION_BAR_MISSING", signal_bar_close_ts)
        return self._entries[key].intent

    def next_execution_open(
        self,
        symbol: str,
        signal_close_ts: datetime,
        signal_timeframe: str | None = None,
    ) -> datetime | None:
        """紧邻信号收盘的执行 bar 开盘；1m→1m 用 ``>=`` 不跳根。"""
        opens = self._exec_opens.get(symbol) or []
        immediate_next_bar = signal_timeframe == self.execution_timeframe == "1m"
        index = bisect_left(opens, signal_close_ts) if immediate_next_bar else bisect_right(opens, signal_close_ts)
        if index < len(opens):
            return opens[index]
        if not self._live:
            return None
        return next_interval_open(
            symbol,
            signal_close_ts,
            self._exec_minutes,
            inclusive=immediate_next_bar,
        )

    def executable(self, symbol: str, ts: datetime) -> list[LiveIntent]:
        """返回本执行窗口内的 PENDING intent（交给 sandbox executor）。"""
        out: list[LiveIntent] = []
        for entry in self._entries.values():
            intent = entry.intent
            if intent.symbol != symbol or intent.status != "PENDING":
                continue
            if intent.execution_open_ts != ts:
                continue
            entry.handed_at = ts
            out.append(intent)
        return out

    def execution_window(
        self,
        symbol: str,
        bar: Bar,
        *,
        blocked: Callable[[LiveIntent], str | None] | None = None,
    ) -> list[LiveIntent]:
        """生产 SIM 执行窗口：校验后 PENDING → EXECUTING（不撮合）。

        同一个 ``(symbol, ts)`` 由调用方保证只处理一次；这里再按窗口精确
        匹配，错过/早于信号/不可交易的 intent 立即取消，不产生命令。
        """
        out: list[LiveIntent] = []
        for key, entry in list(self._entries.items()):
            intent = entry.intent
            if intent.symbol != symbol or intent.status != "PENDING":
                continue
            if intent.execution_open_ts < bar.ts:
                self.cancel(key, "EXECUTION_BAR_MISSING", _bar_close_ts(bar))
                continue
            if intent.execution_open_ts != bar.ts:
                continue
            if bar.ts < intent.signal_bar_close_ts:
                self.cancel(key, "EXECUTION_BEFORE_SIGNAL", _bar_close_ts(bar))
                continue
            reason = blocked(intent) if blocked is not None else None
            if reason is not None:
                self.cancel(key, reason, _bar_close_ts(bar))
                continue
            entry.handed_at = bar.ts
            intent = self._set_status(intent, "EXECUTING")
            self._emit(
                "INTENT_EXECUTING",
                ts=_bar_close_ts(bar),
                bar_close_ts=_bar_close_ts(bar),
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                payload={
                    "action": intent.action,
                    "direction": intent.direction,
                    "quantity": str(intent.quantity),
                    "limit_price": str(
                        intent.limit_price
                        if intent.order_kind == "RESTING_LIMIT" and intent.limit_price is not None
                        else bar.open
                    ),
                    "execution_open_ts": bar.ts,
                    "execution_price_source": "execution_bar_open",
                    "intent_key": intent.intent_key,
                },
                reason=intent.reason,
                intent=intent,
            )
            out.append(intent)
        return out

    def expire(self, event_ts: datetime, *, cancel_at_deadline: bool = True) -> None:
        """窗口结束仍无成交/拒绝回执 → 取消（不延到第二根）。

        live 模式在 ``execution_open_ts + 执行周期`` 这一刻仍要留给执行窗口
        （final bar 收盘后才到达），因此 ``cancel_at_deadline=False``。
        """
        for key, entry in list(self._entries.items()):
            intent = entry.intent
            if intent.status != "PENDING":
                continue
            deadline = intent.execution_open_ts + timedelta(minutes=self._exec_minutes)
            if deadline > event_ts:
                continue
            if deadline == event_ts and (
                not cancel_at_deadline or event_ts in self._exec_close_ts.get(intent.symbol, set())
            ):
                # 同一时刻的执行 bar 会先被 executable 处理，留给执行窗口。
                continue
            reason = "EXECUTION_WINDOW_MISSED" if entry.handed_at is not None else "EXECUTION_BAR_MISSING"
            self.cancel(key, reason, event_ts)

    # ---- B-02 P2b：resting LIMIT ----
    def has_client_order_id(self, client_order_id: str) -> bool:
        return any(entry.intent.client_order_id == client_order_id for entry in self._entries.values())

    def resting_cancel_requests(self) -> tuple[LiveIntent, ...]:
        """待向柜台发撤单的活动 resting（已设置 cancel_requested_at）。"""
        return tuple(
            entry.intent
            for entry in self._entries.values()
            if entry.intent.order_kind == "RESTING_LIMIT"
            and entry.intent.status in {"EXECUTING", "UNKNOWN"}
            and entry.intent.cancel_requested_at is not None
        )

    def request_resting_cancel(
        self,
        client_order_id: str | None,
        *,
        ts: datetime,
        reason: str = "ACTION_CANCEL",
    ) -> tuple[str, LiveIntent | None]:
        """按 client id 请求撤单；PENDING 直接 CANCELLED，已挂单只标记请求。"""
        if not client_order_id:
            return "NOT_FOUND", None
        target = next(
            (entry.intent for entry in self._entries.values() if entry.intent.client_order_id == client_order_id),
            None,
        )
        if target is None:
            return "NOT_FOUND", None
        if target.order_kind != "RESTING_LIMIT":
            return "NOT_RESTING", target
        if target.status == "PENDING":
            return "CANCELLED", self.cancel(target.intent_key, reason, ts)
        if target.status in {"EXECUTING", "UNKNOWN"}:
            if target.cancel_requested_at is not None:
                return "ALREADY_REQUESTED", target
            updated = replace(target, cancel_requested_at=ts, cancel_request_reason=reason)
            self._entries[target.intent_key] = replace(self._entries[target.intent_key], intent=updated)
            self._touch(updated)
            self._emit(
                "RESTING_CANCEL_REQUESTED",
                ts=ts,
                bar_close_ts=ts,
                symbol=updated.symbol,
                rule_id=updated.rule_id,
                timeframe=updated.signal_timeframe,
                severity="WARNING",
                payload={
                    "client_order_id": client_order_id,
                    "reason": reason,
                    "order_ids": updated.order_ids,
                    "ttl_remaining": updated.ttl_remaining,
                },
                reason=reason,
                intent=updated,
            )
            return "CANCEL_REQUESTED", updated
        return "TERMINAL", target

    def tick_resting(self, symbol: str, ts: datetime) -> bool:
        """执行 bar 开始前扣 TTL；归零只设 cancel_requested_at，不伪造终态。"""
        changed = False
        for entry in list(self._entries.values()):
            intent = entry.intent
            if intent.symbol != symbol or intent.order_kind != "RESTING_LIMIT":
                continue
            if intent.status not in {"EXECUTING", "UNKNOWN"} or intent.cancel_requested_at is not None:
                continue
            if intent.ttl_remaining is None or intent.execution_open_ts >= ts:
                continue
            remaining = max(0, intent.ttl_remaining - 1)
            updated = replace(intent, ttl_remaining=remaining)
            if remaining == 0:
                updated = replace(updated, cancel_requested_at=ts)
            self._entries[intent.intent_key] = replace(entry, intent=updated)
            self._touch(updated)
            changed = True
            if remaining == 0:
                self._emit(
                    "RESTING_EXPIRED",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=updated.symbol,
                    rule_id=updated.rule_id,
                    timeframe=updated.signal_timeframe,
                    severity="WARNING",
                    payload={
                        "client_order_id": updated.client_order_id,
                        "ttl_bars": updated.ttl_bars,
                        "order_ids": updated.order_ids,
                    },
                    reason="RESTING_TTL_EXPIRED",
                    intent=updated,
                )
        return changed

    def request_resting_cancel_scope(
        self,
        *,
        ts: datetime,
        reason: str,
        symbols: set[str] | frozenset[str] | None = None,
    ) -> bool:
        """换月/DRAINING：取消范围内未提交 resting；已挂单写撤单请求。"""
        changed = False
        for entry in list(self._entries.values()):
            intent = entry.intent
            if intent.order_kind != "RESTING_LIMIT":
                continue
            if symbols is not None and intent.symbol not in symbols:
                continue
            if intent.status == "PENDING":
                self.cancel(intent.intent_key, reason, ts)
                changed = True
                continue
            if intent.status in {"EXECUTING", "UNKNOWN"} and intent.cancel_requested_at is None:
                updated = replace(intent, cancel_requested_at=ts, cancel_request_reason=reason)
                self._entries[intent.intent_key] = replace(entry, intent=updated)
                self._touch(updated)
                changed = True
                self._emit(
                    "RESTING_CANCEL_REQUESTED",
                    ts=ts,
                    bar_close_ts=ts,
                    symbol=updated.symbol,
                    rule_id=updated.rule_id,
                    timeframe=updated.signal_timeframe,
                    severity="WARNING",
                    payload={
                        "client_order_id": updated.client_order_id,
                        "reason": reason,
                        "order_ids": updated.order_ids,
                    },
                    reason=reason,
                    intent=updated,
                )
        return changed

    # ---- 内部 ----
    def _set_status(
        self,
        intent: LiveIntent,
        status: str,
        *,
        cancel_reason: str | None = None,
        error_code: str | None = None,
    ) -> LiveIntent:
        updated = replace(
            intent,
            status=status,
            cancel_reason=cancel_reason,
            error_code=error_code,
        )
        self._entries[intent.intent_key] = replace(self._entries[intent.intent_key], intent=updated)
        self._touch(updated)
        return updated

    def _transition(self, intent_key: str, status: str, reason: str, ts: datetime) -> None:
        entry = self._entries.get(intent_key)
        if entry is None or entry.intent.status != "PENDING":
            return
        updated = self._set_status(entry.intent, status)
        self._active.pop((updated.symbol, updated.rule_id), None)
        self._emit(
            "INTENT_SUPERSEDED",
            ts=ts,
            bar_close_ts=ts,
            symbol=updated.symbol,
            rule_id=updated.rule_id,
            timeframe=updated.signal_timeframe,
            payload={"action": updated.action, "superseded_by": "new_intent"},
            reason=reason,
            intent=updated,
        )

    def _touch(self, intent: LiveIntent) -> None:
        self._revisions[intent.intent_key] = self._revisions.get(intent.intent_key, 0) + 1
