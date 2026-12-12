"""trade_gateway 的 R-10 保证金守卫与实例持仓投影（LF6 拆分，行为不变）。

``_order_margin_check`` / ``_warn_margin_drift`` 依赖 DB 与风控包；``_instance_position``
是策略实例持仓投影 helper。函数体逐字迁移自原模块。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..common.order_dto import OrderCommand
from ..common.risk_severity import RiskSeverity
from ..trading.application.execution.outbox_consumer_support import ORDER_CHANNEL
from ..trading.application.execution.projections import project_trades
from ..trading.application.risk_protection import (
    MARGIN_DRIFT_AUDIT_ACTION,
    MARGIN_ESTIMATE_DRIFT,
    MarginDenial,
    RiskDataUnavailable,
    data_unavailable_denial,
    evaluate_funds_precheck,
    evaluate_open_margin,
)
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import AuditLog, Order, RiskEvent, Trade

# 与主模块同名的日志通道（原 ``logging.getLogger(__name__)``）；迁移不改日志去向。
logger = logging.getLogger(__package__ + ".trade_gateway")


async def _warn_margin_drift(
    command: OrderCommand,
    session: AsyncSession,
    *,
    quote_payload: Callable[[str, str], dict[str, Any] | None],
    main_contract: Callable[[str], str],
    account_funds: Callable[[int], Awaitable[dict[str, Any] | None]] | None,
) -> None:
    """RC-D 出口资金预检：本地 profile 估算 vs 柜台资金，偏差只告警 P1。

    柜台 ``Available``/``CurrMargin`` 为权威；本函数**不阻断**已通过 R-10 的
    报单（设计 §6/§11），任何预检/落库异常都只告警。
    """
    account_id = getattr(command, "account_id", None)
    if account_id is None or account_funds is None:
        return
    try:
        broker_account = await account_funds(int(account_id))
        if not broker_account:
            return
        precheck = await evaluate_funds_precheck(
            command,
            session,
            broker_account=broker_account,
            quote_payload=quote_payload,
            main_contract=main_contract,
        )
    except Exception as exc:  # noqa: BLE001 - 预检只告警，不得影响已放行报单
        logger.warning(
            "出口资金预检异常（只告警） instance_id=%s account_id=%s: %s",
            command.instance_id,
            account_id,
            exc,
        )
        return
    if precheck is None or precheck.drift_detail is None:
        return
    detail = dict(precheck.drift_detail)
    detail.setdefault("source", ORDER_CHANNEL)
    # RC-D P0：告警必须用独立事务。共用 R-10 的只读会话时，告警 add/commit
    # 的异常会被外层 R-10 except 捕获并转成 MARGIN_DATA_UNAVAILABLE_RULE，误拒已放行
    # 的报单。这里任何失败都只记日志，绝不影响 R-10 结论。
    try:
        async with database.session() as alert_session:
            alert_session.add(
                RiskEvent(
                    rule=MARGIN_ESTIMATE_DRIFT,
                    severity=RiskSeverity.HIGH,
                    instance_id=command.instance_id or None,
                    detail=detail,
                )
            )
            alert_session.add(
                AuditLog(
                    action=MARGIN_DRIFT_AUDIT_ACTION,
                    actor="trade_gateway",
                    detail=detail,
                )
            )
    except Exception as exc:  # noqa: BLE001 - 告警失败不得阻断报单
        logger.warning(
            "保证金偏差告警落库失败（独立事务，不影响 R-10）instance_id=%s: %s",
            command.instance_id,
            exc,
        )


async def _order_margin_check(
    command: OrderCommand,
    *,
    quote_payload: Callable[[str, str, int | None], dict[str, Any] | None],
    main_contract: Callable[[str], str],
    account_funds: Callable[[int], Awaitable[dict[str, Any] | None]] | None = None,
) -> MarginDenial | None:
    """生产 R-10 守卫：只评估策略 OPEN；手工单/平仓单直接放行（§8.4.2）。"""
    if command.instance_id in ("", "manual"):
        return None
    if str(command.offset) != "OPEN":
        return None
    # R-10 行情必须绑定委托账号（INV-80-2）。账号不注入时 reader 在
    # LIVE 只会返回 NO_ACTIVE_ACCOUNT，等于所有市价单 fail-closed；这里只补
    # 账号维度，不改变 reader 的选源/不回退 TQ 语义。
    account_id = getattr(command, "account_id", None)

    def _quote_for_account(symbol: str, contract: str) -> dict[str, Any] | None:
        return quote_payload(symbol, contract, account_id)

    try:
        async with database.session() as session:
            denial = await evaluate_open_margin(
                command,
                session,
                quote_payload=_quote_for_account,
                main_contract=main_contract,
            )
            if denial is not None:
                return denial
            # RC-D：R-10 通过后做出口资金预检（柜台权威，偏差只告警）。
            await _warn_margin_drift(
                command,
                session,
                quote_payload=_quote_for_account,
                main_contract=main_contract,
                account_funds=account_funds,
            )
            return None
    except RiskDataUnavailable as exc:
        return data_unavailable_denial(command, exc.reason)
    except Exception as exc:  # noqa: BLE001 - DB/查询异常必须 fail-closed
        logger.warning(
            "R-10 评估异常，拒绝报单 instance_id=%s contract=%s: %s",
            command.instance_id,
            command.contract,
            exc,
        )
        return data_unavailable_denial(command, "风控查询异常")


async def _instance_position(instance_id: str, contract: str, direction: str) -> tuple[Decimal, Decimal, Decimal]:
    """策略实例在指定合约上的 (total, today, yesterday) 持仓。"""
    async with database.session() as session:
        rows = (
            await session.execute(
                select(Trade, Order)
                .join(Order, Trade.order_pk == Order.id)
                .where(Order.instance_id == instance_id)
                .order_by(Trade.ts)
            )
        ).all()
    trades: list[dict[str, object]] = [
        {
            "instance_id": order.instance_id,
            "contract": order.contract,
            "symbol": order.symbol,
            "direction": order.direction,
            "offset": order.offset,
            "quantity": str(trade.quantity),
            "price": str(trade.price),
            "ts": trade.ts.isoformat(),
        }
        for trade, order in rows
    ]
    positions = [
        p for p in project_trades(trades).positions if p.contract == contract and str(p.direction) == direction
    ]
    total = sum((Decimal(str(p.quantity)) for p in positions), Decimal("0"))
    today = sum((Decimal(str(p.today_quantity)) for p in positions), Decimal("0"))
    yesterday = sum((Decimal(str(p.yesterday_quantity)) for p in positions), Decimal("0"))
    return total, today, yesterday
