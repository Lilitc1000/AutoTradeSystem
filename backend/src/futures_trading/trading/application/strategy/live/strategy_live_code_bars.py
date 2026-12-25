"""``CodeLiveRuntime`` 的 bar 注册/历史/执行窗口/replay mixin。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, cast

from .....common.errors import ValidationError
from .....common.market_data_dto import Bar
from .....common.types import ZERO
from .....strategy_sdk import IndicatorValue
from ....domain.strategy_contract import TIMEFRAME_MINUTES
from ....domain.strategy_ir.indicators import compute_indicator
from .strategy_live_runtime_helpers import (
    _build_code_events,
    _local_bar,
    _local_naive,
    _shift_bar,
    bar_rejection_reason,
)
from .strategy_live_runtime_types import (
    _TF_BY_MINUTES,
    CLOSE_IN_FLIGHT,
    LIVE_KIND_CODE,
    ROLL_IN_PROGRESS,
    LiveIntent,
    LiveReplayResult,
)

if TYPE_CHECKING:
    from .strategy_ir_types import IrEvent
    from .strategy_live_intent_book import LiveIntentBook


class _CodeBarsBase:
    _bars: dict[tuple[str, str], list[Bar]]
    _symbols: list[str]
    _evaluation_tfs: list[str]
    _execution_tf: str
    _entrypoint_names: tuple[str, ...]
    _book: LiveIntentBook
    _closed: dict[tuple[str, int], list[Bar]]
    _decided: dict[tuple[str, str, str], datetime]
    _states: dict[tuple[str, str], dict[str, object]]
    _indicator_states: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], dict[str, object]]
    _indicator_prev: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], Decimal]
    _indicator_cache: dict[tuple[str, str, str, tuple[tuple[str, str], ...]], IndicatorValue]
    _watermark: datetime | None
    _live: bool
    _live_exec_seen: set[tuple[str, datetime]]
    _rejected_bars: dict[str, int]
    _rolling_symbols: frozenset[str]
    _bar_blocked: dict[str, str]
    _external_positions: set[str]
    _recovering: bool
    _draining: bool
    _events: list[IrEvent]
    _emit: Callable[..., None]
    _quote_block_reason: Callable[..., str | None]
    _accept_signal_bar: Callable[..., bool]
    _ensure_started: Callable[..., None]
    _call_entrypoint: Callable[..., None]


class CodeBarsMixin(_CodeBarsBase):
    # ---- 驱动 ----
    def register_bar(self, bar: Bar) -> bool:
        """只接受完整 final bar；provisional/partial/非 final 一律拒绝。"""
        bar = _local_bar(bar)
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._rejected_bars[reason] += 1
            return False
        if _TF_BY_MINUTES.get(bar.interval_minutes) is None:
            raise ValidationError(f"不支持的 bar 周期：{bar.interval_minutes} 分钟")
        prepare = getattr(self, "prepare_universe_bar", None)
        if callable(prepare):
            prepare(bar)
        bars = self._closed.setdefault((bar.symbol, bar.interval_minutes), [])
        if bars and bar.ts <= bars[-1].ts:
            return False
        bars.append(bar)
        return True

    def shift_symbol_history(
        self,
        symbol: str,
        *,
        offset: Decimal | None = None,
        factor: Decimal | None = None,
    ) -> int:
        """换月触发：对本品种已注册历史窗口做增量后复权平移（路 A Q3③）。

        - ``_closed``（ctx.history/bars 数据源）内该品种全部周期 bar 平移并
          打 ``adj=True``（INV-ADJ-2）；
        - ``_indicator_states`` 增量状态按平移后窗口**重放重建**，并回填
          ``_indicator_prev``（ctx.indicator 的 prev 语义保持连续）、清除
          ``_indicator_cache``（close_ts 缓存在平移后已失效）；
        - ``_bars``（仅执行时点索引，ts）与 ``_book`` 不动。
        """
        if offset is None and factor is None:
            return 0
        shifted = 0
        for key in list(self._closed):
            closed_symbol, minutes = key
            if closed_symbol != symbol:
                continue
            bars = self._closed[key]
            if not bars:
                continue
            self._closed[key] = [_shift_bar(bar, offset=offset, factor=factor) for bar in bars]
            shifted += len(bars)
        for state_key in [k for k in self._indicator_states if k[0] == symbol]:
            _symbol, timeframe, name, params_key = state_key
            tf_minutes = TIMEFRAME_MINUTES.get(timeframe)
            bars = self._closed.get((symbol, tf_minutes), []) if tf_minutes else []
            state: dict[str, object] = {}
            values: list[Decimal] = []
            window: list[Bar] = []
            for bar in bars:
                window.append(bar)
                value = compute_indicator(name, dict(params_key), window, state)
                if value is not None:
                    values.append(value)
            self._indicator_states[state_key] = state
            if len(values) >= 2:
                self._indicator_prev[state_key] = values[-2]
            else:
                # 平移后无上一值：清掉旧 prev，避免跨换月段残留假 prev。
                self._indicator_prev.pop(state_key, None)
            self._indicator_cache.pop(state_key, None)
        return shifted

    def seed_history(self, bars: Mapping[tuple[str, str], Sequence[Bar]]) -> None:
        """预热历史闭合 bar：只建缓存/去重水位，不调用 on_bar 产生信号。"""
        last_close: datetime | None = None
        last_bar_ts: dict[tuple[str, str], datetime] = {}
        for (symbol, timeframe), items in bars.items():
            for raw_bar in items:
                bar = _local_bar(raw_bar)
                if bar_rejection_reason(bar) is not None:
                    continue
                if self.register_bar(bar):
                    previous_bar_ts = last_bar_ts.get((symbol, timeframe))
                    if previous_bar_ts is None or bar.ts > previous_bar_ts:
                        last_bar_ts[(symbol, timeframe)] = bar.ts
                close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
                if last_close is None or close_ts > last_close:
                    last_close = close_ts
        for symbol in self._symbols:
            for timeframe in self._evaluation_tfs:
                bar_ts = last_bar_ts.get((symbol, timeframe))
                if bar_ts is None:
                    continue
                for rule_id in self._entrypoint_names:
                    key = (symbol, timeframe, rule_id)
                    previous = self._decided.get(key)
                    if previous is None or bar_ts > previous:
                        self._decided[key] = bar_ts
                    state = self._states.setdefault((symbol, rule_id), {})
                    existing = state.get("last_bars")
                    merged: dict[str, datetime] = {}
                    if isinstance(existing, dict):
                        merged.update(
                            {str(key): value for key, value in existing.items() if isinstance(value, datetime)}
                        )
                    merged[timeframe] = bar_ts
                    state["last_bars"] = merged
        if last_close is not None and (self._watermark is None or last_close > self._watermark):
            self._watermark = last_close

    def advance_to(self, event_ts: datetime) -> None:
        event_ts = _local_naive(event_ts)
        if self._watermark is None or event_ts > self._watermark:
            self._watermark = event_ts
        self._book.expire(event_ts, cancel_at_deadline=not self._live)

    def on_execution_bar(self, bar: Bar) -> list[LiveIntent]:
        """执行窗口：把本根执行 bar 的 PENDING intent 交给 sandbox executor。

        provisional/partial/非 final 执行 bar 不得触发执行窗口（F-82）；
        与信号门禁一致，避免外部驱动绕过 ``register_bar``。
        """
        bar = _local_bar(bar)
        if bar_rejection_reason(bar) is not None:
            return []
        return self._book.executable(bar.symbol, bar.ts)

    def execution_window(self, bar: Bar) -> tuple[LiveIntent, ...]:
        """生产 SIM 执行窗口：校验后 PENDING → EXECUTING（不撮合）。"""
        bar = _local_bar(bar)
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._rejected_bars[reason] += 1
            return ()
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf != self._execution_tf or bar.symbol not in self._symbols:
            return ()
        prepare = getattr(self, "prepare_universe_bar", None)
        if callable(prepare):
            prepare(bar)
        key = (bar.symbol, bar.ts)
        if key in self._live_exec_seen:
            return ()
        self._live_exec_seen.add(key)
        handed = self._book.execution_window(
            bar.symbol,
            bar,
            blocked=lambda intent: self._execution_blocked_reason(intent, bar),
        )
        return tuple(handed)

    def _execution_blocked_reason(self, intent: LiveIntent, bar: Bar) -> str | None:
        if intent.symbol in self._rolling_symbols:
            return ROLL_IN_PROGRESS
        if Decimal(bar.volume) <= ZERO or Decimal(bar.open) <= ZERO:
            return "MARKET_NOT_TRADABLE"
        if (
            Decimal(bar.high) <= ZERO
            or Decimal(bar.low) <= ZERO
            or Decimal(bar.close) <= ZERO
            or Decimal(bar.high) < Decimal(bar.low)
        ):
            return "MARKET_ABNORMAL"
        if intent.action == "OPEN":
            checker = getattr(self, "universe_open_denial", None)
            universe_denial = cast("str | None", checker(intent.symbol, bar.ts)) if callable(checker) else None
            if universe_denial is not None:
                return universe_denial
            blocked = self._quote_block_reason(intent.symbol, intent.contract)
            if blocked is not None:
                return blocked
            bar_blocked = self._bar_blocked.get(str(intent.symbol))
            if bar_blocked is not None:
                return bar_blocked
            state = self._states.get((intent.symbol, intent.rule_id))
            if state is not None and bool(state.get("data_gap", False)):
                return "DATA_GAP"
            if intent.symbol in self._external_positions and intent.symbol not in self._book.ownership_view:
                return "EXTERNAL_POSITION_BLOCKED"
            if intent.symbol in self._book.ownership_view:
                return "POSITION_HELD_BLOCKED"
            owner = self._book.active_open(intent.symbol)
            if owner is not None and owner.status != "PENDING":
                return "POSITION_HELD_BLOCKED"
            return None
        ownership = self._book.ownership_for(intent.symbol)
        if ownership is None or ownership.rule_id != intent.rule_id or ownership.direction != intent.direction:
            return "NO_POSITION"
        if self._book.active_close(intent.symbol, exclude_key=intent.intent_key) is not None:
            return CLOSE_IN_FLIGHT
        return None

    def on_signal_bar(self, bar: Bar, rule_id: str) -> None:
        """评估周期闭合：父进程同步路径（replay/受控测试）。

        生产 SIM 由 :meth:`evaluate_signal_bar` 在 bwrap worker 内执行。
        """
        bar = _local_bar(bar)
        if not self._accept_signal_bar(bar, rule_id):
            return
        close_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        self._ensure_started(rule_id, bar.symbol, bar)
        self._call_entrypoint(rule_id, bar.symbol, bar, close_ts)

    def replay(self) -> LiveReplayResult:
        """按设计 §5.1 排序回放全部 bar；不撮合，只产生/取消 intent。"""
        events = _build_code_events(
            self._bars, self._symbols, self._evaluation_tfs, self._execution_tf, self._entrypoint_names
        )
        processed = 0
        for event in events:
            self.advance_to(event.close_ts)
            accepted = self.register_bar(event.bar)
            # register_bar 返回 False 有两种来源：行情门禁拒绝（provisional/
            # partial/非 final）与重复/迟到 bar。只有前者必须阻断执行/信号；
            # 后者保持既有去重语义（signal/execution 事件与 bar 事件共用同一根）。
            if not accepted and bar_rejection_reason(event.bar) is not None:
                continue
            if event.kind == "execution":
                self.on_execution_bar(event.bar)
            elif event.kind == "signal":
                self.on_signal_bar(event.bar, event.rule_id)
            processed += 1
        self._book.finalize()
        return LiveReplayResult(
            runtime_kind=LIVE_KIND_CODE,
            bars_processed=processed,
            events=tuple(self._events),
            intents=self._book.intents,
            intent_cancelled_reason=self._book.cancelled_reasons,
        )
