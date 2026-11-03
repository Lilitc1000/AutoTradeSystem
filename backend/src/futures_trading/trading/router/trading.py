"""交易域查询 API（M3-a + P1 投影化）：持仓 / 订单 / 成交 / 信号 / 账户摘要。

P1 起数据源切换：持仓与账户摘要**从 trades 推导**（projections.py）——
FillWriter 落库 trade.fill，本模块聚合，杜绝双写不一致。账户摘要为
**本地估算**（初始资金 + 已实现 + 按最新价计浮动），有柜台日切
daily_pnl 时权益以其为准；CTP 账户查询（ReqQryTradingAccount）作为
后续精确化升级。

只读观测——永不直接下单（干预指令走专用通道，见 api_dashboard docstring）。
payload 与 Redis 频道 JSON 同构，前端 store 可直接消费。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...common.instrument_registry import get_instrument, known_symbols
from ...common.settings import settings
from ..application.account_service import AccountService
from ..application.projections import (
    DerivedPosition,
    estimate_account,
    project_trades,
)
from ..application.settlement import (
    SettlementPosition,
    import_settlement,
    parse_ctp_settlement,
    parse_settlement_csv,
)
from ..application.strategy_service import record_audit
from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.parquet_store import load_bars_df
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import DailyPnl, Order, Settlement, Signal, StrategyInstance, Trade
from .auth import CurrentUser

router = APIRouter(prefix="/api/trading", tags=["trading"])


def _fmt(value: Decimal | None) -> str | None:
    """Decimal → str（去尾零；format 'f' 避开 normalize 的科学计数法）。"""
    if value is None:
        return None
    return format(value.normalize(), "f")


async def _owned_account_ids(user: CurrentUser) -> list[int] | None:
    """普通用户 → 自己的账号 ids；管理员 → None（不过滤）。"""
    if user.role == "admin":
        return None
    rows = await AccountService().list_accounts(owner_id=user.id, is_admin=False)
    return [int(row["id"]) for row in rows]


def _is_admin(user: CurrentUser) -> bool:
    return user.role == "admin"


def _row_to_dict(row: Any) -> dict[str, Any]:
    """SQLAlchemy 行 → JSON 字典（Decimal → str 保精度，去尾零）。"""
    out: dict[str, Any] = {}
    for column in row.__table__.columns:
        value = getattr(row, column.name)
        if isinstance(value, Decimal):
            value = _fmt(value)
        elif isinstance(value, datetime):
            value = value.isoformat()
        out[column.name] = value
    return out


@asynccontextmanager
async def _session() -> AsyncIterator[Any]:
    async with database.session() as session:
        yield session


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


async def _last_prices() -> dict[str, Decimal]:
    """最新价：Redis 快照优先，回落日线收盘（估算浮动盈亏用）。"""
    prices: dict[str, Decimal] = {}
    bus = MessageBus()
    try:
        for symbol in known_symbols():
            snapshot = await bus.get_quote_snapshot(symbol)
            if snapshot is not None and snapshot.get("last"):
                try:
                    prices[symbol] = Decimal(str(snapshot["last"]))
                    continue
                except ArithmeticError:
                    pass
            df = load_bars_df(symbol, "day")
            if df is not None and not df.empty:
                prices[symbol] = Decimal(str(df["close"].iloc[-1]))
    finally:
        await bus.close()
    return prices


async def _load_trade_dicts(account_ids: list[int] | None = None) -> list[dict[str, Any]]:
    """trades JOIN orders → projections 输入 dict 列表（按 ts 正序）。"""
    async with _session() as session:
        stmt = select(Trade, Order).join(Order, Trade.order_pk == Order.id).order_by(Trade.ts)
        if account_ids is not None:
            stmt = stmt.where(Order.account_id.in_(account_ids))
        result = await session.execute(stmt)
        rows = result.all()
    trades: list[dict[str, Any]] = []
    for trade, order in rows:
        trades.append(
            {
                "instance_id": order.instance_id,
                "contract": order.contract,
                "symbol": order.symbol,
                "direction": order.direction,
                "offset": order.offset,
                "quantity": str(trade.quantity),
                "price": str(trade.price),
                "ts": trade.ts.isoformat() if isinstance(trade.ts, datetime) else str(trade.ts),
            }
        )
    return trades


def _position_to_dict(position: DerivedPosition) -> dict[str, Any]:
    return {
        "id": 0,
        "instance_id": position.instance_id,
        "contract": position.contract,
        "symbol": position.symbol,
        "direction": position.direction,
        "quantity": _fmt(position.quantity),
        "today_quantity": _fmt(position.today_quantity),
        "yesterday_quantity": _fmt(position.yesterday_quantity),
        "avg_price": _fmt(position.avg_price),
        "updated_at": None,
    }


@router.get("/positions")
async def list_positions(
    user: CurrentUser, instance_id: str | None = None
) -> dict[str, object]:
    """当前持仓（由 trades 推导，可按实例过滤；普通用户仅自己账号）。"""
    projection = project_trades(await _load_trade_dicts(await _owned_account_ids(user)))
    positions = [p for p in projection.positions if not instance_id or p.instance_id == instance_id]
    return {"positions": [_position_to_dict(p) for p in positions]}


@router.get("/orders")
async def list_orders(
    user: CurrentUser,
    status: str | None = Query(default=None, description="PENDING/SUBMITTED/PARTIAL/FILLED/CANCELLED/REJECTED"),
    instance_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, object]:
    """订单列表（默认最新 100 条，可按状态/实例过滤）。"""
    account_ids = await _owned_account_ids(user)
    async with _session() as session:
        stmt = select(Order).order_by(Order.created_at.desc()).limit(limit)
        if account_ids is not None:
            stmt = stmt.where(Order.account_id.in_(account_ids))
        if status:
            stmt = stmt.where(Order.status == status.upper())
        if instance_id:
            stmt = stmt.where(Order.instance_id == instance_id)
        rows = (await session.execute(stmt)).scalars().all()
    return {"orders": [_row_to_dict(r) for r in rows]}


@router.get("/trades")
async def list_trades(
    user: CurrentUser, limit: int = Query(default=100, ge=1, le=500)
) -> dict[str, object]:
    """成交明细（append-only，最新在前）。"""
    account_ids = await _owned_account_ids(user)
    async with _session() as session:
        stmt = select(Trade).order_by(Trade.ts.desc()).limit(limit)
        if account_ids is not None:
            stmt = stmt.join(Order, Trade.order_pk == Order.id).where(
                Order.account_id.in_(account_ids)
            )
        rows = (await session.execute(stmt)).scalars().all()
    return {"trades": [_row_to_dict(r) for r in rows]}


@router.get("/signals")
async def list_signals(
    user: CurrentUser, limit: int = Query(default=50, ge=1, le=200)
) -> dict[str, object]:
    """信号历史（最新在前）；普通用户仅自己的策略实例。"""
    async with _session() as session:
        stmt = select(Signal).order_by(Signal.id.desc()).limit(limit)
        if not _is_admin(user):
            owned_instances = select(StrategyInstance.instance_id).where(
                StrategyInstance.owner_id == user.id
            )
            stmt = stmt.where(Signal.instance_id.in_(owned_instances))
        rows = (await session.execute(stmt)).scalars().all()
    return {"signals": [_row_to_dict(r) for r in rows]}


@router.get("/account-summary")
async def account_summary(user: CurrentUser) -> dict[str, object]:
    """账户摘要（P1 本地估算）：权益/可用/保证金占用/风险度/盈亏。

    初始资金：settings.initial_capital（ATS_INITIAL_CAPITAL，默认 100 万）。
    权益 = 初始 + 已实现 + 浮动（按最新价）；风险度 = 保证金占用 / 权益。
    有日切 daily_pnl 时权益/盈亏改用柜台口径（estimated=false）。
    """
    account_ids = await _owned_account_ids(user)
    trades = await _load_trade_dicts(account_ids)
    projection = project_trades(trades)
    prices = await _last_prices()
    estimate = estimate_account(
        projection,
        prices,
        _instrument_params(),
        Decimal(str(settings.initial_capital)),
    )

    async with _session() as session:
        pnl_stmt = select(DailyPnl).order_by(DailyPnl.date.desc()).limit(1)
        if account_ids is not None:
            owned_instances = select(StrategyInstance.instance_id).where(
                StrategyInstance.owner_id == user.id
            )
            pnl_stmt = pnl_stmt.where(DailyPnl.instance_id.in_(owned_instances))
        pnl = (await session.execute(pnl_stmt)).scalars().first()

    equity = estimate.equity
    realized = estimate.realized
    unrealized = estimate.unrealized
    if pnl is not None and Decimal(pnl.equity) > Decimal("0"):
        # 柜台日切口径优先（权益/盈亏），保证金/风险度仍用本地估算
        equity = Decimal(pnl.equity)
        realized = Decimal(pnl.realized)
        unrealized = Decimal(pnl.unrealized)
    risk = estimate.margin_used / equity if equity > Decimal("0") else Decimal("0")

    return {
        "equity": _fmt(equity),
        "realized": _fmt(realized),
        "unrealized": _fmt(unrealized),
        "margin_used": _fmt(estimate.margin_used),
        "available": _fmt(equity - estimate.margin_used),
        "risk_ratio": _fmt(risk),
        "position_count": len(projection.positions),
        "initial_capital": _fmt(Decimal(str(settings.initial_capital))),
        "pnl_date": pnl.date.isoformat() if pnl else None,
        "estimated": pnl is None,  # true = 本地估算口径（无柜台日切）
    }


class SettlementPositionIn(BaseModel):
    contract: str = Field(min_length=1, max_length=32)
    direction: str = Field(pattern="^(LONG|SHORT|买|卖)$")
    quantity: Decimal
    avg_price: Decimal | None = None


class SettlementCtpIn(BaseModel):
    text: str = Field(min_length=1)
    source: str = Field(default="ctp", min_length=1, max_length=32)


class SettlementCsvIn(BaseModel):
    text: str = Field(min_length=1)
    date: datetime | None = None
    source: str = Field(default="broker", min_length=1, max_length=32)


class SettlementImportIn(BaseModel):
    date: datetime
    source: str = Field(min_length=1, max_length=32)
    positions: list[SettlementPositionIn] = Field(default_factory=list)
    equity: Decimal | None = None
    cash: dict[str, Decimal] = Field(default_factory=dict)


@router.post("/settlements/import")
async def import_settlement_file(payload: SettlementImportIn, user: CurrentUser) -> dict[str, object]:
    """导入归一化结算单并做持仓对账（M4-E-C；仅管理员）。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可导入结算单")
    positions = [
        SettlementPosition(
            contract=item.contract,
            direction=item.direction,
            quantity=item.quantity,
            avg_price=item.avg_price,
        )
        for item in payload.positions
    ]
    result = await import_settlement(
        date=payload.date,
        source=payload.source,
        positions=positions,
        equity=payload.equity,
        cash=payload.cash,
    )
    await record_audit(
        "settlement.import",
        user.username,
        {
            "date": result["date"],
            "source": result["source"],
            "ok": result["ok"],
            "position_diffs": len(result["position_diffs"]),
        },
    )
    return result


