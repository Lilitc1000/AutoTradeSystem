"""账户摘要路由（G-01-E1-E）：柜台资金快照优先、本地投影估算兜底。

从 ``trading.py`` 原样迁出 ``GET /account-summary`` 及其专属 helper，保持
path/method/schema/tags/operationId 与 ``field_sources`` 口径不变。本地估算
用账号级成交投影（账号 + 合约，跨策略实例），柜台资金快照存在时逐字段
覆盖并标注来源，缺失字段显式回落而非 0 冒充（F-97）。
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import redis.asyncio as redis
from fastapi import APIRouter
from sqlalchemy import select

from ...common.instrument_registry import get_instrument, known_symbols
from ...common.settings import settings
from ..application.execution.projections import estimate_account, project_account_trades
from ..application.market_data import resolve as resolve_main_contract
from ..infrastructure.market_data.parquet_store import load_bars_df
from ..infrastructure.market_data.quote_reader import (
    QuotePurpose,
    QuoteSnapshotReader,
)
from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.persistence.models import DailyPnl
from . import trading_shared as shared
from .account_scope import resolve_account_scope
from .auth import CurrentUser
from .trading_shared import _fmt, _load_trade_dicts, _session

router = APIRouter()


def _instrument_params() -> dict[str, tuple[Decimal, Decimal]]:
    """symbol → (multiplier, margin_rate)（估算保证金/风险度用）。"""
    params: dict[str, tuple[Decimal, Decimal]] = {}
    for symbol in known_symbols():
        try:
            instrument = get_instrument(symbol)
        except KeyError:
            continue
        params[symbol] = (Decimal(instrument.multiplier), Decimal(instrument.margin_rate))
    return params


async def _last_prices(account_id: int | None = None) -> dict[str, Decimal]:
    """最新价（仅展示/估算）：reader 选源；快照不可用时回落日线静态收盘。

    LIVE 账号不会把 TQ 快照当成最新价（reader 只返回 CTP）；日线回落只用于
    静态估算，不产生涨跌幅、不进入 R-10/保护单（设计 §10.4）。
    """
    prices: dict[str, Decimal] = {}
    environment = await shared._account_environment(account_id)
    bus = MessageBus()
    reader = QuoteSnapshotReader(bus=bus, capability_client=bus.client)
    try:
        for symbol in known_symbols():
            snapshot = await reader.read_async(
                environment=environment or "LIVE",
                account_id=account_id,
                symbol=symbol,
                contract=resolve_main_contract(symbol),
                purpose=QuotePurpose.DISPLAY,
            )
            if snapshot.available and snapshot.last is not None:
                prices[symbol] = snapshot.last
                continue
            df = load_bars_df(symbol, "day")
            if df is not None and not df.empty:
                prices[symbol] = Decimal(str(df["close"].iloc[-1]))
    finally:
        await bus.close()
    return prices


def _broker_decimal(account: dict[str, Any], *keys: str) -> Decimal | None:
    """读取柜台资金字段；缺失/空/非法一律返回 None（不得用 0 冒充缺失）。"""
    for key in keys:
        raw = account.get(key)
        if raw in (None, ""):
            continue
        try:
            return Decimal(str(raw))
        except (InvalidOperation, ValueError):
            continue
    return None


async def _broker_account_snapshot(account_id: int) -> tuple[dict[str, Any] | None, str | None]:
    """读取柜台资金快照（trade_gateway 对账时写入）。"""

    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        raw = await client.get(
            f"{settings.redis_key_prefix}:trade:broker_positions:{account_id}"
        )
        if not raw:
            return None, None
        payload = json.loads(raw)
        account = payload.get("account") or {}
        return (account if account else None), payload.get("checked_at")
    except Exception:  # noqa: BLE001
        return None, None
    finally:
        await client.aclose()


@router.get("/account-summary")
async def account_summary(
    user: CurrentUser,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
) -> dict[str, object]:
    """账户摘要：优先柜台资金快照，缺失时回退本地估算。

    P2-01：默认只汇总当前用户自有账号；``aggregate=true`` 才跨 owner 全量。

    本地估算用**账号级**投影（账号 + 合约，跨策略实例）：策略实例开仓、
    保护单/手工平仓分属不同实例时能真正互抵，避免残留腿把浮盈/保证金
    算成双向。柜台资金快照优先的选源不变。
    """
    scope = await resolve_account_scope(
        user,
        account_id=account_id,
        owner_id=owner_id,
        aggregate=aggregate,
        db=shared.database,
    )
    scoped_account_id = scope["account_id"]
    trades = await _load_trade_dicts(scope["account_ids"])
    projection = project_account_trades(trades)
    prices = await _last_prices(scoped_account_id)
    estimate = estimate_account(
        projection,
        prices,
        _instrument_params(),
        Decimal(str(settings.initial_capital)),
    )

    async with _session() as session:
        pnl_rows: list[DailyPnl] = []
        if scoped_account_id is not None:
            # P1-6：账号明确时聚合该账号下所有实例的最新日切快照。
            # 不能用任意单行（某个实例）冒充实账号汇总。
            rows = (
                (
                    await session.execute(
                        select(DailyPnl)
                        .where(DailyPnl.account_id == scoped_account_id)
                        .order_by(DailyPnl.instance_id, DailyPnl.date.desc())
                    )
                )
                .scalars()
                .all()
            )
            latest: dict[str, DailyPnl] = {}
            for row in rows:
                latest.setdefault(row.instance_id, row)
            pnl_rows = list(latest.values())
        # 无明确 account_id 时（自有账号汇总/显式 aggregate）：日切快照不可用，
        # 绝不拿单行冒充“汇总”；相关字段置空并由 scope/pnl_scope 显式标注。

    equity = estimate.equity
    realized = estimate.realized
    unrealized = estimate.unrealized
    pnl_date: datetime | None = None
    usable_pnl = [row for row in pnl_rows if Decimal(row.equity) > Decimal("0")]
    if usable_pnl:
        # 账号下多实例按日切快照求和（权益含各实例资金切片）。
        equity = sum((Decimal(row.equity) for row in usable_pnl), Decimal("0"))
        realized = sum((Decimal(row.realized) for row in usable_pnl), Decimal("0"))
        unrealized = sum((Decimal(row.unrealized) for row in usable_pnl), Decimal("0"))
        pnl_date = max(row.date for row in usable_pnl)
    broker_account: dict[str, Any] | None = None
    broker_checked_at: str | None = None
    if scoped_account_id is not None:
        broker_account, broker_checked_at = await _broker_account_snapshot(
            scoped_account_id
        )
    # F-97：五项资金指标逐字段标明来源，柜台快照缺失字段显式回落并标记，
    # 不再用 0 冒充缺失值，也不让前端自行估算。
    #   BROKER    = 柜台字段（Balance/CloseProfit/PositionProfit/CurrMargin/Available）
    #   DAILY_PNL = 本地日切快照
    #   DERIVED   = 由柜台权威值算术推导（如 Available 缺失时 Balance - CurrMargin）
    #   ESTIMATE  = 本地行情/资金估算
    daily_source = "DAILY_PNL" if usable_pnl else "ESTIMATE"
    margin_used = estimate.margin_used
    field_sources: dict[str, str] = {
        "equity": daily_source,
        "realized": daily_source,
        "unrealized": daily_source,
        "margin_used": "ESTIMATE",
    }
    source = "LOCAL"
    if broker_account:
        source = "BROKER"
        # W2-05：equity = 客户权益 Balance；available 才是 Available。
        # P2-08：Balance 缺失时不得回落 Available（可用资金不是权益）；保留
        # 本地日切/估算值并用 field_sources 显式标注缺失。
        balance = _broker_decimal(broker_account, "Balance")
        if balance is not None:
            equity = balance
            field_sources["equity"] = "BROKER"
        close_profit = _broker_decimal(broker_account, "CloseProfit")
        if close_profit is not None:
            realized = close_profit
            field_sources["realized"] = "BROKER"
        position_profit = _broker_decimal(broker_account, "PositionProfit")
        if position_profit is not None:
            unrealized = position_profit
            field_sources["unrealized"] = "BROKER"
        curr_margin = _broker_decimal(broker_account, "CurrMargin")
        if curr_margin is not None:
            margin_used = curr_margin
            field_sources["margin_used"] = "BROKER"
        available_broker = _broker_decimal(broker_account, "Available")
        if available_broker is not None:
            available = available_broker
            field_sources["available"] = "BROKER"
        else:
            available = equity - margin_used
            field_sources["available"] = (
                "DERIVED"
                if field_sources["equity"] == "BROKER"
                and field_sources["margin_used"] == "BROKER"
                else "ESTIMATE"
            )
        equity_source = (
            "BROKER" if field_sources["equity"] == "BROKER" else "LOCAL"
        )
    else:
        available = equity - margin_used
        field_sources["available"] = (
            "DERIVED" if field_sources["equity"] == "DAILY_PNL" else "ESTIMATE"
        )
        equity_source = "LOCAL"
    estimated_fields = [
        name for name, origin in field_sources.items() if origin == "ESTIMATE"
    ]
    risk = margin_used / equity if equity > Decimal("0") else None
    return {
        "equity": _fmt(equity),
        "equity_source": equity_source,
        "realized": _fmt(realized),
        "unrealized": _fmt(unrealized),
        "margin_used": _fmt(margin_used),
        "available": _fmt(available),
        "risk_ratio": _fmt(risk),
        # F-97：逐字段来源/估算标记，前端按字段展示而不是整体猜口径。
        "field_sources": field_sources,
        "estimated_fields": estimated_fields,
        "position_count": len(projection.positions),
        "initial_capital": _fmt(Decimal(str(settings.initial_capital))),
        "pnl_date": pnl_date.isoformat() if pnl_date else None,
        "pnl_account_id": scoped_account_id if usable_pnl else None,
        "pnl_instances": len(usable_pnl),
        # P2-01：account=单账号；owned=自有账号汇总（默认）；aggregate=显式全量。
        "pnl_scope": (
            "account"
            if scoped_account_id is not None
            else ("aggregate" if scope["aggregate"] else "owned")
        ),
        "daily_pnl_available": bool(usable_pnl),
        "estimated": equity_source == "LOCAL" and not usable_pnl,  # true = 无柜台权益的本地估算
        "source": source,
        "broker_checked_at": broker_checked_at,
        "account_id": scoped_account_id,
        "owner_id": scope["owner_id"],
        "scope": scope["scope"],
        "aggregate": scope["aggregate"],
    }
