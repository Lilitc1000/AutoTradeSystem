"""trade_gateway 换月 mixin：低频换月循环、账号 profile 与唯一报单出口。

从 ``processes/trade_gateway.py`` 拆出（LF7-F）。只推进已落库非终态计划、
权限/行情/R-10/幂等占位门控、换月报单异常撤回、保护单价差迁移的交易所
范围兜底。每轮先执行首段前实时检测（preopen），再推进已有计划；16:30
maintenance normal 检测作为漏检兜底。不定义 ``__init__``/``super()``。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from ..common.market_data_dto import Tick
from ..common.order_dto import OrderCommand
from ..common.types import ZERO
from ..trading.application.execution.outbox_consumer_support import (
    QUOTE_UNAVAILABLE,
    ExecutionQuoteDenial,
    deny_order_by_margin,
    deny_order_by_permission,
    deny_order_by_quote,
)
from ..trading.application.risk_protection import data_unavailable_denial
from ..trading.infrastructure.market_data.quote_reader import (
    QuoteSnapshot,
    QuoteUnavailableReason,
)
from ..trading.infrastructure.messaging.bus import MessageBus
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import TradeAccount
from .trade_gateway_guards import (
    _order_permission_denied,
    _order_quote_check,
    _reject_order,
    _reserve_order,
)
from .trade_gateway_helpers import (
    ROLL_LOOP_INTERVAL_SECONDS,
    ROLL_PRICE_LIMIT_BAND,
    _current_main_contract,
)
from .trade_gateway_margin import _order_margin_check
from .trade_gateway_support import GatewaySession, _AccountRouter

logger = logging.getLogger(__package__ + ".trade_gateway")


class _RollBase:
    logger: logging.Logger
    _stopping: bool
    _bus: MessageBus | None
    _read_quote: Callable[..., QuoteSnapshot]
    _tick_from_snapshot: Callable[..., Tick | None]
    _quote_payload: Callable[..., dict[str, Any] | None]
    _account_environment: Callable[..., str]
    _ensure_symbol: Callable[..., Coroutine[Any, Any, None]]
    _cached_broker_account: Callable[..., Coroutine[Any, Any, dict[str, Any]]]


class RollMixin(_RollBase):
    async def _roll_loop(self, sessions: dict[int, GatewaySession], router: _AccountRouter) -> None:
        """低频换月执行循环（默认 30s）。

        只推进已落库的非终态 ``roll_plans``：不在 16:30 收盘后下单，等
        事件后第一个可交易执行 bar 的 open；所有订单仍经 ``_AccountRouter``
        （唯一交易出口）执行。单轮异常只记录，不拖垮订单消费/对账/保护单。
        """
        while not self._stopping:
            try:
                await self._roll_once(sessions, router)
            except Exception as exc:
                self.logger.exception("换月执行循环异常: %s", exc)
            await asyncio.sleep(ROLL_LOOP_INTERVAL_SECONDS)

    async def _roll_once(self, sessions: dict[int, GatewaySession], router: _AccountRouter) -> None:
        from ..trading.application.roll import (  # noqa: PLC0415 - 换月循环内延迟导入 roll，避免模块级循环依赖
            RollAccountState,
            RollExecutionDeps,
            run_once,
            run_preopen_detection,
        )

        preopen = await run_preopen_detection()
        if preopen.get("events"):
            self.logger.info(
                "盘前换月检测：events=%s planned=%s reused=%s manual=%s failed=%s observations=%s",
                preopen.get("events"),
                preopen.get("planned"),
                preopen.get("reused"),
                preopen.get("manual"),
                preopen.get("failed"),
                preopen.get("observations"),
            )
            if not preopen.get("planned") and not preopen.get("reused") and not preopen.get("manual"):
                self.logger.warning(
                    "盘前换月检测有事件但未建计划（检查 TQ 快照/CTP 对账/账号就绪）：events=%s observations=%s",
                    preopen.get("events"),
                    preopen.get("observations"),
                )
        profiles = await self._account_profiles(list(sessions))
        accounts: dict[int, RollAccountState] = {}
        for account_id, session in sessions.items():
            if not session.active and not session.retained:
                continue
            accounts[int(account_id)] = RollAccountState(
                account_id=int(account_id),
                active=bool(session.active),
                retained=bool(session.retained),
                reconciled=bool(session.reconciled),
                resync_complete=bool(session.resync_complete),
                profile=profiles.get(int(account_id), "STANDARD"),
            )

        async def _submit(command: Any) -> Any:
            return await self._execute_roll_order(command, router)

        report = await run_once(
            RollExecutionDeps(
                accounts=accounts,
                submit=_submit,
                tick_provider=self._tick_from_snapshot,
                price_validator=self._roll_price_validator,
            )
        )
        if report.advanced or report.completed or report.manual or report.failed:
            self.logger.info(
                "换月执行：advanced=%s completed=%s manual=%s failed=%s",
                report.advanced,
                report.completed,
                report.manual,
                report.failed,
            )

    async def _execute_roll_order(self, command: OrderCommand, router: _AccountRouter) -> Any:
        """换月订单的唯一出口：复用普通订单的权限/行情/R-10/幂等占位门控。

        不能直接调 ``router.execute``：那会跳过 ``consume_orders`` 的
        R-10 单品种限额、quote_check 与 DB 幂等占位（P0）。
        """
        from ..trading.application.roll import (  # noqa: PLC0415 - 延迟导入换月异常与状态类型，避免模块级循环依赖
            RollOrderBlocked,
        )

        bus = self._bus
        if bus is None:
            raise RollOrderBlocked("BUS_UNAVAILABLE", True)
        try:
            denied = await _order_permission_denied(command)
        except Exception as exc:
            raise RollOrderBlocked("PERMISSION_DB_UNAVAILABLE", False) from exc
        if denied is not None:
            with contextlib.suppress(Exception):
                await deny_order_by_permission(bus, command, denied, self.logger)
            raise RollOrderBlocked(denied.reason_code, False)

        try:
            quote_denied = await _order_quote_check(
                command,
                read_quote=self._read_quote,
                environment_for=self._account_environment,
                ensure_symbol=self._ensure_symbol,
            )
        except Exception as exc:  # noqa: BLE001 - 行情门异常 fail-closed
            quote_denied = ExecutionQuoteDenial(
                QUOTE_UNAVAILABLE,
                f"执行行情门异常：{exc}",
                {
                    "reason": QuoteUnavailableReason.REDIS_UNAVAILABLE.value,
                    "environment": None,
                    "account_id": command.account_id,
                    "contract": command.contract,
                    "error": str(exc),
                },
            )
        if quote_denied is not None:
            with contextlib.suppress(Exception):
                await deny_order_by_quote(bus, command, quote_denied, self.logger)
            raise RollOrderBlocked(quote_denied.reason_code, True)

        try:
            margin_denied = await _order_margin_check(
                command,
                quote_payload=self._quote_payload,
                main_contract=_current_main_contract,
                account_funds=self._cached_broker_account,
            )
        except Exception as exc:  # noqa: BLE001 - 守卫异常 fail-closed
            margin_denied = data_unavailable_denial(command, f"风控评估异常: {exc}")
        if margin_denied is not None:
            with contextlib.suppress(Exception):
                await deny_order_by_margin(bus, command, margin_denied, self.logger)
            raise RollOrderBlocked(margin_denied.error_code, True)

        try:
            claimed = await _reserve_order(command)
        except Exception as exc:
            raise RollOrderBlocked("IDEMPOTENCY_STORE_UNAVAILABLE", True) from exc
        if not claimed:
            raise RollOrderBlocked("DUPLICATE", True)

        try:
            return await router.execute(command)
        except Exception as exc:
            # 已送达但异常：占位行保留等投影/对账，执行器按幂等键确认后不重下。
            await _reject_order(command, f"换月报单异常: {exc}", router.has_submitted(command))
            raise

    def _roll_price_validator(self, account_id: int, symbol: str, contract: str, price: Decimal) -> bool | None:
        """保护单价差迁移的交易所范围兜底（无涨跌停字段时用昨结 ±20%）。

        必须按 plan 的账号/新合约读取执行源行情；无报价返回 None（延后），
        不能返回 False（会误判为价格非法 → 裸仓转人工）。
        """
        snapshot = self._read_quote(symbol, contract, account_id)
        if not snapshot.available:
            return None
        base = snapshot.pre_settlement or snapshot.last
        if base is None or base <= ZERO:
            return None
        band = base * ROLL_PRICE_LIMIT_BAND
        return base - band <= price <= base + band

    async def _account_profiles(self, account_ids: list[int]) -> dict[int, str]:
        """账号 CTP 服务窗口 profile（执行时段门控）；查询失败按默认 STANDARD。"""
        if not account_ids:
            return {}
        try:
            async with database.session() as session:
                rows = (
                    await session.execute(
                        select(TradeAccount.id, TradeAccount.ctp_session_profile).where(
                            TradeAccount.id.in_(account_ids)
                        )
                    )
                ).all()
            return {int(account_id): str(profile or "STANDARD") for account_id, profile in rows}
        except Exception as exc:  # noqa: BLE001 - 默认窗口 + 行情门禁 fail-closed
            self.logger.warning("换月账号 profile 查询失败，按 STANDARD 处理: %s", exc)
            return {}
