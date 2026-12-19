"""``CodeLiveRuntime`` 的行情/交易链路门控 mixin。"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from .....common.market_data_dto import Bar
from .strategy_live_gate_common import LiveGateCommonMixin
from .strategy_live_runtime_types import _MAX_BAR_SOURCES, _TF_BY_MINUTES

if TYPE_CHECKING:
    from .strategy_live_intent_book import LiveIntentBook


class _CodeGateBase:
    _live: bool
    _watermark: datetime | None
    _live_block_reason: str | None
    _live_block_detail: str | None
    _quote_blocked: dict[tuple[str, str], str]
    _quote_blocked_detail: dict[tuple[str, str], str | None]
    _bar_sources: OrderedDict[tuple[str, str, datetime], str]
    _bar_blocked: dict[str, str]
    _bar_blocked_detail: dict[str, str | None]
    _rolling_symbols: frozenset[str]
    _draining: bool
    _recovering: bool
    _evaluation_tfs: list[str]
    _entrypoint_names: tuple[str, ...]
    _external_positions: set[str]
    _book: LiveIntentBook
    _emit: Callable[..., None]


logger = logging.getLogger("futures_trading.trading.application.strategy.live.strategy_live_runtime")


class CodeGateMixin(LiveGateCommonMixin, _CodeGateBase):
    # ---- live 模式 ----
    def enable_live(self) -> None:
        """启用生产 SIM 驱动（预测下一根执行 bar / 严格单根窗口）。"""
        self._live = True
        self._book.enable_live()

    def set_rolling_symbols(self, symbols: set[str] | frozenset[str]) -> None:
        """进入换月的品种：取消 PENDING resting；已挂单写撤单请求。"""
        previous = self._rolling_symbols
        super().set_rolling_symbols(symbols)
        entering = self._rolling_symbols - previous
        book = getattr(self, "_book", None)
        if entering and book is not None:
            book.request_resting_cancel_scope(
                ts=self._watermark or datetime.now(),
                reason="ROLL_IN_PROGRESS",
                symbols=entering,
            )

    def set_draining(self, draining: bool) -> None:
        """DRAINING：除 PENDING OPEN 外，对活动 resting 写撤单请求。"""
        was = self._draining
        super().set_draining(draining)
        book = getattr(self, "_book", None)
        if draining and not was and book is not None:
            book.request_resting_cancel_scope(
                ts=self._watermark or datetime.now(),
                reason="DRAINING",
            )

    def note_bar_source(self, bar: Bar, source: str | None) -> None:
        """登记该 bar 的来源（CTP-C）：父进程选源后调用。"""
        if not source:
            return
        tf = _TF_BY_MINUTES.get(bar.interval_minutes)
        if tf is None:
            return
        key = (bar.symbol, tf, bar.ts)
        self._bar_sources[key] = str(source)
        self._bar_sources.move_to_end(key)
        while len(self._bar_sources) > _MAX_BAR_SOURCES:
            self._bar_sources.popitem(last=False)

    def _cancel_pending_open_scope(
        self,
        reason: str,
        event_ts: datetime,
        *,
        reason_text: str | None = None,
        symbol: str | None = None,
        contract: str | None = None,
    ) -> None:
        _ = reason_text  # CODE 侧不记录取消日志，保留统一钩子签名
        self._book.cancel_pending_opens(reason, event_ts, symbol=symbol, contract=contract)

    def rules_for_timeframe(self, timeframe: str) -> tuple[str, ...]:
        if timeframe not in self._evaluation_tfs:
            return ()
        return self._entrypoint_names

    @property
    def rule_ids(self) -> tuple[str, ...]:
        return self._entrypoint_names