@router.post("/settlements/import-ctp")
async def import_settlement_ctp(payload: SettlementCtpIn, user: CurrentUser) -> dict[str, object]:
    """导入 CTP/期货公司标准文本结算单（仅管理员）。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可导入结算单")
    try:
        parsed = parse_ctp_settlement(payload.text)
    except (ValueError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=f"CTP 结算单解析失败：{exc}") from exc
    if parsed["equity"] is None and not parsed["positions"]:
        raise HTTPException(status_code=422, detail="CTP 结算单未识别到资金或持仓")
    result = await import_settlement(
        date=parsed["date"],
        source=payload.source,
        positions=parsed["positions"],
        equity=parsed["equity"],
        cash=parsed["cash"],
    )
    await record_audit(
        "settlement.import",
        user.username,
        {
            "date": result["date"],
            "source": result["source"],
            "ok": result["ok"],
            "position_diffs": len(result["position_diffs"]),
            "format": "ctp",
        },
    )
    return result


@router.post("/settlements/import-csv")
async def import_settlement_csv(payload: SettlementCsvIn, user: CurrentUser) -> dict[str, object]:
    """导入归一化结算 CSV（中文/英文表头；仅管理员）。"""
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可导入结算单")
    try:
        groups = parse_settlement_csv(
            payload.text, default_date=payload.date, default_source=payload.source
        )
    except (ValueError, ArithmeticError) as exc:
        raise HTTPException(status_code=422, detail=f"结算 CSV 解析失败：{exc}") from exc
    if not groups:
        raise HTTPException(status_code=422, detail="结算 CSV 没有有效持仓行")
    results = []
    for group in groups:
        result = await import_settlement(
            date=group["date"],
            source=group["source"],
            positions=group["positions"],
        )
        results.append(result)
        await record_audit(
            "settlement.import",
            user.username,
            {
                "date": result["date"],
                "source": result["source"],
                "ok": result["ok"],
                "position_diffs": len(result["position_diffs"]),
            },
        )
    return {"imported": len(results), "results": results}


@router.get("/settlements")
async def list_settlements(
    user: CurrentUser, limit: int = Query(default=50, ge=1, le=200)
) -> dict[str, object]:
    account_ids = await _owned_account_ids(user)
    async with _session() as session:
        stmt = select(Settlement).order_by(Settlement.date.desc()).limit(limit)
        if account_ids is not None:
            sources = [f"ctp:{account_id}" for account_id in account_ids]
            stmt = stmt.where(Settlement.source.in_(sources))
        rows = (await session.execute(stmt)).scalars().all()
    return {"settlements": [_row_to_dict(row) for row in rows]}


@router.get("/reconciliation")
async def reconciliation_status(user: CurrentUser) -> dict[str, object]:
    """交易出口最近一次 CTP 持仓/委托/成交对账结果（M4-E A）。

    trade_gateway 每 60s 写入 Redis；对账未通过时会阻断报单。未知表示
    交易出口尚未完成首次对账或 Redis 状态已过期。
    """
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="仅管理员可查看全局对账状态")
    import redis.asyncio as redis

    from ...common.settings import settings

    key = f"{settings.redis_key_prefix}:trade:reconcile"
    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        raw = await client.get(key)
        if raw is None:
            return {"ok": False, "status": "unknown", "checked_at": None, "diffs": []}
        return {"status": "ready", **json.loads(raw)}
    finally:
        await client.aclose()


@router.get("/heartbeat")
async def worker_heartbeat(user: CurrentUser) -> dict[str, object]:
    """三 worker 心跳快照。

    key 与 ProcessBase/strategy_core 写入侧一致：
    `{prefix}:proc:{name}:hb`（时间戳，TTL 15s）+ `:mem`（RSS KB）。
    此前误用 `heartbeat:{name}` 导致前端全显离线（实修）。
    """
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="仅管理员可查看全局进程心跳")
    import redis.asyncio as redis

    from ...common.settings import settings

    prefix = settings.redis_key_prefix
    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        # M3-e2 起 trade_gateway 成为独立进程（交易出口）——重新纳入监控；
        # 未启用该服务时显示离线属正常
        names = ("md_gateway", "strategy_core", "trade_gateway")
        beats: dict[str, object] = {}
        for name in names:
            ts = await client.get(f"{prefix}:proc:{name}:hb")
            mem = await client.get(f"{prefix}:proc:{name}:mem")
            if ts:
                beats[name] = {"ts": ts, "mem_kb": int(mem) if mem else None}
            else:
                beats[name] = None
    finally:
        await client.close()
    return {"heartbeats": beats}
