"""strategy_core 信号/风控接线 mixin：执行前门禁、换月门控、无 bar 暂停。

从 ``processes/strategy_core.py`` 拆出（LF5-C）。只迁移定义，方法体逐字
保留：账号级交易会话/对账与按合约行情门禁（fail-closed）、换月 rolling
ownership 刷新、以及预期 final 缺失即暂停该品种新 OPEN 的看门狗。
不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from typing import Any

from ..common.market_data_dto import Bar
from ..trading.application.strategy import log_message, record_audit
from ..trading.application.strategy.live.strategy_live_bar_source import LiveBarSelector
from ..trading.application.strategy.live.strategy_live_gate import (
    BLOCK_BAR_SOURCE_UNAVAILABLE,
    BLOCK_QUOTE_UNAVAILABLE,
    BLOCK_TRADE_SESSION_UNAVAILABLE,
    live_quote_unavailable_reason,
    live_trade_session_blocked,
)
from ..trading.application.strategy.live.strategy_live_service import LiveInstance
from ..trading.application.strategy.live.strategy_live_store import rolling_symbols
from ..trading.domain.strategy_contract import TIMEFRAME_MINUTES
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.trading_sessions import in_trading_window
from .strategy_core_types import BAR_AVAILABILITY_TIMEOUT_SECONDS, LiveRuntime


class _StrategyGateBase:
    logger: logging.Logger
    _live_bar_selectors: dict[str, LiveBarSelector]
    _flush_live: Callable[..., Coroutine[Any, Any, set[str]]]


class StrategyGateMixin(_StrategyGateBase):
    async def _watch_live_bar_sources(self, runtime: LiveRuntime, live: LiveInstance) -> None:
        """预期 close 后「宽限 + 2s」仍无 final → 暂停该品种新 OPEN（CTP-C）。

        - 只在交易时段判定（休市/节假日不是数据缺口）；
        - 判据是「上一根 final 收盘 + 执行周期 + BAR_AVAILABILITY_TIMEOUT_
          SECONDS」：单根 final 缺失立即触发，不按 2 个执行周期顺延；
        - CLOSE/保护单不受影响；任一来源恢复并决策 final 后清除阻断，
          下一根 bar 重新评估（旧 intent 不复活）。
        """
        selector = self._live_bar_selectors.get(live.instance_id)
        if selector is None:
            return
        minutes = TIMEFRAME_MINUTES.get(live.execution_timeframe)
        if not minutes:
            return
        now = datetime.now()
        timeout = timedelta(seconds=BAR_AVAILABILITY_TIMEOUT_SECONDS)
        changed = False
        for symbol in live.symbols:
            if not in_trading_window([symbol], now):
                continue
            baseline = selector.last_final_close(symbol, live.execution_timeframe) or selector.started_at
            expected_close = baseline + timedelta(minutes=minutes)
            stale = now > expected_close + timeout
            detail = (
                f"{symbol}/{live.execution_timeframe}: 预期 {expected_close:%Y-%m-%d %H:%M} 收盘仍无可用 final bar"
                if stale
                else None
            )
            if runtime.set_bar_source_blocked(
                symbol,
                BLOCK_BAR_SOURCE_UNAVAILABLE if stale else None,
                detail=detail,
                ts=now,
            ):
                changed = True
        if changed:
            await self._flush_live(runtime, live)

    async def _refresh_roll_gate(self, runtime: LiveRuntime, live: LiveInstance) -> None:
        """按 DB ownership 刷新换月门控；查询失败保持上一次值（fail-closed）。"""
        try:
            async with database.session() as session:
                symbols = await rolling_symbols(session, live.instance_id, live.account_id)
        except Exception as exc:  # noqa: BLE001 - 门控查询失败不得放行新开仓
            self.logger.warning(
                "实例 %s 换月门控查询失败，保持上一次门控: %s",
                live.instance_id,
                exc,
            )
            return
        runtime.set_rolling_symbols(symbols)

    async def _apply_live_execution_gate(
        self,
        runtime: LiveRuntime,
        live: LiveInstance,
        bar: Bar,
        *,
        bus: MessageBus | None = None,
    ) -> bool:
        """LIVE 执行前行情/交易会话门禁；返回阻断状态是否变化。

        - 交易会话/对账（账号级）：``trade:reconcile:<account_id>`` 缺失/
          block 按 ``DATA_GAP`` 阻断**实例**新开仓；
        - 行情（按 ``(symbol, contract)`` 隔离）：只用本账号 CTP 快照且必须
          ``executable``；缺失/过期/未就绪/``session_down`` 只阻断该合约，
          **不得取消或阻断其它品种**；
        - 阻断时 runtime 取消对应 PENDING OPEN，CLOSE/保护意图继续交给
          trade_gateway（只减仓）；恢复后下一根 bar 重新评估（不复活旧 intent）。
        SIM 不读取这两类门禁（受控验证路径由 runtime 的 replay/SIM 语义保证）。
        """
        if live.environment != "LIVE":
            return False
        event_ts = bar.ts + timedelta(minutes=bar.interval_minutes)
        changed = False

        # P0：账号级会话必须优先判断；会话不可用时实例级阻断（DATA_GAP），
        # 不再继续逐品种评估，防止半会话状态放行。
        session_reason: str | None = None
        try:
            session_reason = await live_trade_session_blocked(
                environment=live.environment,
                account_id=live.account_id,
            )
        except Exception as exc:  # noqa: BLE001 - 门禁异常必须 fail-closed
            session_reason = f"RECONCILE_STATUS_UNAVAILABLE:{exc}"
        if session_reason is not None:
            detail = f"交易会话不可用: {session_reason}"
            if runtime.set_live_blocked(BLOCK_TRADE_SESSION_UNAVAILABLE, detail=detail, ts=event_ts):
                await self._record_live_gate_change(
                    live,
                    bar,
                    scope="trade_session",
                    reason=BLOCK_TRADE_SESSION_UNAVAILABLE,
                    detail=detail,
                )
                changed = True
            return changed
        if runtime.set_live_blocked(None, ts=event_ts):
            await self._record_live_gate_change(live, bar, scope="trade_session", reason=None, detail=None)
            changed = True

        # P0：行情按 (symbol, contract) 隔离；capability_client 用于让
        # ``session_down`` 优先于快照 TTL（断线旧快照不得 executable）。
        contract = str(bar.contract or "")
        quote_reason: str | None = None
        try:
            quote_reason = await live_quote_unavailable_reason(
                environment=live.environment,
                account_id=live.account_id,
                symbol=bar.symbol,
                contract=bar.contract,
                bus=bus,
            )
        except Exception as exc:  # noqa: BLE001 - 行情不可判定按该合约不可用
            quote_reason = f"quote_gate_error:{exc}"
        quote_detail = None if quote_reason is None else f"{bar.symbol}/{bar.contract}: {quote_reason}"
        if runtime.set_quote_blocked(
            bar.symbol,
            contract,
            BLOCK_QUOTE_UNAVAILABLE if quote_reason is not None else None,
            detail=quote_detail,
            ts=event_ts,
        ):
            await self._record_live_gate_change(
                live,
                bar,
                scope="quote",
                reason=BLOCK_QUOTE_UNAVAILABLE if quote_reason is not None else None,
                detail=quote_detail,
            )
            changed = True
        return changed

    async def _record_live_gate_change(
        self,
        live: LiveInstance,
        bar: Bar,
        *,
        scope: str,
        reason: str | None,
        detail: str | None,
    ) -> None:
        """门禁状态变化审计/日志（每次真实变化一次，避免每根 bar 写放大）。"""
        payload = {
            "instance_id": live.instance_id,
            "account_id": live.account_id,
            "environment": live.environment,
            "symbol": bar.symbol,
            "contract": bar.contract,
            "scope": scope,
            "reason_code": reason,
            "detail": detail,
        }
        with contextlib.suppress(Exception):
            await record_audit(
                "strategy.live_feed_blocked" if reason is not None else "strategy.live_feed_recovered",
                "system",
                payload,
            )
        with contextlib.suppress(Exception):
            label = "交易会话" if scope == "trade_session" else "该合约行情"
            await log_message(
                live.instance_id,
                (f"{label}不可用，停止新开仓（{detail}）" if reason is not None else f"{label}恢复，重新评估信号"),
                "WARNING" if reason is not None else "INFO",
            )
