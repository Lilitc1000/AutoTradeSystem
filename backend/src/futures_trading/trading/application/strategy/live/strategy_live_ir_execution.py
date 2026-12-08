"""``IrLiveRuntime`` 的历史预热/执行窗口/意图创建辅助 mixin（G-01-E3-A4）。

只放**不含 ``super()``** 的方法；含 ``super()`` 的 ``register_bar`` /
``on_signal_bar`` / ``on_execution_bar`` / ``seed_history`` / ``advance_to`` /
``_create_intent`` / ``_execute_trade_action`` / ``_emit`` 仍留在 core，
保证 MRO 与基类调用链完全不变。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, cast

from .....common.market_data_dto import Bar
from .....common.types import ZERO
from ....domain.strategy_contract import timeframe_minutes
from ....infrastructure.market_data.bar_aggregation import next_interval_open
from .strategy_ir_runtime import IrIntent, _bar_close_ts, _IndicatorSeries
from .strategy_live_runtime_helpers import _shift_bar, bar_rejection_reason
from .strategy_live_runtime_types import (
    _TF_BY_MINUTES,
    ACTIVE_INTENT_STATUSES,
    CLOSE_IN_FLIGHT,
    ROLL_IN_PROGRESS,
    LiveIntent,
)

if TYPE_CHECKING:
    from .strategy_ir_runtime import IrOwnership, _RuleState
    from .strategy_live_runtime_types import LiveRuntimeSpec


class _IrExecutionBase:
    spec: LiveRuntimeSpec
    _live: bool
    _recovering: bool
    _draining: bool
    _watermark: datetime | None
    _symbols: list[str]
    _rules: dict[str, dict[str, object]]
    _execution_tf: str
    _exec_minutes: int
    _exec_open_ts: dict[str, list[datetime]]
    _exec_bar_index: dict[str, int]
    _live_exec_seen: set[tuple[str, datetime]]
    _pending: dict[tuple[str, str], IrIntent]
    _states: dict[tuple[str, str], _RuleState]
    _ownership: dict[str, IrOwnership]
    _intent_objects: dict[str, IrIntent]
    _intent_records: dict[str, LiveIntent]
    _external_positions: set[str]
    _rolling_symbols: frozenset[str]
    _bar_blocked: dict[str, str]
    _bars: dict[tuple[str, str], list[Bar]]
    _closed: dict[tuple[str, str], list[Bar]]
    _indicator_specs: dict[tuple[str, str], list[tuple[str, dict[str, object]]]]
    _series: dict[tuple[str, str, str], _IndicatorSeries]
    _decided: dict[tuple[str, str, str], datetime]
    _emit: Callable[..., None]
    _cancel: Callable[..., None]
    _drop_pending: Callable[..., None]
    _new_state: Callable[..., _RuleState]
    _state_key: Callable[..., tuple[str, str]]
    _series_key: Callable[..., tuple[str, str, str]]
    _quote_block_reason: Callable[..., str | None]
    _reject_bar: Callable[..., None]


class IrExecutionMixin(_IrExecutionBase):
    # ---- 生产 SIM 驱动（C2）----
    def shift_symbol_history(
        self,
        symbol: str,
        *,
        offset: Decimal | None = None,
        factor: Decimal | None = None,
    ) -> int:
        """换月触发：对本品种已注册历史窗口做增量后复权平移（路 A Q3③）。

        - ``_closed`` 内该品种全部周期 bar 平移（差分 += offset / ratio ×
          factor）并打 ``adj=True``（INV-ADJ-2：换月点连续）；
        - ``_series`` 增量指标（ema/atr/rsi/macd 等带状态）按平移后窗口
          **重放重建**——平移跨越换月边界会改变 TR/差分，增量状态不可
          就地修正；
        - ``_last_prices`` 不动（mark-to-market 必须真实价，INV-ADJ-1）；
        - ``_exec_bars`` 只参与执行时点索引（ts），不动。

        返回平移的 bar 数（0 = 无该品种窗口）；调用方负责按事件日志留痕。
        """
        if offset is None and factor is None:
            return 0
        shifted = 0
        for key in list(self._closed):
            closed_symbol, tf = key
            if closed_symbol != symbol:
                continue
            bars = self._closed[key]
            if not bars:
                continue
            new_bars = [_shift_bar(bar, offset=offset, factor=factor) for bar in bars]
            self._closed[key] = new_bars
            shifted += len(new_bars)
            for name, params in self._indicator_specs.get(key, ()):
                series = _IndicatorSeries(name, params, timeframe_minutes(tf))
                window: list[Bar] = []
                for bar in new_bars:
                    window.append(bar)
                    series.append(window)
                self._series[self._series_key(symbol, tf, name, params)] = series
        return shifted

    def _next_execution_open(
        self,
        symbol: str,
        signal_close_ts: datetime,
        signal_timeframe: str | None = None,
    ) -> datetime | None:
        """先查真实 bar 序列；live 超出历史后按交易 session 预测下一根开盘。

        C5 P0：1m→1m 时 ``signal_close_ts`` 本身就是紧邻下一根执行 bar 的
        开盘，必须用 ``>=``/``inclusive``；严格 ``>`` 会跳过一根到
        ``bar.ts+2m``。跨周期与 3m→3m 保持原严格 ``>`` 口径。
        """
        opens: list[datetime] = self._exec_open_ts.get(symbol) or []
        immediate_next_bar = signal_timeframe == self._execution_tf == "1m"
        index = (
            bisect_left(opens, signal_close_ts)
            if immediate_next_bar
            else bisect_right(opens, signal_close_ts)
        )
        if index < len(opens):
            return opens[index]
        if not self._live:
            return None
        return cast(
            "datetime | None",
            next_interval_open(
                symbol,
                signal_close_ts,
                self._exec_minutes,
                inclusive=immediate_next_bar,
            ),
        )

    def execution_window(self, bar: Bar) -> tuple[LiveIntent, ...]:
        """把本根执行 bar 的 PENDING intent 交给 trade_gateway（不撮合）。

        只接受完整 final 且非 provisional/partial 的执行 bar；同一个
        ``(symbol, ts)`` 只处理一次。执行前再次校验数据缺口/归属/行情可交易
        性，异常立即 ``CANCELLED`` 且不产生 OrderCommand（无 TTL/不追价）。

        返回已完成 PENDING→EXECUTING 转换、应由调用方**先落库再发布**
        ``trade.order`` 的 intent 快照。
        """
        reason = bar_rejection_reason(bar)
        if reason is not None:
            self._reject_bar(bar, reason)
            return ()
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf != self._execution_tf or bar.symbol not in self._symbols:
            return ()
        bar_key = (bar.symbol, bar.ts)
        if bar_key in self._live_exec_seen:
            return ()
        self._live_exec_seen.add(bar_key)
        self._exec_bar_index[bar.symbol] = (
            self._exec_bar_index.get(bar.symbol, 0) + 1
        )
        handed: list[LiveIntent] = []
        for intent in list(self._pending.values()):
            if intent.symbol != bar.symbol or intent.status != "PENDING":
                continue
            if intent.execution_open_ts < bar.ts:
                self._cancel(intent, "EXECUTION_BAR_MISSING", _bar_close_ts(bar))
                continue
            if intent.execution_open_ts != bar.ts:
                continue
            if bar.ts < intent.signal_bar_close_ts:
                self._cancel(intent, "EXECUTION_BEFORE_SIGNAL", _bar_close_ts(bar))
                continue
            blocked = self._execution_blocked_reason(intent, bar)
            if blocked is not None:
                self._cancel(intent, blocked, _bar_close_ts(bar))
                continue
            intent.status = "EXECUTING"
            self._drop_pending(intent)
            self._emit(
                "INTENT_EXECUTING",
                ts=_bar_close_ts(bar),
                bar_close_ts=_bar_close_ts(bar),
                symbol=intent.symbol,
                rule_id=intent.rule_id,
                timeframe=intent.signal_timeframe,
                intent=intent,
                payload={
                    "action": intent.action,
                    "direction": intent.direction,
                    "quantity": str(intent.quantity),
                    "limit_price": str(bar.open),
                    "execution_open_ts": bar.ts,
                    "execution_price_source": "execution_bar_open",
                    "intent_key": intent.intent_key,
                },
                reason=intent.reason,
            )
            record = self._intent_records.get(intent.intent_key)
            if record is not None:
                handed.append(record)
        return tuple(handed)

    def _execution_blocked_reason(self, intent: IrIntent, bar: Bar) -> str | None:
        """执行前校验（与 B8-B ``_execute_intent`` 同口径，不做撮合）。"""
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
            blocked = self._quote_block_reason(intent.symbol, intent.contract)
            if blocked is not None:
                return blocked
            bar_blocked = self._bar_blocked.get(str(intent.symbol))
            if bar_blocked is not None:
                return bar_blocked
            state = self._states.get(self._state_key(intent.symbol, intent.rule_id))
            if state is not None and state.data_gap:
                return "DATA_GAP"
            if (
                intent.symbol in self._external_positions
                and intent.symbol not in self._ownership
            ):
                return "EXTERNAL_POSITION_BLOCKED"
            if intent.symbol in self._ownership:
                return "POSITION_HELD_BLOCKED"
            if self._active_execution_open(intent.symbol) is not None:
                return "POSITION_HELD_BLOCKED"
            return None
        ownership = self._ownership.get(intent.symbol)
        if (
            ownership is None
            or ownership.rule_id != intent.rule_id
            or ownership.direction != intent.direction
        ):
            return "NO_POSITION"
        if self._active_close_intent(
            intent.symbol, exclude_key=intent.intent_key
        ) is not None:
            # 执行前二次预检：创建后若出现更早的活动 CLOSE（含 UNKNOWN），
            # 本条不得再发单，避免同 (instance,symbol,CLOSE,account) 重复平仓。
            return CLOSE_IN_FLIGHT
        return None

    def _active_close_intent(
        self, symbol: str, *, exclude_key: str | None = None
    ) -> IrIntent | None:
        """同 symbol 已有活动 CLOSE intent（PENDING/EXECUTING/UNKNOWN）。

        与 ``uq_strategy_intent_active`` 的 ``(instance,symbol,action,account)``
        口径一致：单实例绑定单账号，account 维度由实例固定。``exclude_key``
        用于执行窗口排除自身。
        """
        for record in self._intent_objects.values():
            if record.symbol != symbol or record.action != "CLOSE":
                continue
            if record.status not in ACTIVE_INTENT_STATUSES:
                continue
            if exclude_key is not None and record.intent_key == exclude_key:
                continue
            return record
        return None

    def _active_execution_open(self, symbol: str) -> IrIntent | None:
        """同 symbol 是否已有 EXECUTING/UNKNOWN 的 OPEN（防重复开仓）。"""
        for record in self._intent_objects.values():
            if (
                record.symbol == symbol
                and record.action == "OPEN"
                and record.status in ("EXECUTING", "UNKNOWN")
            ):
                return record
        return None

