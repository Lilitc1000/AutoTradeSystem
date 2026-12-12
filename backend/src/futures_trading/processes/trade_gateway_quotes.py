"""trade_gateway 行情/报价 mixin：执行行情快照、保护单合约级行情与不匹配告警。

从 ``processes/trade_gateway.py`` 拆出（LF7-F）。只迁移定义，方法体逐字
保留：统一 reader 选源（LIVE 只读本账号 CTP）、保护单合约确认与过期判定、
不匹配限频日志与 P1 风险事件。不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from datetime import datetime
from typing import Any

from ..common.account_environment import ENVIRONMENT_LIVE
from ..common.market_data_dto import Tick
from ..common.risk_severity import RiskSeverity
from ..trading.application.execution.outbox_consumer_support import symbol_of
from ..trading.infrastructure.market_data.quote_reader import (
    QuotePurpose,
    QuoteSnapshot,
    QuoteSnapshotReader,
)
from .trade_gateway_helpers import (
    PROTECTIVE_LOG_INTERVAL_SECONDS,
    _current_main_contract,
    _normalize_contract,
    _tick_from_payload,
)

logger = logging.getLogger(__package__ + ".trade_gateway")


class _QuotesBase:
    logger: logging.Logger
    _quote_reader: QuoteSnapshotReader
    _contract_mismatch_logged_at: dict[str, float]
    _account_environment: Callable[..., str]
    _log_throttled: Callable[..., None]
    _persist_risk_event: Callable[..., Coroutine[Any, Any, None]]


class QuotesMixin(_QuotesBase):
    def _read_quote(self, symbol: str, contract: str | None, account_id: int | None) -> QuoteSnapshot:
        """经统一 reader 读取该账号的执行行情（LIVE 只读本账号 CTP）。"""
        resolved = contract or _current_main_contract(symbol)
        return self._quote_reader.read_sync(
            environment=self._account_environment(account_id),
            account_id=account_id,
            symbol=symbol,
            contract=resolved or None,
            purpose=QuotePurpose.EXECUTION,
            now=datetime.now(),
        )

    def _quote_payload(
        self, symbol: str, contract: str | None = None, account_id: int | None = None
    ) -> dict[str, Any] | None:
        """读取执行快照 payload（reader 选源；LIVE 无 CTP → None）。

        返回原始 payload 而非最终 Tick：保护单/R-10 仍各自做合约/时效/正数校验，
        避免把 reader 的判定与业务阈值耦合；来源已由 reader 按环境收敛。
        """
        snapshot = self._read_quote(symbol, contract, account_id)
        return dict(snapshot.raw_payload) if snapshot.raw_payload is not None else None

    def _tick_from_snapshot(self, contract: str, account_id: int | None = None) -> Tick | None:
        """执行定价 Tick：仅返回可执行快照（LIVE=CTP，SIM=TQ/整体切 CTP）。"""
        symbol = symbol_of(contract)
        snapshot = self._read_quote(symbol, contract, account_id)
        if not snapshot.executable:
            return None
        return _tick_from_payload(snapshot.to_payload(), contract)

    def _protective_tick(self, row: Any) -> Tick | None:
        """保护单专用行情：合约级确认 + 过期判定（契约 §8.1.6）。

        - payload 带 ``contract``（tq_stream）：归一化后必须等于保护单合约；
        - payload 无 ``contract``（CTP 旧发布端）：仅当保护单合约等于
          ``main_contract_service.resolve(symbol)`` 的当前主力才允许触发；
        - 否则视为合约不可确认，本轮延后并写限频 P1 风险事件；
        - 行情缺失/无法解析同样延后并限频告警，绝不用旧价或主力价代替。
        过期（120s）检查由调用方 ``_check_protectives`` 统一执行。
        """
        normalized = _normalize_contract(str(row.contract))
        symbol = symbol_of(normalized)
        quote_key = (
            f"md:ctp:last:{row.account_id}:{normalized}"
            if self._account_environment(row.account_id) == ENVIRONMENT_LIVE
            else f"md:last:{symbol}"
        )
        payload = self._quote_payload(symbol, normalized, row.account_id)
        if payload is None:
            self._log_throttled(
                f"protective-quote-missing:{normalized}",
                "保护单 %s 行情缺失（%s），本轮延后",
                row.protective_id,
                quote_key,
                level=logging.WARNING,
            )
            return None
        seen = str(payload.get("contract") or "").strip()
        if seen:
            if _normalize_contract(seen) != normalized:
                self._note_contract_mismatch(row, seen)
                return None
        else:
            main_contract = _current_main_contract(symbol)
            if normalized != main_contract:
                self._note_contract_mismatch(row, "")
                return None
        tick = _tick_from_payload(payload, normalized)
        if tick is None:
            self._log_throttled(
                f"protective-quote-invalid:{normalized}",
                "保护单 %s 行情快照不可解析（%s），本轮延后",
                row.protective_id,
                quote_key,
                level=logging.WARNING,
            )
        return tick

    def _note_contract_mismatch(self, row: Any, seen_contract: str) -> None:
        """合约不匹配：限频日志 + 限频 P1 风险事件（不触发、不改状态）。"""
        key = f"contract-mismatch:{row.protective_id}"
        now = time.monotonic()
        last = self._contract_mismatch_logged_at.get(key, 0.0)
        if now - last < PROTECTIVE_LOG_INTERVAL_SECONDS:
            return
        self._contract_mismatch_logged_at[key] = now
        self.logger.warning(
            "保护单 %s 行情合约不匹配（期望 %s，收到 %s），本轮延后",
            row.protective_id,
            row.contract,
            seen_contract or "<无 contract>",
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - 仅在无事件循环的同步调试路径
            return
        loop.create_task(
            self._persist_risk_event(
                "PROTECTIVE_CONTRACT_MISMATCH",
                {
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "expected_contract": row.contract,
                    "seen_contract": seen_contract or "<missing>",
                },
                severity=RiskSeverity.HIGH,
                instance_id=row.instance_id,
            )
        )
