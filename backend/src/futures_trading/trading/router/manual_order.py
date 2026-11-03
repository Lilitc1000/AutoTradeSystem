"""手动下单 API（M3-e3 + P0 鉴权/审计 + P1 平仓自动拆分）：前端工作台 → Redis trade.order → trade_gateway。

风控口径（用户选定「人工优先」）：只过基础校验（合约注册/方向/开平/
手数/限价），**不过策略风控**（ATR 止损是策略逻辑，不该绑住人工——
紧急时人工要能自己决定）；全量记 audit_log（P0：actor=当前登录用户，
先审计后投递）。

P1 平仓自动拆分（先开先平）：offset=CLOSE 时按 trades 推导的今夕构成
拆单——SHFE 拆 CLOSE_YESTERDAY（先）+ CLOSE_TODAY，非 SHFE 单笔
CLOSE；可平不足 400（返回可平量）。显式 CLOSE_TODAY/CLOSE_YESTERDAY
仍保留（高级覆盖）。前端不暴露今夕概念。
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...common.instrument_registry import get_instrument
from ...common.settings import settings
from ...common.types import Price, Quantity
from ..application.account_service import AccountService
from ..application.dtos import OrderCommand
from ..application.projections import DerivedPosition, project_trades, split_close_plans
from ..domain.model.instrument import SHFE_LIKE_EXCHANGES
from ..domain.model.order import Direction, Offset, PriceType
from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.messaging.bus_order_port import command_to_payload
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import AuditLog, Order, Trade
from .auth import CurrentUser

router = APIRouter(prefix="/api/trading", tags=["trading-manual"])


class ManualOrderIn(BaseModel):
    contract: str = Field(min_length=1, max_length=32, description="合约代码，如 rb2701")
    direction: str = Field(pattern="^(LONG|SHORT)$")
    offset: str = Field(
        default="OPEN",
        pattern="^(OPEN|CLOSE|CLOSE_TODAY|CLOSE_YESTERDAY)$",
        description="CLOSE=自动拆分（先开先平）；显式平今/平昨为高级覆盖",
    )
    quantity: int = Field(gt=0, le=1000)
    price_type: str = Field(default="LIMIT", pattern="^(LIMIT|MARKET)$")
    limit_price: Decimal | None = None
    stop_loss_price: Decimal | None = Field(default=None, gt=0)
    take_profit_price: Decimal | None = Field(default=None, gt=0)
    trailing_mode: str = Field(default="NONE", pattern="^(NONE|TICKS|PERCENT)$")
    trail_distance: Decimal | None = Field(default=None, gt=0)


async def _account_positions(account_id: int | None = None) -> list[Any]:
    """账户级净持仓（跨实例，CTP 视角不分策略实例）。"""
    async with database.session() as session:
        stmt = select(Trade, Order).join(Order, Trade.order_pk == Order.id).order_by(Trade.ts)
        if account_id is not None:
            stmt = stmt.where(Order.account_id == account_id)
        result = await session.execute(stmt)
        rows = result.all()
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
    return list(project_trades(trades).positions)


async def _broker_positions(account_id: int | None) -> tuple[list[DerivedPosition], bool]:
    """读取交易出口写入的 CTP 柜台持仓快照；available=False 表示没有快照。"""
    if account_id is None:
        return [], False
    import redis.asyncio as redis

    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        raw = await client.get(
            f"{settings.redis_key_prefix}:trade:broker_positions:{account_id}"
        )
        if not raw:
            return [], False
        payload = json.loads(raw)
        out: list[DerivedPosition] = []
        for row in payload.get("positions") or []:
            quantity = Decimal(str(row.get("Position", "0") or "0"))
            if quantity <= 0:
                continue
            contract = str(row.get("InstrumentID", ""))
            symbol = "".join(ch for ch in contract if not ch.isdigit())
            direction = "SHORT" if str(row.get("PosiDirection", "2")) == "3" else "LONG"
            out.append(
                DerivedPosition(
                    instance_id="broker",
                    contract=contract,
                    symbol=symbol,
                    direction=direction,
                    quantity=quantity,
                    today_quantity=Decimal(str(row.get("TodayPosition", "0") or "0")),
                    yesterday_quantity=Decimal(str(row.get("YdPosition", "0") or "0")),
                    avg_price=None,
                )
            )
        return out, True
    except Exception:  # noqa: BLE001 - Redis/快照异常回退本地投影
        return [], False
    finally:
        await client.aclose()


@router.post("/orders")
async def place_manual_order(payload: ManualOrderIn, user: CurrentUser) -> dict[str, Any]:
    """受理手动下单并投递到交易出口（不直接碰 CTP——单一出口原则）。"""
    # 1) 基础校验（人工优先：不过策略风控）
    symbol = "".join(ch for ch in payload.contract if not ch.isdigit())
    try:
        instrument = get_instrument(symbol)
    except Exception as exc:  # noqa: BLE001  # 注册表查不到 → 400
        raise HTTPException(status_code=400, detail=f"未知合约: {payload.contract}（{exc}）") from exc
    if payload.price_type == "LIMIT" and payload.limit_price is None:
        raise HTTPException(status_code=400, detail="限价单必须提供 limit_price")
    if payload.price_type == "MARKET" and payload.limit_price is not None:
        raise HTTPException(status_code=400, detail="市价单不带限价（由出口侧按对手价转换）")

    # 测试里的轻量 user 可能无主键；真实登录用户必须先有本用户激活账号。
    account_id = (
        await AccountService().get_active_id(owner_id=user.id)
        if getattr(user, "id", None) is not None
        else None
    )
    if getattr(user, "id", None) is not None and account_id is None:
        raise HTTPException(status_code=409, detail="当前用户没有激活交易账号，请先在交易账号页激活")

    if payload.offset != "OPEN" and (
        payload.stop_loss_price is not None
        or payload.take_profit_price is not None
        or payload.trailing_mode != "NONE"
    ):
        raise HTTPException(status_code=422, detail="止损/止盈/移动止损只能随开仓单设置")
    if payload.trailing_mode != "NONE":
        if payload.stop_loss_price is None:
            raise HTTPException(status_code=422, detail="移动止损必须同时设置初始止损价")
        if payload.trail_distance is None:
            raise HTTPException(status_code=422, detail="移动止损必须设置 trail_distance")

    direction = Direction(payload.direction)

    # 2) 平仓计划：CLOSE 自动拆分（先开先平）；显式平今/平昨原样透传
    plans: list[tuple[Offset, Decimal]]
    if payload.offset == "CLOSE":
        positions = await _account_positions(account_id)
        broker_positions, broker_available = await _broker_positions(account_id)
        if broker_available:
            # 柜台快照是账户持仓权威；本地可能缺少 TickTrader/外部终端的成交。
            positions = broker_positions
        plans = split_close_plans(
            contract=payload.contract,
            close_direction=payload.direction,
            quantity=Decimal(payload.quantity),
            positions=positions,
            is_shfe=instrument.exchange in SHFE_LIKE_EXCHANGES,
        )
        if not plans:
            position_direction = "SHORT" if payload.direction == "LONG" else "LONG"
            closeable = sum(
                (p.quantity for p in positions if p.contract == payload.contract and p.direction == position_direction),
                Decimal("0"),
            )
            raise HTTPException(
                status_code=400,
                detail=f"可平量不足：{payload.contract} {position_direction} 可平 "
                f"{format(closeable.normalize(), 'f')} 手（请求 {payload.quantity}）",
            )
    else:
        plans = [(Offset(payload.offset), Decimal(payload.quantity))]

    # 人工单每次唯一：幂等键含 signal_id；若为 None，同合约同方向同开平
    # 的第二笔人工单会与第一笔撞键并被出口丢弃（实盘/仿真都会踩）。
    signal_id = f"manual-{uuid4().hex}"

    # 3) 审计先行（P0）：人工干预全量留痕，actor=当前登录用户；
    #    审计失败即拒绝下单——不可追溯的人工单比拒绝更危险。
    async with database.session() as session:
        session.add(
            AuditLog(
                action="manual_order",
                actor=user.username,
                detail={
                    "contract": payload.contract,
                    "symbol": instrument.symbol,
                    "direction": payload.direction,
                    "offset": payload.offset,
                    "quantity": str(payload.quantity),
                    "price_type": payload.price_type,
                    "limit_price": str(payload.limit_price) if payload.limit_price is not None else None,
                    "signal_id": signal_id,
                    "account_id": account_id,
                    "stop_loss_price": (
                        str(payload.stop_loss_price) if payload.stop_loss_price is not None else None
                    ),
                    "take_profit_price": (
                        str(payload.take_profit_price) if payload.take_profit_price is not None else None
                    ),
                    "trailing_mode": payload.trailing_mode,
                    "trail_distance": (
                        str(payload.trail_distance) if payload.trail_distance is not None else None
                    ),
                    "plans": [[offset.value, format(lots.normalize(), "f")] for offset, lots in plans],
                },
            )
        )

    # 4) 逐笔投递交易出口（单一出口原则）
    bus = MessageBus()
    published: list[dict[str, Any]] = []
    try:
        for offset, lots in plans:
            command = OrderCommand(
                instance_id="manual",
                contract=payload.contract,
                symbol=instrument.symbol,
                direction=direction,
                offset=offset,
                quantity=Quantity(lots),
                price_type=PriceType(payload.price_type),
                limit_price=Price(payload.limit_price) if payload.limit_price is not None else None,
                signal_id=signal_id,
                account_id=account_id,
                stop_loss_price=Price(payload.stop_loss_price) if payload.stop_loss_price is not None else None,
                take_profit_price=Price(payload.take_profit_price) if payload.take_profit_price is not None else None,
                trailing_mode=payload.trailing_mode,
                trail_distance=payload.trail_distance,
            )
            await bus.publish_order_command(command_to_payload(command))  # type: ignore[arg-type]
            published.append({"offset": offset.value, "quantity": format(lots.normalize(), "f")})
    finally:
        await bus.close()
    return {
        "accepted": True,
        "contract": payload.contract,
        "symbol": instrument.symbol,
        "direction": payload.direction,
        "offset": payload.offset,
        "quantity": str(payload.quantity),
        "signal_id": signal_id,
        "plans": published,
        "note": "已投递 trade.order——执行结果与成交回报见 trade.order.status / trade.fill",
    }
