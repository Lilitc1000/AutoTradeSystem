"""CODE live 运行时的 ``CodeLiveRuntime`` 核心（G-01-E3-A7）。

构造/公开只读 API/事件写入留在这里；门控、bar、成交、请求、沙箱与保护单
分别在 ``strategy_live_code_*`` mixin。行为与拆分前逐字等价。
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from ...common.market_data_dto import Bar
from ...strategy_sdk import CodeContext, IndicatorValue, Strategy
from ..domain.strategy_contract import StrategyContractViolation
from .strategy_ir_runtime import IrEvent
from .strategy_live_code_bars import CodeBarsMixin
from .strategy_live_code_context import _CodeContextAccess
from .strategy_live_code_fills import CodeFillsMixin
from .strategy_live_code_gate import CodeGateMixin
from .strategy_live_code_protective import CodeProtectiveMixin
from .strategy_live_code_requests import CodeRequestsMixin
from .strategy_live_code_sandbox import LIVE_CODE_EVENT_TIMEOUT_SECONDS, CodeSandboxMixin
from .strategy_live_intent_book import LiveIntentBook
from .strategy_live_runtime_helpers import (
    _local_bar,
    _plan_symbols,
    _resolved_params,
    _runtime_list,
    _runtime_text,
)
from .strategy_live_runtime_types import (
    BAR_REJECT_FINAL_MISSING,
    BAR_REJECT_PARTIAL,
    BAR_REJECT_PROVISIONAL,
    LIVE_KIND_CODE,
    LiveIntent,
    LiveRuntimeSpec,
    OwnershipView,
)


class CodeLiveRuntime(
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
    ) -> None:
        if spec.code is None:
            raise StrategyContractViolation(
                "CODE_INVALID", "CODE 运行时缺少策略源码", instance_id=spec.instance_id
            )
        self.spec = spec
        # C5：执行窗口索引与入口 bar 必须同一时序口径（本地 naive）。
        self._bars = {
            key: [_local_bar(bar) for bar in value] for key, value in bars.items()
        }
        self._symbols = _plan_symbols(spec.plan)
        self._execution_tf = _runtime_text(
            spec.runtime_config, "execution_timeframe", "execution"
        )
        self._evaluation_tfs = _runtime_list(
            spec.runtime_config, "evaluation_timeframes", "evaluation"
        )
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
        # B8-C3：父进程默认不加载用户代码；同步 replay 惰性加载，生产 SIM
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
        # SDK v2 指标缓存：同一闭合 bar 重复调用不重复演进状态（与 IR 同源）。
        self._indicator_states: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...]], dict[str, object]
        ] = {}
        self._indicator_prev: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...]], Decimal
        ] = {}
        self._indicator_cache: dict[
            tuple[str, str, str, tuple[tuple[str, str], ...]], IndicatorValue
        ] = {}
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
        # B8-C4：与 IR 同口径的行情/交易链路阻断（只减仓）。
        self._live_block_reason: str | None = None
        self._live_block_detail: str | None = None
        # P0：行情不可用按 (symbol, contract) 隔离；账号级会话/对账才实例级。
        self._quote_blocked: dict[tuple[str, str], str] = {}
        self._quote_blocked_detail: dict[tuple[str, str], str | None] = {}
        # 换月门控：由父进程按 ownership.rolling_plan_id 周期刷新。
        self._rolling_symbols: frozenset[str] = frozenset()
        # CTP-C：bar 来源登记与按 symbol 的 bar 源阻断（与行情门禁隔离）。
        self._bar_sources: OrderedDict[
            tuple[str, str, datetime], str
        ] = OrderedDict()
        self._bar_blocked: dict[str, str] = {}
        self._bar_blocked_detail: dict[str, str | None] = {}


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
    def rejected_bar_counts(self) -> dict[str, int]:
        return dict(self._rejected_bars)

    @property
    def cancelled_reasons(self) -> dict[str, int]:
        return self._book.cancelled_reasons

    @property
    def released_ownership(self) -> tuple[OwnershipView, ...]:
        return self._book.released_ownership

    def drain_events(self) -> list[IrEvent]:
        events = self._events[self._event_cursor :]
        self._event_cursor = len(self._events)
        return list(events)

    def drain_intents(self) -> list[LiveIntent]:
        return self._book.drain_intents()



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
        state = (
            self._states.get((symbol, rule_id))
            if symbol is not None and rule_id is not None
            else None
        )
        machine_state = (
            str(state.get("machine_state") or "") or None if state is not None else None
        )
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


