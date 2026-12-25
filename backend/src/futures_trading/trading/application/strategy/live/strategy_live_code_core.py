"""CODE live 运行时的 ``CodeLiveRuntime`` 核心。

构造/公开只读 API/事件写入留在这里；门控、bar、成交、请求、沙箱与保护单
分别在 ``strategy_live_code_*`` mixin。行为与拆分前逐字等价。
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from .....common.instrument_registry import get_instrument
from .....common.market_data_dto import Bar
from .....strategy_sdk import CodeContext, IndicatorValue, InstrumentView, MembershipView, Strategy
from ....domain.strategy_contract import StrategyContractViolation
from ....domain.universe import (
    REASON_ENTRY_BLOCKED,
    REASON_EXIT_ONLY,
    LiveUniverse,
)
from .strategy_indicator_cache import IndicatorCacheMixin
from .strategy_ir_types import IrEvent
from .strategy_live_code_bars import CodeBarsMixin
from .strategy_live_code_context import _CodeContextAccess
from .strategy_live_code_fills import CodeFillsMixin
from .strategy_live_code_gate import CodeGateMixin
from .strategy_live_code_protective import CodeProtectiveMixin
from .strategy_live_code_requests import CodeRequestsMixin
from .strategy_live_code_sandbox import LIVE_CODE_EVENT_TIMEOUT_SECONDS, CodeSandboxMixin
from .strategy_live_intent_book import LiveIntentBook
from .strategy_live_runtime_helpers import _local_bar, _plan_symbols, _resolved_params, _runtime_list, _runtime_text
from .strategy_live_runtime_types import (
    BAR_REJECT_FINAL_MISSING,
    BAR_REJECT_PARTIAL,
    BAR_REJECT_PROVISIONAL,
    LIVE_KIND_CODE,
    LiveIntent,
    LiveRuntimeSpec,
    OwnershipView,
)
from .strategy_live_universe import LiveUniverseGateMixin


class CodeLiveRuntime(
    LiveUniverseGateMixin,
    IndicatorCacheMixin,
    CodeGateMixin,
    CodeBarsMixin,
    CodeFillsMixin,
    CodeRequestsMixin,
    CodeProtectiveMixin,
    CodeSandboxMixin,
):
    """CODE 版 replay/sandbox 运行时：只产 OrderIntent，不撮合、不写网络。

    CODE 的评估时点来自实例 ``runtime_config.evaluation_timeframes``（创建时
    从 PLAN 复制），不解析 PLAN 产生信号。每个 ``(symbol, rule)`` 使用独立
    入口类实例与 state；代码异常只影响该 (symbol, rule)。
    """

    def __init__(
        self,
        spec: LiveRuntimeSpec,
        *,
        bars: Mapping[tuple[str, str], Sequence[Bar]],
        universe: LiveUniverse | None = None,
    ) -> None:
        if spec.code is None:
            raise StrategyContractViolation("CODE_INVALID", "CODE 运行时缺少策略源码", instance_id=spec.instance_id)
        self.spec = spec
        # C5：执行窗口索引与入口 bar 必须同一时序口径（本地 naive）。
        self._bars = {key: [_local_bar(bar) for bar in value] for key, value in bars.items()}
        # auto：符号集合只来自 membership state / UniverseGate（不回读 universe.symbols）；static 不变。
        self._symbols = list(universe.subscribed) if universe is not None else _plan_symbols(spec.plan)
        self._execution_tf = _runtime_text(spec.runtime_config, "execution_timeframe", "execution")
        self._evaluation_tfs = _runtime_list(spec.runtime_config, "evaluation_timeframes", "evaluation")
        execution_opens: dict[str, list[datetime]] = {}
        for (symbol, tf), items in self._bars.items():
            if tf == self._execution_tf:
                execution_opens[symbol] = sorted({bar.ts for bar in items})
        self._book = LiveIntentBook(
            instance_id=spec.instance_id,
            account_id=spec.account_id,
            execution_timeframe=self._execution_tf,
            execution_opens=execution_opens,
            emit=self._emit,
        )
        # 父进程默认不加载用户代码；同步 replay 惰性加载，生产 SIM
        # 由 bwrap worker 执行（``start_code_sandbox``）。入口 key 来自版本
        # 快照，未加载前也能回答 ``rules_for_timeframe``。
        self._entrypoints: dict[str, Strategy] | None = None
        self._entrypoint_names = tuple(str(rule) for rule in spec.code_entrypoints)
        self._sandbox: Any | None = None
        self._sandbox_timeout = LIVE_CODE_EVENT_TIMEOUT_SECONDS
        self._params = _resolved_params(spec.params, spec.params_schema)
        self._states: dict[tuple[str, str], dict[str, object]] = {}
        self._closed: dict[tuple[str, int], list[Bar]] = {}
        self._decided: dict[tuple[str, str, str], datetime] = {}
        # SDK 指标缓存：同一闭合 bar 重复调用不重复演进状态（与 IR 同源）。
        self._indicator_states: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], dict[str, object]] = {}
        self._indicator_prev: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], Decimal] = {}
        self._indicator_cache: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], IndicatorValue] = {}
        self._started: set[tuple[str, str]] = set()
        self._logs: list[tuple[str, str, datetime]] = []
        self._events: list[IrEvent] = []
        self._event_cursor = 0
        self._seq = 0
        self._watermark: datetime | None = None
        self._recovering = False
        self._live = False
        self._draining = False
        self._external_positions: set[str] = set()
        self._live_exec_seen: set[tuple[str, datetime]] = set()
        self._rejected_bars: dict[str, int] = {
            BAR_REJECT_FINAL_MISSING: 0,
            BAR_REJECT_PROVISIONAL: 0,
            BAR_REJECT_PARTIAL: 0,
        }
        # 与 IR 同口径的行情/交易链路阻断（只减仓）。
        self._live_block_reason: str | None = None
        self._live_block_detail: str | None = None
        # P0：行情不可用按 (symbol, contract) 隔离；账号级会话/对账才实例级。
        self._quote_blocked: dict[tuple[str, str], str] = {}
        self._quote_blocked_detail: dict[tuple[str, str], str | None] = {}
        # 换月门控：由父进程按 ownership.rolling_plan_id 周期刷新。
        self._rolling_symbols: frozenset[str] = frozenset()
        # CTP-C：bar 来源登记与按 symbol 的 bar 源阻断（与行情门禁隔离）。
        self._bar_sources: OrderedDict[tuple[str, str, datetime], str] = OrderedDict()
        self._bar_blocked: dict[str, str] = {}
        self._bar_blocked_detail: dict[str, str | None] = {}
        # C 批：auto live 门禁（static=None，整段不生效）。
        self._init_live_universe(universe)

    # ---- C 批：滚动名单 live 门禁 ----
    def gate_membership(self) -> MembershipView:
        state = self._universe_state or (self.universe.gate.initial_state() if self.universe is not None else None)
        if state is None:
            return MembershipView(active=frozenset(self._symbols))
        return MembershipView(
            active=state.active,
            exit_only=state.exit_only,
            staged=state.staged,
            entry_blocked=state.entry_blocked,
            effective_trading_day=state.effective_trading_day,
        )

    def gate_instruments(self) -> dict[str, Any]:
        state = self._universe_state or (self.universe.gate.initial_state() if self.universe is not None else None)
        symbols = sorted(state.subscribed_symbols) if state is not None else sorted(self._symbols)
        views: dict[str, Any] = {}
        for symbol in symbols:
            try:
                instrument = get_instrument(symbol)
            except KeyError:
                continue
            views[symbol] = InstrumentView(
                symbol=instrument.symbol,
                name=instrument.name,
                exchange=instrument.exchange.value,
                multiplier=instrument.multiplier,
                tick_size=instrument.tick_size,
                margin_rate=instrument.margin_rate,
            )
        return views

    def prepare_universe_bar(self, bar: Bar) -> None:
        """bar 到达先同步门禁：被拒品种的 PENDING/resting OPEN 在首根前取消/撤单。"""
        if self.universe is None:
            return
        state = self._universe_state_for(bar.ts)
        self._universe_state = state
        if state is None:
            return
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        for intent in list(self._book.pending_intents):
            if intent.action != "OPEN":
                continue
            denial = state.open_denial(intent.symbol)
            if denial is not None:
                self._book.cancel(intent.intent_key, denial, close_ts)
        denied: set[str] = set()
        for intent in self.order_view_intents:
            if intent.order_kind != "RESTING_LIMIT" or intent.action != "OPEN":
                continue
            if intent.status not in {"EXECUTING", "UNKNOWN"} or intent.cancel_requested_at is not None:
                continue
            if state.open_denial(intent.symbol) is not None:
                denied.add(intent.symbol)
        if denied:
            reason = state.reason if state.entry_blocked else REASON_EXIT_ONLY
            self._book.request_resting_cancel_scope(
                ts=close_ts,
                reason=reason or REASON_ENTRY_BLOCKED,
                symbols=denied,
            )

    def cancel_universe_opens(
        self,
        symbols: Iterable[str] | None,
        *,
        reason: str,
        ts: datetime,
    ) -> int:
        """预置/阻断：取消范围（None=全部）内 PENDING/resting OPEN；CLOSE/保护不动。"""
        scope = None if symbols is None else {str(item) for item in symbols}
        count = 0
        for intent in list(self._book.pending_intents):
            if intent.action != "OPEN":
                continue
            if scope is not None and intent.symbol not in scope:
                continue
            self._book.cancel(intent.intent_key, reason, ts)
            count += 1
        if self._book.request_resting_cancel_scope(ts=ts, reason=reason, symbols=scope):
            count += 1
        return count

    def drop_universe_symbol(self, symbol: str) -> None:
        """exit-only 释放后原地丢弃该符号输入/状态（worker 残留元数据下次重启清理）。"""
        if self.universe is None:
            return
        self._symbols = [item for item in self._symbols if item != symbol]
        for state_key in [item for item in self._states if item[0] == symbol]:
            self._states.pop(state_key, None)
        for decided_key in [item for item in self._decided if item[0] == symbol]:
            self._decided.pop(decided_key, None)
        for closed_key in [item for item in self._closed if item[0] == symbol]:
            self._closed.pop(closed_key, None)
        for indicator_key in [item for item in self._indicator_states if item[0] == symbol]:
            self._indicator_states.pop(indicator_key, None)
            self._indicator_prev.pop(indicator_key, None)
            self._indicator_cache.pop(indicator_key, None)
        for bar_key in [item for item in self._bars if item[0] == symbol]:
            self._bars.pop(bar_key, None)
        self._external_positions.discard(symbol)

    # ---- 受控配置 ----
    def set_sandbox_timeout(self, seconds: float) -> None:
        """设置单事件沙箱超时（dry-run 受控配置；生产默认 15s）。"""
        self._sandbox_timeout = float(seconds)

    # ---- 只读 ----
    @property
    def kind(self) -> str:
        return LIVE_KIND_CODE

    @property
    def events(self) -> list[IrEvent]:
        return list(self._events)

    @property
    def logs(self) -> list[tuple[str, str, datetime]]:
        return list(self._logs)

    @property
    def ownership_view(self) -> dict[str, OwnershipView]:
        return self._book.ownership_view

    @property
    def intents(self) -> tuple[LiveIntent, ...]:
        return self._book.intents

    @property
    def pending_intents(self) -> tuple[LiveIntent, ...]:
        return self._book.pending_intents

    @property
    def order_view_intents(self) -> tuple[LiveIntent, ...]:
        """``ctx.orders`` 可见：PENDING 与全部 resting（含已挂/UNKNOWN）。"""
        return tuple(
            intent
            for intent in self._book.intents
            if intent.status == "PENDING" or intent.order_kind == "RESTING_LIMIT"
        )

    @property
    def rejected_bar_counts(self) -> dict[str, int]:
        return dict(self._rejected_bars)

    @property
    def cancelled_reasons(self) -> dict[str, int]:
        return self._book.cancelled_reasons

    @property
    def released_ownership(self) -> tuple[OwnershipView, ...]:
        return self._book.released_ownership

    def tick_resting(self, symbol: str, ts: datetime) -> bool:
        """执行 bar 开始前扣 resting TTL；归零只写撤单请求，不伪造终态。"""
        return self._book.tick_resting(symbol, ts)

    @property
    def resting_cancel_requests(self) -> tuple[LiveIntent, ...]:
        return self._book.resting_cancel_requests()

    def drain_events(self) -> list[IrEvent]:
        events = self._events[self._event_cursor :]
        self._event_cursor = len(self._events)
        return list(events)

    def drain_intents(self) -> list[LiveIntent]:
        return self._book.drain_intents()

    @property
    def evaluation_timeframes(self) -> tuple[str, ...]:
        """实例评估周期（SDK Context 只读校验用）。"""
        return tuple(self._evaluation_tfs)

    @property
    def symbols(self) -> tuple[str, ...]:
        """当前参与本运行时的品种集合（static=PLAN universe；auto 由 B/C 批接线）。"""
        return tuple(self._symbols)

    @property
    def watermark(self) -> datetime | None:
        """当前事件水位（SDK 适配器生成事件时间戳用）。"""
        return self._watermark

    def has_symbol(self, symbol: str) -> bool:
        """symbol 是否在 PLAN universe 内（SDK Context 只读校验用）。"""
        return symbol in self._symbols

    def closed_bars(self, symbol: str, minutes: int) -> list[Bar]:
        """返回某品种/周期已闭合 bar 的副本（无该键返回空列表）。"""
        return list(self._closed.get((symbol, minutes), []))

    def rule_state(self, symbol: str, rule_id: str) -> dict[str, object]:
        """返回 ``(symbol, rule)`` 的运行状态映射（不存在时返回空映射，不创建）。"""
        return self._states.get((symbol, rule_id), {})

    def ensure_rule_state(self, symbol: str, rule_id: str) -> dict[str, object]:
        """返回（必要时创建）``(symbol, rule)`` 的运行状态映射。

        返回内部可变 dict：``_CodeContextAccess`` 需在同一对象上读改写
        phase/reason；其它调用方应只读，不得缓存该引用。
        """
        return self._states.setdefault((symbol, rule_id), {})

    def append_log(self, message: str, level: str = "INFO", ts: datetime | None = None) -> None:
        """追加 SDK 日志到父进程回收的日志缓冲（时间戳默认取当前时间）。"""
        self._logs.append((level, message, ts or datetime.now()))

    def emit_phase_changed(
        self,
        *,
        symbol: str,
        rule_id: str,
        previous: object,
        value: str,
        reason: str | None,
    ) -> None:
        """写入 ``PHASE_CHANGED`` 事件（SDK 适配器受控入口，与 ``_emit`` 同口径）。"""
        self._emit(
            "PHASE_CHANGED",
            ts=self._watermark or datetime.now(),
            symbol=symbol,
            rule_id=rule_id,
            payload={"from": previous, "to": value},
            reason=reason,
        )

    def _context(self, rule_id: str, symbol: str, bar: Bar) -> CodeContext:
        access = _CodeContextAccess(self, symbol, rule_id)
        return CodeContext(
            runtime=access,
            bar=bar,
            params=self._params,
            state=dict(self._states.setdefault((symbol, rule_id), {})),
            recovering=self._recovering,
            now=datetime.now(),
        )

    def _emit(
        self,
        event_type: str,
        *,
        ts: datetime,
        bar_close_ts: datetime | None = None,
        symbol: str | None = None,
        rule_id: str | None = None,
        timeframe: str | None = None,
        severity: str = "INFO",
        payload: dict[str, object] | None = None,
        reason: str | None = None,
        intent: LiveIntent | None = None,
    ) -> None:
        self._seq += 1
        state = self._states.get((symbol, rule_id)) if symbol is not None and rule_id is not None else None
        machine_state = str(state.get("machine_state") or "") or None if state is not None else None
        phase = str(state.get("phase") or "") or None if state is not None else None
        self._events.append(
            IrEvent(
                seq=self._seq,
                event_type=event_type,
                severity=severity,
                ts=ts,
                bar_close_ts=bar_close_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=timeframe,
                machine_state=machine_state,
                phase=phase,
                intent_id=intent.intent_id if intent is not None else None,
                intent_status=intent.status if intent is not None else None,
                payload=dict(payload or {}),
                reason=reason,
            )
        )
