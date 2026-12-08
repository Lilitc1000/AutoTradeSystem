"""成交与信号只读路由（G-01-E1-C）：成交列表/详情、信号历史。

从 ``trading.py`` 原样迁出，保持 path/method/schema/tags/operationId 不变。
FIFO 盈亏与 ``unknown_fields`` 口径、账号归属 ``coalesce(trade, order)`` 均
沿用原实现，不做语义调整。
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import and_, func, or_, select

from ...common.types import ZERO
from ..application.execution.projections import PNL_SOURCE_UNKNOWN, trade_pnl
from ..infrastructure.persistence.models import (
    Order,
    Signal,
    StrategyInstance,
    Trade,
)
from . import trading_shared as shared
from .account_scope import resolve_account_scope
from .auth import CurrentUser
from .trading_shared import (
    _fmt,
    _is_admin,
    _owned_account_ids,
    _row_to_dict,
    _session,
    _trade_time_bound,
)

router = APIRouter()


def _trade_not_found(trade_pk: int) -> HTTPException:
    """成交详情 404（新增端点错误体：code + 可展示中文 + context）。"""
    return HTTPException(
        status_code=404,
        detail={
            "code": "TRADE_NOT_FOUND",
            "message": f"成交 {trade_pk} 不存在",
            "context": {"trade_pk": trade_pk},
        },
    )


def _trade_pnl_input(trade: Trade, order: Order) -> dict[str, object]:
    """Trade+Order → trade_pnl 输入（与 projections 的成交 dict 同构）。"""
    return {
        "id": trade.id,
        "contract": order.contract,
        "direction": order.direction,
        "offset": order.offset,
        "quantity": str(trade.quantity),
        "price": str(trade.price),
        "ts": trade.ts.isoformat() if isinstance(trade.ts, datetime) else str(trade.ts),
        "trade_date": trade.trade_date,
    }


def _trade_scope_key(trade: Trade, order: Order) -> tuple[int | None, str]:
    """成交归属键：``(coalesce(Trade.account_id, Order.account_id), contract)``。"""
    account_id = trade.account_id if trade.account_id is not None else order.account_id
    return (int(account_id) if account_id is not None else None, str(order.contract))


async def _trade_pnl_map(rows: list[tuple[Trade, Order]]) -> dict[int, str | None]:
    """批量计算列表每笔成交的 FIFO 盈亏（C06），口径复用 C06b。

    按 ``(归属账号, 合约)`` 分组一次性取全量成交重放（避免逐行 N+1），
    再对目标成交调用同一个 ``trade_pnl``；不可算（配对不足/开仓）返回
    ``None``，不返回 0 冒充有效值。
    """
    keys = {_trade_scope_key(trade, order) for trade, order in rows}
    grouped: dict[tuple[int | None, str], list[dict[str, object]]] = {}
    if keys:
        scope = func.coalesce(Trade.account_id, Order.account_id)
        conditions = []
        for account_key, contract_key in keys:
            condition = Order.contract == contract_key
            if account_key is None:
                condition = and_(
                    condition, Trade.account_id.is_(None), Order.account_id.is_(None)
                )
            else:
                condition = and_(condition, scope == account_key)
            conditions.append(condition)
        stmt = (
            select(Trade, Order)
            .join(Order, Trade.order_pk == Order.id)
            .where(or_(*conditions))
            .order_by(Trade.ts, Trade.id)
        )
        async with _session() as session:
            all_rows = (await session.execute(stmt)).all()
        for trade, order in all_rows:
            grouped.setdefault(_trade_scope_key(trade, order), []).append(
                _trade_pnl_input(trade, order)
            )
    out: dict[int, str | None] = {}
    for trade, order in rows:
        result = trade_pnl(grouped.get(_trade_scope_key(trade, order), []), int(trade.id))
        out[int(trade.id)] = _fmt(result.pnl)
    return out


@router.get("/trades")
async def list_trades(
    user: CurrentUser,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
    # 不用 Query(None)：路由被测试直接调用时默认值必须是真正的 None/str。
    contract: str | None = None,
    direction: str | None = None,
    offset: str | None = None,
    start: str | None = None,
    end: str | None = None,
    page: Annotated[int, Query(ge=1, description="页码（1 起）")] = 1,
    limit: Annotated[int, Query(ge=1, le=500, description="每页条数（1–500）")] = 20,
) -> dict[str, object]:
    """成交明细（append-only，最新在前；可按账号/合约/方向/开平/时间范围过滤）。

    P2-01：默认只查当前用户自有账号；``owner_id``/``aggregate`` 需管理员显式传入。

    W12-B1-C06：列表项在既有字段上补充订单维度
    ``order_id/instance_id/symbol/contract/direction/offset`` 与 FIFO
    ``pnl``（不可算为 null）；新增 ``contract``/``start``/``end`` 用于
    K 线按范围取标记。既有字段不变。

    R-26：新增 ``page``/``limit``/``total`` 与 ``direction``/``offset`` 筛选；
    排序固定 ``ts DESC, id DESC``，``total`` 为筛选后全量。
    """
    scope = await resolve_account_scope(
        user,
        account_id=account_id,
        owner_id=owner_id,
        aggregate=aggregate,
        db=shared.database,
    )
    account_ids = scope["account_ids"]
    start_at = _trade_time_bound(start, "start")
    end_at = _trade_time_bound(end, "end")
    if start_at is not None and end_at is not None and start_at > end_at:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "TRADE_TIME_RANGE_INVALID",
                "message": "start 不能晚于 end",
                "context": {"start": start, "end": end},
            },
        )
    conditions: list[Any] = []
    if account_ids is not None:
        conditions.append(
            func.coalesce(Trade.account_id, Order.account_id).in_(account_ids)
        )
    if contract:
        conditions.append(Order.contract == contract)
    if direction:
        conditions.append(Order.direction == direction.upper())
    if offset:
        conditions.append(Order.offset == offset.upper())
    if start_at is not None:
        conditions.append(Trade.ts >= start_at)
    if end_at is not None:
        conditions.append(Trade.ts <= end_at)
    async with _session() as session:
        # C06：需要订单维度字段，统一 outerjoin；归属仍按
        # coalesce(trade.account_id, order.account_id)（P1-2），历史行不串账号。
        total = int(
            (
                await session.scalar(
                    select(func.count())
                    .select_from(Trade)
                    .outerjoin(Order, Trade.order_pk == Order.id)
                    .where(*conditions)
                )
            )
            or 0
        )
        stmt = (
            select(Trade, Order)
            .outerjoin(Order, Trade.order_pk == Order.id)
            .where(*conditions)
            .order_by(Trade.ts.desc(), Trade.id.desc())
            .offset((page - 1) * limit)
            .limit(limit)
        )
        rows = (await session.execute(stmt)).all()
    pnl_map = await _trade_pnl_map([(trade, order) for trade, order in rows if order is not None])
    trades: list[dict[str, Any]] = []
    for trade, order in rows:
        item = _row_to_dict(trade)
        # 列表项的归属必须与过滤/详情同口径 coalesce(trade, order)：
        # 历史成交 account_id 为 NULL 时，若直接回显 NULL 会与列表过滤
        # （按 order.account_id 归到该账号）自相矛盾（C06 复审）。
        effective_account_id = (
            trade.account_id
            if trade.account_id is not None
            else (order.account_id if order is not None else None)
        )
        item.update(
            {
                "account_id": (
                    int(effective_account_id) if effective_account_id is not None else None
                ),
                "order_id": order.order_id if order is not None else None,
                "instance_id": order.instance_id if order is not None else None,
                "symbol": order.symbol if order is not None else None,
                "contract": order.contract if order is not None else None,
                "direction": order.direction if order is not None else None,
                "offset": order.offset if order is not None else None,
                "pnl": pnl_map.get(int(trade.id)),
                # P2-05：柜台时间与本地接收时间分开展示。
                # - broker_trading_day：本笔成交的柜台 TradeDate（原样 YYYYMMDD）；
                # - broker_insert_time：所属订单的柜台报单时间（成交回报本身没有
                #   InsertTime），缺失/旧行 → null；
                # - local_received_at：本行落库接收时间（trades.created_at），
                #   ts 仍是按柜台 TradeDate+TradeTime 解析的成交时间。
                "broker_insert_time": (
                    order.broker_insert_time if order is not None else None
                ),
                "broker_trading_day": (trade.trade_date or "").strip() or None,
                "local_received_at": item.get("created_at"),
            }
        )
        trades.append(item)
    return {
        "trades": trades,
        "total": total,
        "page": page,
        "limit": limit,
        "account_id": scope["account_id"],
        "owner_id": scope["owner_id"],
        "scope": scope["scope"],
        "aggregate": scope["aggregate"],
    }


@router.get("/trades/{trade_pk}")
async def get_trade_detail(trade_pk: int, user: CurrentUser) -> dict[str, object]:
    """单笔成交详情（W12-B1-C06b）：DB 主键定位，owner/admin 鉴权。

    路径参数用 ``trades.id``（DB 主键），不用柜台 TradeID——后者跨账号会
    重复。字段按契约 §8.1.5 输出；手续费/柜台成交号/盈亏等缺失项返回
    null 并列入 ``unknown_fields``，前端据此显示"未知"，不得用 0/-- 冒充。
    """
    async with _session() as session:
        target = (
            await session.execute(
                select(Trade, Order)
                .join(Order, Trade.order_pk == Order.id)
                .where(Trade.id == trade_pk)
            )
        ).first()
    if target is None:
        raise _trade_not_found(trade_pk)
    trade, order = target
    account_id = trade.account_id if trade.account_id is not None else order.account_id
    if not _is_admin(user):
        owned = await _owned_account_ids(user)
        if account_id is None or owned is None or int(account_id) not in owned:
            # 越权与不存在统一 404，不泄露他人成交是否存在。
            raise _trade_not_found(trade_pk)
    # 平仓盈亏按该账号、该合约的成交重放（今昨 FIFO）；同实例跨账号
    # 混算会拿别人的开仓价配对，这里只取 coalesce 归属一致的成交。
    scope = func.coalesce(Trade.account_id, Order.account_id)
    pnl_stmt = (
        select(Trade, Order)
        .join(Order, Trade.order_pk == Order.id)
        .where(Order.contract == order.contract)
        .order_by(Trade.ts, Trade.id)
    )
    if account_id is None:
        pnl_stmt = pnl_stmt.where(
            Trade.account_id.is_(None), Order.account_id.is_(None)
        )
    else:
        pnl_stmt = pnl_stmt.where(scope == int(account_id))
    async with _session() as session:
        pnl_rows = (await session.execute(pnl_stmt)).all()

    pnl_result = trade_pnl(
        [_trade_pnl_input(t, o) for t, o in pnl_rows], trade_pk
    )
    commission = trade.commission
    unknown_fields: list[str] = []
    # W2-07：CTP 逐笔手续费不可得，缺失时按 0 落库；0 不得当作真实值展示。
    if commission is None or commission == ZERO:
        unknown_fields.append("commission")
    trade_id = (trade.trade_id or "").strip() or None
    trade_date = (trade.trade_date or "").strip() or None
    if trade_id is None:
        unknown_fields.append("trade_id")
    if trade_date is None:
        unknown_fields.append("trade_date")
    if account_id is None:
        unknown_fields.append("account_id")
    if pnl_result.pnl is None and pnl_result.source == PNL_SOURCE_UNKNOWN:
        unknown_fields.append("pnl")
    return {
        "id": int(trade.id),
        "account_id": int(account_id) if account_id is not None else None,
        "order_id": order.order_id,
        "instance_id": order.instance_id,
        "symbol": order.symbol,
        "contract": order.contract,
        "direction": order.direction,
        "offset": order.offset,
        "quantity": _fmt(trade.quantity),
        "price": _fmt(trade.price),
        "commission": None if commission is None or commission == ZERO else _fmt(commission),
        "trade_id": trade_id,
        "trade_date": trade_date,
        "ts": trade.ts.isoformat() if isinstance(trade.ts, datetime) else str(trade.ts),
        # P2-05：柜台时间与本地接收时间分开返回；成交回报无 InsertTime，
        # broker_insert_time 取所属订单的柜台报单时间（旧行为 null）。
        "broker_insert_time": order.broker_insert_time,
        "broker_trading_day": trade_date,
        "local_received_at": (
            trade.created_at.isoformat()
            if isinstance(trade.created_at, datetime)
            else str(trade.created_at)
        ),
        "pnl": _fmt(pnl_result.pnl),
        "pnl_source": pnl_result.source,
        "unknown_fields": unknown_fields,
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
