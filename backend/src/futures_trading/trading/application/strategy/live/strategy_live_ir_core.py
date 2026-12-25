"""IR live 运行时（``IrLiveRuntime``）核心。

含 ``super()`` 的方法（``register_bar``/``on_signal_bar``/``on_execution_bar``/
``seed_history``/``advance_to``/``_create_intent``/``_execute_trade_action``/
``_emit``）按设计留在本 core，保证 MRO 与基类调用链逐字不变；门控/执行/
成交/订单/快照 mixin 在独立模块。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from futures_trading.common.instrument import Instrument

from .....common.instrument_registry import get_instrument
from .....common.market_data_dto import Bar
from ....domain.service.cost_model import CostModel
from ....domain.strategy_contract import StrategyContractViolation
from ....domain.universe import (
    LiveUniverse,
)
from ..backtest.ir_backtest import IrBacktestEngine, IrBacktestResult
from .strategy_ir_helpers import _bar_close_ts
from .strategy_ir_runtime import IrRuntime
from .strategy_ir_types import IrEvent, IrIntent, _RuleState
from .strategy_live_ir_execution import IrExecutionMixin
from .strategy_live_ir_fills import IrFillsMixin
from .strategy_live_ir_gate import IrGateMixin
from .strategy_live_ir_orders import IrOrdersMixin
from .strategy_live_ir_snapshot import IrSnapshotMixin
from .strategy_live_runtime_helpers import (
    _local_bar,
    _local_naive,
    _ownership_views,
    _plan_symbols,
    bar_rejection_reason,
)
from .strategy_live_runtime_types import (
    BAR_REJECT_FINAL_MISSING,
    BAR_REJECT_PARTIAL,
    BAR_REJECT_PROVISIONAL,
    BAR_SOURCE_MISSING,
    CLOSE_IN_FLIGHT,
    LIVE_KIND_IR,
    LateFill,
    LiveIntent,
    LiveRuntimeSpec,
    OwnershipView,
    _ExternalCloseLedger,
    _OrderLegs,
)
from .strategy_live_universe import LiveUniverseGateMixin


class IrLiveRuntime(
    LiveUniverseGateMixin,
    IrGateMixin,
    IrSnapshotMixin,
    IrExecutionMixin,
    IrFillsMixin,
    IrOrdersMixin,
    IrRuntime,
):
    """IR v1 实盘/沙箱运行时：复用回测语义 + 实盘行情门禁与 intent 投影。"""

    def __init__(
        self,
        spec: LiveRuntimeSpec,
        *,
        bars: Mapping[tuple[str, str], Sequence[Bar]],
        instruments: Mapping[str, Instrument] | None = None,
        universe: LiveUniverse | None = None,
    ) -> None:
        if spec.ir is None:
            raise StrategyContractViolation("IR_INVALID", "IR 运行时缺少 IR 快照", instance_id=spec.instance_id)
        # auto：符号集合只来自 membership state / UniverseGate（不得回读 universe.symbols）；
        # 传给共享 IrRuntime 的事件域用派生 symbols 副本（rules symbols=null 跑全集，
        # 真正开仓仍由下面的门禁按 bar 交易日裁决）。static 逐位不变。
        symbols = list(universe.subscribed) if universe is not None else _plan_symbols(spec.plan)
        resolved = (
            dict(instruments) if instruments is not None else {symbol: get_instrument(symbol) for symbol in symbols}
        )
        runtime_ir = dict(spec.ir)
        if universe is not None:
            runtime_ir["universe"] = {"mode": "symbols", "symbols": symbols}
        # C5：历史/执行索引必须与入口 bar 同一时序口径（本地 naive），否则
        # restore/advance 时 aware 与 naive 比较直接 TypeError。
        normalized_bars = {key: [_local_bar(bar) for bar in value] for key, value in bars.items()}
        super().__init__(
            instance_id=spec.instance_id,
            ir=runtime_ir,
            plan=spec.plan,
            bars=normalized_bars,
            instruments=resolved,
            initial_capital=spec.initial_capital,
            risk_per_trade_pct=spec.risk_per_trade_pct,
            lookahead_check=True,
        )
        self.spec = spec
        self._bars = {key: list(value) for key, value in normalized_bars.items()}
        self._intent_records: dict[str, LiveIntent] = {}
        self._intent_objects: dict[str, IrIntent] = {}
        self._intent_revisions: dict[str, int] = {}
        self._intent_delivered: dict[str, int] = {}
        self._executed_qty: dict[str, Decimal] = {}
        # 订单身份映射：一个 intent 可能拆成多条报单（SHFE 平今/平昨），
        # 成交回填按 order_id 累计后再聚合到 intent，避免两腿互相覆盖。
        self._order_legs: dict[str, _OrderLegs] = {}
        self._order_intent: dict[str, str] = {}
        self._order_ack_at: dict[str, datetime] = {}
        self._late_fills: list[LateFill] = []
        self._released_ownership: list[OwnershipView] = []
        # R-23.4：外部/手工平仓成交去重（按 order_id 累计量，进程内有界）。
        self._external_close = _ExternalCloseLedger()
        self._live = False
        self._draining = False
        self._external_positions: set[str] = set()
        self._live_exec_seen: set[tuple[str, datetime]] = set()
        self._event_cursor = 0
        self._rejected_bars: dict[str, int] = {
            BAR_REJECT_FINAL_MISSING: 0,
            BAR_REJECT_PROVISIONAL: 0,
            BAR_REJECT_PARTIAL: 0,
        }
        self._last_rejected_bar: Bar | None = None
        self._recovering = False
        # 行情/交易会话不可用时的运行期阻断（只减仓）。与 DRAINING
        # 分开记录，便于产生 DATA_GAP/DATA_GAP_RECOVERED 与保留原因。
        self._live_block_reason: str | None = None
        self._live_block_detail: str | None = None
        # P0：行情不可用按 (symbol, contract) 隔离，避免单品种行情缺失
        # 取消/阻断其它品种的新开仓；账号级会话/对账才用实例级阻断。
        self._quote_blocked: dict[tuple[str, str], str] = {}
        self._quote_blocked_detail: dict[tuple[str, str], str | None] = {}
        # 换月门控：由父进程按 ownership.rolling_plan_id 周期刷新。
        self._rolling_symbols: frozenset[str] = frozenset()
        # CTP-C：bar 源不可用按 symbol 阻断（与行情 (symbol,contract) 隔离）。
        self._bar_blocked: dict[str, str] = {}
        self._bar_blocked_detail: dict[str, str | None] = {}
        # C 批：auto live 门禁（static=None，整段不生效）。
        self._init_live_universe(universe)

    # ---- C 批：滚动名单 live 门禁 ----
    def prepare_universe_bar(self, bar: Bar) -> None:
        """bar 到达先同步门禁状态：被拒品种的 PENDING OPEN 在首根前取消。"""
        if self.universe is None:
            return
        state = self._universe_state_for(bar.ts)
        self._universe_state = state
        if state is None:
            return
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        for intent in list(self._pending.values()):
            if intent.status != "PENDING" or intent.action != "OPEN":
                continue
            denial = state.open_denial(intent.symbol)
            if denial is not None:
                self._cancel(intent, denial, close_ts)

    def cancel_universe_opens(
        self,
        symbols: Iterable[str] | None,
        *,
        reason: str,
        ts: datetime,
    ) -> int:
        """预置/阻断：取消范围（None=全部）内 PENDING OPEN；CLOSE/保护不受影响。"""
        scope = None if symbols is None else {str(item) for item in symbols}
        count = 0
        for intent in list(self._pending.values()):
            if intent.status != "PENDING" or intent.action != "OPEN":
                continue
            if scope is not None and intent.symbol not in scope:
                continue
            self._cancel(intent, reason, ts)
            count += 1
        return count

    def drop_universe_symbol(self, symbol: str) -> None:
        """exit-only 释放后原地丢弃该符号输入/状态（不重启、不影响其他 active）。"""
        if self.universe is None:
            return
        self._symbols = [item for item in self._symbols if item != symbol]
        for state_key in [item for item in self._states if item[0] == symbol]:
            self._states.pop(state_key, None)
        for decided_key in [item for item in self._decided if item[0] == symbol]:
            self._decided.pop(decided_key, None)
        for fingerprint_key in [item for item in self._decided_fingerprint if item[0] == symbol]:
            self._decided_fingerprint.pop(fingerprint_key, None)
        for closed_key in [item for item in self._closed if item[0] == symbol]:
            self._closed.pop(closed_key, None)
            self._closed_ts.pop(closed_key, None)
        for series_key in [item for item in self._series if item[0] == symbol]:
            self._series.pop(series_key, None)
        for exec_key in [item for item in self._exec_bars if item == symbol]:
            self._exec_bars.pop(exec_key, None)
            self._exec_open_ts.pop(exec_key, None)
            self._exec_close_ts.pop(exec_key, None)
        self._last_prices.pop(symbol, None)
        self._ownership.pop(symbol, None)
        self._positions.pop(symbol, None)
        self._protections.pop(symbol, None)
        self._pending_rolls.pop(symbol, None)
        for pending_key in [item for item in self._pending if item[0] == symbol]:
            self._pending.pop(pending_key, None)

    # ---- 受控配置 ----
    def set_cost_model(self, cost_model: CostModel | None) -> None:
        """注入成本模型（dry-run/回测受控写入；live 路径不要求成本模型）。"""
        self._cost_model = cost_model

    # ---- 只读观测 ----
    @property
    def kind(self) -> str:
        return LIVE_KIND_IR

    @property
    def rejected_bar_counts(self) -> dict[str, int]:
        return dict(self._rejected_bars)

    @property
    def last_rejected_bar(self) -> Bar | None:
        return self._last_rejected_bar

    @property
    def ownership_view(self) -> dict[str, OwnershipView]:
        """活动 ownership 只读副本（symbol → view；不返回内部可变对象）。"""
        return _ownership_views(self._ownership)

    @property
    def released_ownership(self) -> tuple[OwnershipView, ...]:
        """本次运行已释放的 ownership（平到 0 后由落库投影标记 released）。"""
        return tuple(self._released_ownership)

    @property
    def intents(self) -> tuple[LiveIntent, ...]:
        return tuple(self._intent_records.values())

    @property
    def pending_intents(self) -> tuple[LiveIntent, ...]:
        return tuple(record for record in self._intent_records.values() if record.status == "PENDING")

    def drain_events(self) -> list[IrEvent]:
        """返回自上次 drain 后新增的事件（持久化/时间线投影用）。"""
        events = self._events[self._event_cursor :]
        self._event_cursor = len(self._events)
        return list(events)

    def drain_intents(self) -> list[LiveIntent]:
        """返回自上次 drain 后新增/状态变化的 intent（同 key 只返回最新一次）。"""
        changed: list[LiveIntent] = []
        for key, record in self._intent_records.items():
            revision = self._intent_revisions.get(key, 0)
            if self._intent_delivered.get(key) == revision:
                continue
            changed.append(record)
            self._intent_delivered[key] = revision
        return changed

    # ---- 行情门禁 ----
    def register_bar(self, bar: Bar) -> bool:
        """只接受完整 final bar；provisional/partial/非 final 一律拒绝。"""
        bar = _local_bar(bar)
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._reject_bar(bar, reason)
            return False
        return super().register_bar(bar)

    def on_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """信号评估前再次门禁，防止外部驱动绕过 ``register_bar``。

        provisional/partial/非 final bar 直接拒绝，不推进 ``_decided`` /
        ``last_bars`` / 条件求值（F-82：forming 只可展示，不可驱动策略）。
        """
        bar = _local_bar(bar)
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._reject_bar(bar, reason)
            return
        super().on_signal_bar(bar, rule_id)

    def on_execution_bar(self, bar: Bar) -> None:
        """执行撮合前再次门禁：provisional/partial 执行 bar 不得成交。"""
        bar = _local_bar(bar)
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._reject_bar(bar, reason)
            return
        super().on_execution_bar(bar)

    def seed_history(self, bars: Mapping[tuple[str, str], Sequence[Bar]]) -> None:
        """预热历史闭合 bar（只建指标/执行索引，不产生信号或 intent）。

        - 历史 bar 只用于指标窗口与执行窗口索引；不评估条件，避免启动时
          对历史重复开仓；
        - 对仍存在的历史 ``final`` bar 逐根登记（拒绝 provisional/partial）；
        - 记录每个 ``(symbol, tf, rule)`` 的已决策水位，后续同一 bar 重放
          不会再次决策。
        """
        last_close: datetime | None = None
        last_bar_ts: dict[tuple[str, str], datetime] = {}
        for (symbol, tf), items in bars.items():
            for raw_bar in items:
                bar = _local_bar(raw_bar)
                if bar_rejection_reason(bar) is not None:
                    continue
                super().register_bar(bar)
                previous_bar_ts = last_bar_ts.get((symbol, tf))
                if previous_bar_ts is None or bar.ts > previous_bar_ts:
                    last_bar_ts[(symbol, tf)] = bar.ts
                close_ts = _bar_close_ts(bar)
                if last_close is None or close_ts > last_close:
                    last_close = close_ts
        for rule_id, rule in self._rules.items():
            evaluate_on = rule.get("evaluate_on")
            if not isinstance(evaluate_on, list):
                continue
            symbols_value = rule.get("symbols")
            symbols = [str(item) for item in symbols_value] if isinstance(symbols_value, list) else self._symbols
            for symbol in symbols:
                for tf in [str(item) for item in evaluate_on]:
                    bar_ts = last_bar_ts.get((symbol, tf))
                    if bar_ts is None:
                        continue
                    key = (symbol, tf, rule_id)
                    previous = self._decided.get(key)
                    if previous is None or bar_ts > previous:
                        self._decided[key] = bar_ts
                    state = self._states.get(self._state_key(symbol, rule_id)) or self._new_state(rule, symbol, rule_id)
                    state.last_bars[tf] = bar_ts
                    state.last_evaluated_by_tf[tf] = bar_ts
        if last_close is not None and (self._watermark is None or last_close > self._watermark):
            self._watermark = last_close

    def advance_to(self, event_ts: datetime) -> None:
        """live 水位：缺执行 bar 时立即取消，但在执行 bar 收盘事件上留窗口。

        与回测不同，生产 SIM 的执行 bar 在收盘后才送到；``event_ts`` 等于
        ``execution_open_ts + 执行周期`` 时说明当前事件正是该执行 bar，不能
        在 ``execution_window`` 之前取消。严格的单根窗口由调用方先执行窗口、
        再推进水位保证；这里只在越过 deadline 后取消。
        """
        if not self._live:
            super().advance_to(event_ts)
            return
        event_ts = _local_naive(event_ts)
        if self._watermark is None or event_ts > self._watermark:
            self._watermark = event_ts
        for intent in list(self._pending.values()):
            if intent.status != "PENDING":
                continue
            deadline = intent.execution_open_ts + timedelta(minutes=self._exec_minutes)
            if deadline >= event_ts:
                continue
            self._cancel(intent, "EXECUTION_BAR_MISSING", event_ts)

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
        """SIM/实盘禁止 ``{symbol}9999`` 占位报单：无合约一律 fail-closed。

        回测仍用 9999 虚拟主力匹配历史 bar；live 发单必须带真实合约，
        空 contract 时拒绝创建 intent 并告警（SHFE 平仓尤其不能伪造成交）。
        ``contract`` 用于换月后的 CLOSE：平仓报单必须指向 ownership 所在
        合约，不能跟随新主力信号 bar。
        """
        report_contract = str(contract or bar.contract or "").strip()
        if not report_contract:
            self._emit(
                "INTENT_REJECTED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={
                    "action": action,
                    "error_code": "CONTRACT_MISSING",
                },
                reason="行情缺少合约代码，禁止用 9999 占位报单",
            )
            return
        # CTP-C：LIVE 活动 OPEN 必须能标注 bar 来源（CTP/TQ 回退）。选源器
        # 未登记即拒绝创建，绝不把 NULL bar_source 落库（设计 §7.2）。
        # CLOSE/保护性减仓不受此门禁影响。
        if action == "OPEN" and self.live_mode and self._bar_sources.get((symbol, tf, bar.ts)) is None:
            self._emit(
                "INTENT_REJECTED",
                ts=event_ts,
                bar_close_ts=event_ts,
                symbol=symbol,
                rule_id=rule_id,
                timeframe=tf,
                severity="WARNING",
                payload={"action": "OPEN", "error_code": BAR_SOURCE_MISSING},
                reason="LIVE 开仓 intent 缺少 bar 来源（CTP/TQ 未登记），拒绝创建",
            )
            return
        super()._create_intent(
            action=action,
            direction=direction,
            quantity=quantity,
            symbol=symbol,
            rule_id=rule_id,
            bar=bar,
            tf=tf,
            event_ts=event_ts,
            reason=reason,
            stop=stop,
            take_profit=take_profit,
            contract=report_contract,
        )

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
        """恢复/实盘保护：OPEN 防重复开仓，CLOSE 防重复平仓。

        同 (instance, symbol, CLOSE, account) 已有 PENDING/EXECUTING/UNKNOWN
        时不再创建新 CLOSE：``create`` 会 SUPERSEDE 同规则旧 intent（哪怕它
        已 EXECUTING），随后再报单就会重复平仓；活动唯一索引冲突只是最后
        一道兜底。阻断事件用 ``CLOSE_IN_FLIGHT``，保留原 intent 继续收敛。
        """
        if str(action.get("type") or "") == "CLOSE":
            active_close = self._active_close_intent(symbol)
            if active_close is not None:
                self._emit(
                    CLOSE_IN_FLIGHT,
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    severity="WARNING",
                    payload={
                        "action": "CLOSE",
                        "owner_rule": active_close.rule_id,
                        "owner_intent_key": active_close.intent_key,
                        "owner_status": active_close.status,
                    },
                    reason="同品种已有活动平仓 intent，不重复平仓",
                )
                return True
        if str(action.get("type") or "") == "OPEN":
            blocked = self._quote_block_reason(symbol, str(bar.contract or ""))
            if blocked is not None:
                self._emit(
                    "INTENT_REJECTED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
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
                return True
            if self._recovering or self._draining:
                error_code = "RECOVERY_OPEN_BLOCKED" if self._recovering else "DRAINING_OPEN_BLOCKED"
                reason_text = (
                    "恢复模式只允许保护性平仓，禁止新开仓"
                    if self._recovering
                    else "实例正在 DRAINING，只允许减仓/保护，禁止新开仓"
                )
                self._emit(
                    "INTENT_REJECTED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": "OPEN", "error_code": error_code},
                    reason=reason_text,
                )
                return True
            denial = self.universe_open_denial(symbol, bar.ts)
            if denial is not None:
                self._emit(
                    "INTENT_REJECTED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    severity="WARNING",
                    payload={"action": "OPEN", "error_code": denial, "stage": "signal", "gate": "universe"},
                    reason=f"滚动名单门禁：{denial}",
                )
                return True
            if symbol in self._external_positions and symbol not in self._ownership:
                self._emit(
                    "EXTERNAL_POSITION_BLOCKED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    severity="WARNING",
                    payload={"symbol": symbol},
                    reason="外部持仓默认不接管（adopt_external=false），禁止新开仓",
                )
                return True
            active = self._active_execution_open(symbol)
            if active is not None:
                self._emit(
                    "POSITION_HELD_BLOCKED",
                    ts=event_ts,
                    bar_close_ts=event_ts,
                    symbol=symbol,
                    rule_id=str(rule["id"]),
                    timeframe=tf,
                    payload={
                        "owner_rule": active.rule_id,
                        "owner_intent_key": active.intent_key,
                        "owner_status": active.status,
                    },
                    reason="同品种已有执行中的 OPEN intent，不重复开仓",
                )
                return True
        return super()._execute_trade_action(action, state, rule, symbol, bar, tf, event_ts)

    # ---- 原 C1 恢复/回调 ----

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
        intent: IrIntent | None = None,
    ) -> None:
        super()._emit(
            event_type,
            ts=ts,
            bar_close_ts=bar_close_ts,
            symbol=symbol,
            rule_id=rule_id,
            timeframe=timeframe,
            severity=severity,
            payload=payload,
            reason=reason,
            intent=intent,
        )
        if intent is None:
            return
        self._intent_objects[intent.intent_key] = intent
        cancel_reason = None
        error_code = None
        if payload:
            if event_type == "INTENT_CANCELLED" and payload.get("cancel_reason"):
                cancel_reason = str(payload["cancel_reason"])
            if event_type == "INTENT_REJECTED" and payload.get("error_code"):
                error_code = str(payload["error_code"])
        record = LiveIntent.from_ir(
            intent,
            instance_id=self.instance_id,
            account_id=self.spec.account_id,
            cancel_reason=cancel_reason,
            error_code=error_code,
            order_ids=self._order_ids_text(intent.intent_key),
        )
        self._intent_records[record.intent_key] = record
        self._intent_revisions[record.intent_key] = self._intent_revisions.get(record.intent_key, 0) + 1

    # ---- replay ----
    def replay(self, **kwargs: Any) -> IrBacktestResult:
        """用回测事件引擎回放已加载的 bars（sandbox 撮合）。"""
        return IrBacktestEngine(self, self._bars).run(**kwargs)
