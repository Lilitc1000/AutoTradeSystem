"""交易域 API（M3-a + P1 投影化）：持仓 / 订单 / 成交 / 信号 / 账户摘要。

P1 起数据源切换：持仓与账户摘要**从 trades 推导**（projections.py）——
FillWriter 落库 trade.fill，本模块聚合，杜绝双写不一致。账户摘要为
**本地估算**（初始资金 + 已实现 + 按最新价计浮动），有柜台日切
daily_pnl 时权益以其为准；CTP 账户查询（ReqQryTradingAccount）作为
后续精确化升级。

只读观测为主——下单走 manual_order，撤单（W1-06）也**只发布
`trade.order.cancel` 总线事件**，由 trade_gateway（单一交易出口）调用
ExecutionService/CTP；本模块永不直连 CTP、不开第二交易会话。
payload 与 Redis 频道 JSON 同构，前端 store 可直接消费。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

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
from ..infrastructure.persistence.models import (
    DailyPnl,
    Order,
    Settlement,
    Signal,
    StrategyInstance,
    Trade,
    TradeAccount,
)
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
    """trades JOIN orders → projections 输入 dict 列表（按 ts 正序）。

    P1-2：账号归属以 ``coalesce(Trade.account_id, Order.account_id)`` 为准。
    不能用 OR 匹配两侧——否则「订单 A + 成交 B」这类不一致历史行会同时出现
    在 A、B 两个账号的投影里（跨账号混算）。
    """
    async with _session() as session:
        stmt = select(Trade, Order).join(Order, Trade.order_pk == Order.id).order_by(Trade.ts)
        if account_ids is not None:
            stmt = stmt.where(
                func.coalesce(Trade.account_id, Order.account_id).in_(account_ids)
            )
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


async def _broker_position_snapshot(
    account_ids: list[int] | None,
) -> tuple[list[dict[str, Any]], str | None, bool, bool]:
    """读取 trade_gateway 写入的柜台持仓快照 → (positions, checked_at, ok, available)。

    注意：API 不直接持有 CTP 会话；trade_gateway 是唯一交易连接。
    """
    if not account_ids:
        return [], None, False, False
    import redis.asyncio as redis

    client = redis.from_url(settings.redis_url, decode_responses=True)
    out: list[dict[str, Any]] = []
    checked_at: str | None = None
    ok = True
    available = False
    try:
        for account_id in account_ids:
            raw = await client.get(
                f"{settings.redis_key_prefix}:trade:broker_positions:{account_id}"
            )
            if not raw:
                continue
            available = True
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                continue
            checked_at = max(checked_at or "", str(payload.get("checked_at") or "")) or None
            ok = ok and bool(payload.get("ok"))
            for row in payload.get("positions") or []:
                quantity = Decimal(str(row.get("Position", "0") or "0"))
                if quantity <= 0:
                    continue
                contract = str(row.get("InstrumentID", ""))
                symbol = "".join(ch for ch in contract if not ch.isdigit())
                direction = "SHORT" if str(row.get("PosiDirection", "2")) == "3" else "LONG"
                avg: Decimal | None = None
                cost = Decimal(str(row.get("PositionCost", "0") or "0"))
                try:
                    instrument = get_instrument(symbol, contract)
                    if cost != 0 and quantity > 0 and instrument.multiplier > 0:
                        avg = abs(cost) / (quantity * instrument.multiplier)
                except KeyError:
                    pass
                out.append(
                    {
                        "id": 0,
                        "account_id": account_id,
                        "instance_id": "broker",
                        "contract": contract,
                        "symbol": symbol,
                        "direction": direction,
                        "quantity": _fmt(quantity),
                        "today_quantity": _fmt(Decimal(str(row.get("TodayPosition", "0") or "0"))),
                        "yesterday_quantity": _fmt(Decimal(str(row.get("YdPosition", "0") or "0"))),
                        "avg_price": _fmt(avg),
                        "updated_at": payload.get("checked_at"),
                        "source": "BROKER",
                    }
                )
    except Exception:  # noqa: BLE001 - Redis 不可用时回退本地投影
        return [], None, False, False
    finally:
        await client.aclose()
    return out, checked_at, ok, available


async def _broker_account_snapshot(account_id: int) -> tuple[dict[str, Any] | None, str | None]:
    """读取柜台资金快照（trade_gateway 对账时写入）。"""
    import redis.asyncio as redis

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
        "source": "LOCAL",
    }


@router.get("/positions")
async def list_positions(
    user: CurrentUser,
    instance_id: str | None = None,
    account_id: int | None = None,
) -> dict[str, object]:
    """当前持仓：默认展示柜台上报仓位，缺失柜台快照时回退本地成交投影。"""
    owned = await _owned_account_ids(user)
    if account_id is not None:
        if owned is not None and account_id not in owned:
            raise HTTPException(status_code=404, detail=f"交易账号 {account_id} 不存在")
        target_ids: list[int] | None = [account_id]
    else:
        target_ids = owned
    projection = project_trades(await _load_trade_dicts(target_ids))
    local = [
        _position_to_dict(p)
        for p in projection.positions
        if not instance_id or p.instance_id == instance_id
    ]
    broker: list[dict[str, Any]] = []
    checked_at: str | None = None
    broker_ok = False
    broker_available = False
    if instance_id is None:
        if target_ids is None:
            async with _session() as session:
                snapshot_ids = list(
                    (await session.execute(select(TradeAccount.id))).scalars().all()
                )
        else:
            snapshot_ids = target_ids
        broker, checked_at, broker_ok, broker_available = await _broker_position_snapshot(snapshot_ids)
    # 柜台快照存在时以柜台为账户持仓权威；本地投影保留给实例归因/诊断。
    positions = broker if broker_available else local
    return {
        "positions": positions,
        "local_positions": local,
        "broker_positions": broker,
        "source": "BROKER" if broker_available else "LOCAL",
        "broker_available": broker_available,
        "broker_ok": broker_ok,
        "broker_checked_at": checked_at,
        "account_id": account_id,
        # account_id=None 表示管理员/多账号全量视图（显式标注，不当作单账号口径）。
        "aggregate": account_id is None,
    }


@router.get("/orders")
async def list_orders(
    user: CurrentUser,
    status: str | None = Query(default=None, description="PENDING/SUBMITTED/PARTIAL/FILLED/CANCELLED/REJECTED"),
    instance_id: str | None = None,
    account_id: int | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, object]:
    """订单列表（默认最新 100 条，可按账号/状态/实例过滤）。"""
    account_ids = await _owned_account_ids(user)
    if account_id is not None:
        if account_ids is not None and account_id not in account_ids:
            raise HTTPException(status_code=404, detail=f"交易账号 {account_id} 不存在")
        account_ids = [account_id]
    async with _session() as session:
        stmt = select(Order).order_by(Order.created_at.desc()).limit(limit)
        if account_ids is not None:
            stmt = stmt.where(Order.account_id.in_(account_ids))
        if status:
            stmt = stmt.where(Order.status == status.upper())
        if instance_id:
            stmt = stmt.where(Order.instance_id == instance_id)
        rows = (await session.execute(stmt)).scalars().all()
    return {
        "orders": [_row_to_dict(r) for r in rows],
        "account_id": account_id,
        "aggregate": account_id is None,
    }


# W1-06：仅非终态订单可撤；终态重复撤单 409 + 明确提示（幂等语义）。
CANCELLABLE_ORDER_STATUSES = frozenset({"PENDING", "SUBMITTED", "PARTIAL"})


class CancelOrderIn(BaseModel):
    """撤单请求。account_id 缺省时普通用户用当前激活账号。"""

    account_id: int | None = Field(
        default=None, description="交易账号；缺省用当前用户的激活账号"
    )
    reason: str | None = Field(default=None, max_length=200)


async def _resolve_cancel_account(
    order: Order, user: CurrentUser, explicit: int | None
) -> int:
    """解析撤单目标账号并做归属校验（越权一律 404，不泄露订单存在性）。"""
    owned = await _owned_account_ids(user)
    if explicit is not None:
        if owned is not None and explicit not in owned:
            raise HTTPException(status_code=404, detail=f"交易账号 {explicit} 不存在")
        if order.account_id is None or int(order.account_id) != explicit:
            raise HTTPException(status_code=404, detail=f"订单 {order.order_id} 不存在")
        return explicit
    if _is_admin(user):
        # 管理员可跨账号；缺省用订单自身账号（不要求管理员持有激活账号）。
        if order.account_id is None:
            raise HTTPException(
                status_code=409,
                detail=f"订单 {order.order_id} 缺少交易账号，无法路由撤单",
            )
        return int(order.account_id)
    active = (
        await AccountService().get_active_id(owner_id=user.id)
        if getattr(user, "id", None) is not None
        else None
    )
    if active is None:
        raise HTTPException(
            status_code=409, detail="当前用户没有激活交易账号，请先激活后再撤单"
        )
    if order.account_id is None or int(order.account_id) != int(active):
        raise HTTPException(status_code=404, detail=f"订单 {order.order_id} 不存在")
    return int(active)


@router.post("/orders/{order_id}/cancel", status_code=202)
async def cancel_order(
    order_id: str,
    user: CurrentUser,
    payload: CancelOrderIn | None = None,
) -> dict[str, object]:
    """系统撤单（W1-06）：写 audit → 发布 `trade.order.cancel` → 返回 202。

    本接口不直连 CTP；trade_gateway 路由到账号会话并做 fail-closed 撤单。
    调用方应轮询 ``GET /api/trading/orders`` 直至 ``status=CANCELLED``。
    """
    async with _session() as session:
        order = (
            await session.execute(select(Order).where(Order.order_id == order_id))
        ).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=404, detail=f"订单 {order_id} 不存在")
    target_account = await _resolve_cancel_account(
        order, user, payload.account_id if payload is not None else None
    )

    status = str(order.status).upper()
    if status not in CANCELLABLE_ORDER_STATUSES:
        # 重复撤单/迟到请求：明确 409，但留审计便于追溯（不发布总线、不碰 CTP）。
        detail = (
            "订单已撤销（重复撤单无需处理）"
            if status == "CANCELLED"
            else f"订单已终态 {status}，无法撤单"
        )
        await record_audit(
            "order.cancel.request",
            user.username,
            {
                "order_id": order.order_id,
                "account_id": target_account,
                "contract": order.contract,
                "before_status": status,
                "result": "already_terminal",
                "reason": payload.reason if payload is not None else None,
            },
        )
        raise HTTPException(status_code=409, detail=detail)

    # P0 审计先行：无法追溯的撤单请求比拒绝更危险；审计失败即不投递。
    await record_audit(
        "order.cancel.request",
        user.username,
        {
            "order_id": order.order_id,
            "account_id": target_account,
            "contract": order.contract,
            "direction": order.direction,
            "offset": order.offset,
            "quantity": str(order.quantity),
            "filled_quantity": str(order.filled_quantity),
            "before_status": status,
            "order_ref": order.order_ref,
            "front_id": order.front_id,
            "session_id": order.session_id,
            "result": "requested",
            "reason": payload.reason if payload is not None else None,
        },
    )

    bus = MessageBus()
    try:
        await bus.publish_order_cancel(
            {
                "order_id": order.order_id,
                "account_id": target_account,
                "actor": user.username,
                "reason": payload.reason if payload is not None else None,
                "requested_at": datetime.now(UTC).isoformat(),
            }
        )
    finally:
        await bus.close()
    return {
        "accepted": True,
        "order_id": order.order_id,
        "account_id": target_account,
        "status": status,
        "note": "撤单请求已投递 trade.order.cancel；请轮询订单状态至 CANCELLED",
    }


@router.get("/trades")
async def list_trades(
    user: CurrentUser,
    account_id: int | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, object]:
    """成交明细（append-only，最新在前；可按账号过滤）。"""
    account_ids = await _owned_account_ids(user)
    if account_id is not None:
        if account_ids is not None and account_id not in account_ids:
            raise HTTPException(status_code=404, detail=f"交易账号 {account_id} 不存在")
        account_ids = [account_id]
    async with _session() as session:
        stmt = select(Trade)
        if account_ids is not None:
            # P1-2：按 coalesce(trade.account_id, order.account_id) 归属，
            # 订单/成交账号不一致的历史行不会同时泄露到两个账号。
            stmt = stmt.outerjoin(Order, Trade.order_pk == Order.id).where(
                func.coalesce(Trade.account_id, Order.account_id).in_(account_ids)
            )
        stmt = stmt.order_by(Trade.ts.desc()).limit(limit)
        rows = (await session.execute(stmt)).scalars().all()
    return {
        "trades": [_row_to_dict(r) for r in rows],
        "account_id": account_id,
        "aggregate": account_id is None,
    }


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
async def account_summary(user: CurrentUser, account_id: int | None = None) -> dict[str, object]:
    """账户摘要：优先柜台资金快照，缺失时回退本地估算。"""
    account_ids = await _owned_account_ids(user)
    if account_id is not None:
        if account_ids is not None and account_id not in account_ids:
            raise HTTPException(status_code=404, detail=f"交易账号 {account_id} 不存在")
        account_ids = [account_id]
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
        pnl_rows: list[DailyPnl] = []
        if account_id is not None:
            # P1-6：账号明确时聚合该账号下所有实例的最新日切快照。
            # 不能用任意单行（某个实例）冒充实账号汇总。
            rows = (
                (
                    await session.execute(
                        select(DailyPnl)
                        .where(DailyPnl.account_id == account_id)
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
        # account_id=None 是全量/多账号视图：日切快照不可用，绝不拿单行
        # 冒充“汇总”；相关字段置空并由 aggregate/pnl_scope 显式标注。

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
    if account_id is not None:
        broker_account, broker_checked_at = await _broker_account_snapshot(account_id)
    source = "LOCAL"
    if broker_account:
        source = "BROKER"
        # W2-05：equity = 客户权益 Balance；available 才是 Available。
        balance_raw = broker_account.get("Balance")
        equity = Decimal(str(balance_raw)) if balance_raw not in (None, "") else equity
        available_raw = broker_account.get("Available")
        available = (
            Decimal(str(available_raw))
            if available_raw not in (None, "")
            else equity - estimate.margin_used
        )
        margin_used = Decimal(str(broker_account.get("CurrMargin") or "0"))
        realized = Decimal(str(broker_account.get("CloseProfit") or "0"))
        unrealized = Decimal(str(broker_account.get("PositionProfit") or "0"))
    else:
        available = equity - estimate.margin_used
        margin_used = estimate.margin_used
    risk = margin_used / equity if equity > Decimal("0") else Decimal("0")
    return {
        "equity": _fmt(equity),
        "realized": _fmt(realized),
        "unrealized": _fmt(unrealized),
        "margin_used": _fmt(margin_used),
        "available": _fmt(available),
        "risk_ratio": _fmt(risk),
        "position_count": len(projection.positions),
        "initial_capital": _fmt(Decimal(str(settings.initial_capital))),
        "pnl_date": pnl_date.isoformat() if pnl_date else None,
        "pnl_account_id": account_id if usable_pnl else None,
        "pnl_instances": len(usable_pnl),
        "pnl_scope": "account" if account_id is not None else "aggregate",
        "daily_pnl_available": bool(usable_pnl),
        "estimated": source == "LOCAL" and not usable_pnl,  # true = 无柜台日切的本地估算
        "source": source,
        "broker_checked_at": broker_checked_at,
        "account_id": account_id,
        "aggregate": account_id is None,
    }


class SettlementPositionIn(BaseModel):
    contract: str = Field(min_length=1, max_length=32)
    direction: str = Field(pattern="^(LONG|SHORT|买|卖)$")
    quantity: Decimal
    avg_price: Decimal | None = None


class SettlementCtpIn(BaseModel):
    text: str = Field(min_length=1)
    # P1-4：新导入必须显式归属账号，禁止再写 NULL/跨账号 diff 的结算行。
    account_id: int = Field(description="结算单所属交易账号（必填）")
    source: str = Field(default="ctp", min_length=1, max_length=32)


class SettlementCsvIn(BaseModel):
    text: str = Field(min_length=1)
    account_id: int = Field(description="结算单所属交易账号（必填）")
    date: datetime | None = None
    source: str = Field(default="broker", min_length=1, max_length=32)


class SettlementImportIn(BaseModel):
    date: datetime
    source: str = Field(min_length=1, max_length=32)
    account_id: int = Field(description="结算单所属交易账号（必填）")
    positions: list[SettlementPositionIn] = Field(default_factory=list)
    equity: Decimal | None = None
    cash: dict[str, Decimal] = Field(default_factory=dict)


async def _ensure_account_exists(account_id: int) -> None:
    async with _session() as session:
        if await session.get(TradeAccount, account_id) is None:
            raise HTTPException(status_code=404, detail=f"交易账号 {account_id} 不存在")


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
    await _ensure_account_exists(payload.account_id)
    result = await import_settlement(
        date=payload.date,
        source=payload.source,
        account_id=payload.account_id,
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
    await _ensure_account_exists(payload.account_id)
    result = await import_settlement(
        date=parsed["date"],
        source=payload.source,
        account_id=payload.account_id,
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
    await _ensure_account_exists(payload.account_id)
    results = []
    for group in groups:
        result = await import_settlement(
            date=group["date"],
            source=group["source"],
            account_id=payload.account_id,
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
    user: CurrentUser,
    account_id: int | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, object]:
    account_ids = await _owned_account_ids(user)
    if account_id is not None:
        if account_ids is not None and account_id not in account_ids:
            raise HTTPException(status_code=404, detail=f"交易账号 {account_id} 不存在")
        account_ids = [account_id]
    async with _session() as session:
        stmt = select(Settlement)
        if account_ids is not None:
            # 普通用户只能看自己账号；历史 NULL 归属行不返回（不猜归属）。
            stmt = stmt.where(Settlement.account_id.in_(account_ids))
        stmt = stmt.order_by(Settlement.date.desc()).limit(limit)
        rows = (await session.execute(stmt)).scalars().all()
    return {
        "settlements": [_row_to_dict(row) for row in rows],
        "account_id": account_id,
        "aggregate": account_id is None,
    }


def _reconcile_status_from_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    if payload is None:
        return {"ok": False, "status": "unknown", "checked_at": None, "diffs": []}
    return {
        **payload,
        "status": payload.get("status") or ("ready" if payload.get("ok") else "error"),
    }


@router.get("/reconciliation")
async def reconciliation_status(
    user: CurrentUser, account_id: int | None = None
) -> dict[str, object]:
    """交易出口最近一次 CTP 对账结果（W2-09：按账号隔离）。

    有 account_id 时只读 ``trade:reconcile:<account_id>``；旧全局键仅当
    账号键不存在时兼容读取并标注 ``legacy=true``，不作为唯一判定来源。
    """
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="仅管理员可查看对账状态")
    import redis.asyncio as redis

    from ...common.settings import settings

    legacy_key = f"{settings.redis_key_prefix}:trade:reconcile"
    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        if account_id is not None:
            async with _session() as session:
                if await session.get(TradeAccount, account_id) is None:
                    raise HTTPException(
                        status_code=404, detail=f"交易账号 {account_id} 不存在"
                    )
            raw = await client.get(f"{legacy_key}:{account_id}")
            source = "account"
            if raw is None:
                raw = await client.get(legacy_key)
                source = "legacy"
            if raw is None:
                return {
                    "ok": False,
                    "status": "unknown",
                    "checked_at": None,
                    "diffs": [],
                    "account_id": account_id,
                    "source": source,
                }
            payload = _reconcile_status_from_payload(json.loads(raw))
            payload.update({"account_id": account_id, "source": source})
            return payload

        async with _session() as session:
            account_ids = list(
                (await session.execute(select(TradeAccount.id).order_by(TradeAccount.id)))
                .scalars()
                .all()
            )
        accounts: dict[str, Any] = {}
        for target in account_ids:
            raw = await client.get(f"{legacy_key}:{target}")
            accounts[str(target)] = (
                _reconcile_status_from_payload(json.loads(raw)) if raw else None
            )
        legacy_raw = await client.get(legacy_key)
        known = [item for item in accounts.values() if item is not None]
        if not known and legacy_raw is None:
            return {
                "ok": False,
                "status": "unknown",
                "checked_at": None,
                "diffs": [],
                "account_id": None,
                "accounts": accounts,
                "source": "account",
            }
        return {
            "ok": bool(known) and all(bool(item.get("ok")) for item in known),
            "status": (
                "unknown"
                if not known
                else "ready"
                if all(bool(item.get("ok")) for item in known)
                else "error"
            ),
            "checked_at": max(
                (str(item.get("checked_at") or "") for item in known), default=None
            )
            or None,
            "diffs": [
                f"账号 {target}: {diff}"
                for target, item in accounts.items()
                if item
                for diff in (item.get("position_diffs") or [])
                + (item.get("order_diffs") or [])
                + (item.get("trade_diffs") or [])
            ],
            "account_id": None,
            "accounts": accounts,
            "legacy": (
                _reconcile_status_from_payload(json.loads(legacy_raw))
                if legacy_raw
                else None
            ),
            "source": "account",
        }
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
