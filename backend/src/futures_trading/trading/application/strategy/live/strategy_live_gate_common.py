"""CODE/IR live 运行时共用的行情/交易链路门控。

`CodeGateMixin` 与 `IrGateMixin` 的门控状态与事件语义一致；取消 PENDING
OPEN 的实现不同（CODE 走 ``LiveIntentBook``，IR 走 ``_pending`` + cancel），
由各 mixin 通过 ``_cancel_pending_open_scope`` 钩子注入。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from .strategy_live_runtime_helpers import _local_naive


class _LiveGateCommonBase:
    _live: bool
    _watermark: datetime | None
    _live_block_reason: str | None
    _live_block_detail: str | None
    _quote_blocked: dict[tuple[str, str], str]
    _quote_blocked_detail: dict[tuple[str, str], str | None]
    _bar_blocked: dict[str, str]
    _bar_blocked_detail: dict[str, str | None]
    _rolling_symbols: frozenset[str]
    _draining: bool
    _recovering: bool
    _external_positions: set[str]
    _emit: Callable[..., None]

    def _cancel_pending_open_scope(
        self,
        reason: str,
        event_ts: datetime,
        *,
        reason_text: str | None = None,
        symbol: str | None = None,
        contract: str | None = None,
    ) -> None:
        """取消 PENDING OPEN；由各运行时 mixin 实现。"""
        raise NotImplementedError


class LiveGateCommonMixin(_LiveGateCommonBase):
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
        event_ts = _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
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
        self._cancel_pending_open_scope(
            value,
            event_ts,
            reason_text=detail or "该品种无可用 final bar，取消未执行的开仓意图",
            symbol=key,
        )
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
        event_ts = _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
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
        self._cancel_pending_open_scope(
            value,
            event_ts,
            reason_text=detail or "该合约行情不可用，取消未执行的开仓意图",
            symbol=key[0],
            contract=key[1],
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
        """换月计划进行中的品种（OPEN/CLOSE 均拒绝）。"""
        self._rolling_symbols = frozenset(str(symbol) for symbol in symbols)

    def set_draining(self, draining: bool) -> None:
        """DRAINING：只允许减仓/保护，不再产生新 OPEN（取消 PENDING OPEN）。"""
        value = bool(draining)
        if value == self._draining:
            return
        self._draining = value
        if value:
            self._cancel_pending_open_scope(
                "DRAINING",
                self._watermark or datetime.now(),
                reason_text="实例进入 DRAINING，取消未执行的开仓意图（只允许减仓）",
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
        event_ts = _local_naive(ts) if ts is not None else (self._watermark or datetime.now())
        if value is not None:
            self._cancel_pending_open_scope(
                value,
                event_ts,
                reason_text=detail or "行情/交易链路不可用，取消未执行的开仓意图",
            )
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
