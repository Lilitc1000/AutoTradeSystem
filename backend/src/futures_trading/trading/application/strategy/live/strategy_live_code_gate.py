"""``CodeLiveRuntime`` 的行情/交易链路门控 mixin（G-01-E3-A6）。"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from .....common.market_data_dto import Bar
from .strategy_live_runtime_helpers import _local_naive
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


logger = logging.getLogger(
    "futures_trading.trading.application.strategy.live.strategy_live_runtime"
)


class CodeGateMixin(_CodeGateBase):
    # ---- live 模式 ----
    def enable_live(self) -> None:
        """启用生产 SIM 驱动（预测下一根执行 bar / 严格单根窗口）。"""
        self._live = True
        self._book.enable_live()

    @property
    def live_mode(self) -> bool:
        return self._live

    @property
    def recovering(self) -> bool:
        return self._recovering

    @property
    def live_block_reason(self) -> str | None:
        if self._live_block_reason is not None:
            return self._live_block_reason
        for reason in self._quote_blocked.values():
            return reason
        for reason in self._bar_blocked.values():
            return reason
        return None

    def quote_blocked_reason(self, symbol: str, contract: str) -> str | None:
        """该 ``(symbol, contract)`` 的行情阻断原因；None = 可用。"""
        return self._quote_blocked.get((str(symbol), str(contract)))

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

    def bar_source_blocked_reason(self, symbol: str) -> str | None:
        """该品种 bar 源阻断原因（CTP-C）；None = 有可用 final。"""
        return self._bar_blocked.get(str(symbol))

    def set_bar_source_blocked(
        self,
        symbol: str,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """按 symbol 阻断/恢复 bar 源；只取消 PENDING OPEN（CTP-C）。"""
        key = str(symbol)
        value = reason or None
        previous = self._bar_blocked.get(key)
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is None:
            if previous is None:
                return False
            self._bar_blocked.pop(key, None)
            self._bar_blocked_detail.pop(key, None)
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                symbol=key,
                payload={"previous_reason": previous, "scope": "bar_source"},
                reason="bar 来源恢复，重新评估信号",
            )
            return True
        if previous == value:
            self._bar_blocked_detail[key] = detail
            return False
        self._bar_blocked[key] = value
        self._bar_blocked_detail[key] = detail
        self._book.cancel_pending_opens(value, event_ts, symbol=key)
        self._emit(
            "DATA_GAP",
            ts=event_ts,
            symbol=key,
            severity="WARNING",
            payload={
                "reason_code": value,
                "detail": detail,
                "scope": "bar_source",
            },
            reason=detail or "该品种无可用 final bar，停止新开仓",
        )
        return True

    def set_quote_blocked(
        self,
        symbol: str,
        contract: str,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """按 ``(symbol, contract)`` 阻断/恢复行情；返回状态是否变化。

        P0：只取消同合约的 PENDING OPEN，不阻断其它品种；账号级会话/对账
        阻断仍用 ``set_live_blocked``。
        """
        key = (str(symbol), str(contract))
        value = reason or None
        previous = self._quote_blocked.get(key)
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is None:
            if previous is None:
                return False
            self._quote_blocked.pop(key, None)
            self._quote_blocked_detail.pop(key, None)
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                symbol=key[0],
                payload={
                    "previous_reason": previous,
                    "contract": key[1],
                    "scope": "quote",
                },
                reason="该合约行情恢复，重新评估信号",
            )
            return True
        if previous == value:
            self._quote_blocked_detail[key] = detail
            return False
        self._quote_blocked[key] = value
        self._quote_blocked_detail[key] = detail
        self._book.cancel_pending_opens(
            value, event_ts, symbol=key[0], contract=key[1]
        )
        self._emit(
            "DATA_GAP",
            ts=event_ts,
            symbol=key[0],
            severity="WARNING",
            payload={
                "reason_code": value,
                "detail": detail,
                "contract": key[1],
                "scope": "quote",
            },
            reason=detail or "该合约行情不可用，停止新开仓",
        )
        return True

    def _quote_block_reason(self, symbol: str, contract: str) -> str | None:
        """实例级优先，其次该合约行情阻断。"""
        if self._live_block_reason is not None:
            return self._live_block_reason
        return self._quote_blocked.get((str(symbol), str(contract)))

    def set_rolling_symbols(self, symbols: set[str] | frozenset[str]) -> None:
        """换月计划进行中的品种（OPEN/CLOSE 均拒绝，INV-ROLL-10）。"""
        self._rolling_symbols = frozenset(str(symbol) for symbol in symbols)

    def set_draining(self, draining: bool) -> None:
        """DRAINING：只允许减仓/保护，不再产生新 OPEN（取消 PENDING OPEN）。"""
        value = bool(draining)
        if value == self._draining:
            return
        self._draining = value
        if value:
            self._book.cancel_pending_opens(
                "DRAINING", self._watermark or datetime.now()
            )

    def set_live_blocked(
        self,
        reason: str | None,
        *,
        detail: str | None = None,
        ts: datetime | None = None,
    ) -> bool:
        """行情/交易链路不可用：取消 PENDING OPEN，CLOSE/保护保留。"""
        value = reason or None
        if value == self._live_block_reason:
            return False
        previous = self._live_block_reason
        self._live_block_reason = value
        self._live_block_detail = detail
        event_ts = (
            _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        )
        if value is not None:
            self._book.cancel_pending_opens(value, event_ts)
            self._emit(
                "DATA_GAP",
                ts=event_ts,
                severity="WARNING",
                payload={"reason_code": value, "detail": detail},
                reason=detail or "行情/交易链路不可用，停止新开仓",
            )
        else:
            self._emit(
                "DATA_GAP_RECOVERED",
                ts=event_ts,
                payload={"previous_reason": previous},
                reason="行情/交易链路恢复，重新评估信号",
            )
        return True

    def set_external_positions(self, symbols: set[str] | frozenset[str]) -> None:
        """外部/非本策略持仓品种（``adopt_external=false`` 时禁止新开仓）。"""
        self._external_positions = {str(symbol) for symbol in symbols}

    def rules_for_timeframe(self, timeframe: str) -> tuple[str, ...]:
        if timeframe not in self._evaluation_tfs:
            return ()
        return self._entrypoint_names

    @property
    def rule_ids(self) -> tuple[str, ...]:
        return self._entrypoint_names
