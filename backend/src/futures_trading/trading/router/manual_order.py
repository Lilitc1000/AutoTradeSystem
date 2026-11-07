"""手动下单 API（M3-e3 + P0 鉴权/审计 + P1 平仓自动拆分）：前端工作台 → Redis trade.order → trade_gateway。

风控口径（用户选定「人工优先」）：只过基础校验（合约注册/方向/开平/
手数/限价），**不过策略风控**（ATR 止损是策略逻辑，不该绑住人工——
紧急时人工要能自己决定）；全量记 audit_log（P0：actor=当前登录用户，
先审计后投递）。

P1 平仓自动拆分（先开先平）：offset=CLOSE 时按 trades 推导的今夕构成
拆单——SHFE 拆 CLOSE_YESTERDAY（先）+ CLOSE_TODAY，非 SHFE 单笔
CLOSE；可平不足 400（返回可平量）。显式 CLOSE_TODAY/CLOSE_YESTERDAY
仍保留（高级覆盖）。前端不暴露今夕概念。

W2-13：平仓前必须使用 trade_gateway 周期写入的柜台持仓快照（Redis），
校验 ok/checked_at/新鲜度；不可用、过期、对账失败时 409 拒绝，绝不回退
本地 trades 误判可平量。后台 API 不直连 CTP（避免第二交易会话）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...common.instrument_registry import get_instrument
from ...common.settings import settings
from ...common.types import Price, Quantity
from ..application.account_environment import (
    ENVIRONMENT_SIM,
    effective_environment,
    environment_warning,
    normalize_environment,
)
from ..application.account_service import AccountService
from ..application.dtos import OrderCommand
from ..application.lock_guard import (
    SNAPSHOT_MISSING,
    SNAPSHOT_OK,
    SNAPSHOT_UNRELIABLE,
    LockedPositionError,
    ensure_no_locked_position,
)
from ..application.projections import (
    DerivedPosition,
    closeable_quantity,
    project_trades,
    split_close_plans,
)
from ..domain.model.instrument import SHFE_LIKE_EXCHANGES
from ..domain.model.order import Direction, Offset, PriceType
from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.messaging.bus_order_port import command_to_payload
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import AuditLog, Order, Trade, TradeAccount
from .auth import CurrentUser

router = APIRouter(prefix="/api/trading", tags=["trading-manual"])
logger = logging.getLogger(__name__)

# W2-13：柜台持仓快照新鲜度阈值。trade_gateway 每 60s 对账写一次，
# Redis TTL 180s；超过 180s 的快照不得用于平仓决策。
BROKER_SNAPSHOT_MAX_AGE_SECONDS = 180.0
# 快照 checked_at 在未来超过该容差视为时钟异常/不可信（fail-closed）。
BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS = 30.0
SNAPSHOT_STALE = "stale"


@dataclass(frozen=True)
class BrokerPositionSnapshot:
    """柜台持仓快照读取结果（W2-13）。"""

    positions: list[DerivedPosition]
    state: str
    checked_at: datetime | None = None
    detail: str = ""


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


async def _broker_positions(account_id: int | None) -> BrokerPositionSnapshot:
    """读取 trade_gateway 写入的柜台持仓快照并校验可用性/新鲜度（W2-13）。

    快照来源是 Redis（周期对账写入，TTL 180s），后台 API **不直连 CTP**，
    避免创建第二个交易会话。任一条件不满足都返回非 ok 状态，调用方必须
    fail-closed 拒绝平仓，不得回退本地 trades。
    """
    if account_id is None:
        return BrokerPositionSnapshot([], SNAPSHOT_MISSING, detail="未找到激活账号")
    import redis.asyncio as redis

    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        raw = await client.get(
            f"{settings.redis_key_prefix}:trade:broker_positions:{account_id}"
        )
        if not raw:
            return BrokerPositionSnapshot(
                [], SNAPSHOT_MISSING, detail="没有柜台持仓快照（同步尚未完成或已过期）"
            )
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return BrokerPositionSnapshot(
                [], SNAPSHOT_UNRELIABLE, detail="柜台持仓快照损坏"
            )
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_UNRELIABLE,
                detail=(
                    "柜台对账未通过或快照不完整"
                    f"（ok={payload.get('ok') if isinstance(payload, dict) else 'invalid'}）"
                ),
            )
        checked_raw = payload.get("checked_at")
        try:
            checked_at = datetime.fromisoformat(str(checked_raw))
        except (TypeError, ValueError):
            return BrokerPositionSnapshot(
                [], SNAPSHOT_UNRELIABLE, detail="快照缺少有效 checked_at"
            )
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - checked_at).total_seconds()
        if age > BROKER_SNAPSHOT_MAX_AGE_SECONDS:
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_STALE,
                checked_at=checked_at,
                detail=f"快照已过期 {age:.0f}s（阈值 {BROKER_SNAPSHOT_MAX_AGE_SECONDS:.0f}s）",
            )
        if age < -BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS:
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_STALE,
                checked_at=checked_at,
                detail="快照时间在未来（时钟异常）",
            )
        # W2-13：快照 ok=true 只代表写入当时；若最近一次对账失败/停止，
        # trade_gateway 不会再刷新快照。必须同时确认账号级对账状态当前可用，
        # 否则旧快照会在 180s 内继续放行平仓（fail-open 窗口）。
        reconcile_raw = await client.get(
            f"{settings.redis_key_prefix}:trade:reconcile:{account_id}"
        )
        if not reconcile_raw:
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_UNRELIABLE,
                checked_at=checked_at,
                detail="最近对账状态不可用（同步未完成或已过期）",
            )
        try:
            reconcile_payload = json.loads(reconcile_raw)
        except (TypeError, ValueError):
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_UNRELIABLE,
                checked_at=checked_at,
                detail="最近对账状态损坏",
            )
        if not isinstance(reconcile_payload, dict) or reconcile_payload.get("ok") is not True:
            return BrokerPositionSnapshot(
                [],
                SNAPSHOT_UNRELIABLE,
                checked_at=checked_at,
                detail="柜台对账未通过，快照不可用于平仓",
            )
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
        return BrokerPositionSnapshot(out, SNAPSHOT_OK, checked_at=checked_at)
    except Exception as exc:  # noqa: BLE001 - Redis 异常同样 fail-closed
        return BrokerPositionSnapshot(
            [], SNAPSHOT_MISSING, detail=f"柜台持仓快照读取失败: {exc}"
        )
    finally:
        await client.aclose()


def _log_close_position_diagnostics(
    *,
    contract: str,
    close_direction: str,
    local: list[DerivedPosition],
    broker: list[DerivedPosition],
) -> None:
    """本地 trades 仅用于诊断：与柜台不一致时告警，但绝不参与平仓计划。"""
    position_direction = "SHORT" if close_direction == "LONG" else "LONG"
    local_qty = sum(
        (p.quantity for p in local if p.contract == contract and p.direction == position_direction),
        Decimal("0"),
    )
    broker_qty = sum(
        (p.quantity for p in broker if p.contract == contract and p.direction == position_direction),
        Decimal("0"),
    )
    if local_qty != broker_qty:
        logger.warning(
            "平仓前柜台/本地持仓不一致，以柜台快照为准：contract=%s direction=%s "
            "local=%s broker=%s",
            contract,
            position_direction,
            local_qty,
            broker_qty,
        )


async def _account_environment_context(
    account_id: int | None,
) -> tuple[str | None, str | None, str | None, str | None, int | None]:
    """受理时账号环境快照（INV-87-15 放行审计）。

    返回 (原始值, effective_environment, environment_warning, live_check, owner_id)。
    ``live_check`` 是快照语义（本单按 LIVE 是否要求 live_enabled），不代表已通过；
    出口仍会重新读库判定。
    """
    if account_id is None:
        return None, None, None, None, None
    async with database.session() as session:
        row = await session.get(TradeAccount, account_id)
    if row is None:
        return None, None, None, None, None
    raw = normalize_environment(row.environment)
    effective = effective_environment(raw)
    warning = environment_warning(raw, row.broker_id)
    live_check = (
        "SIM_NOT_REQUIRED" if effective == ENVIRONMENT_SIM else "LIVE_REQUIRED"
    )
    return raw, effective, warning, live_check, row.owner_id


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

    # 1.5) 决策 B：应用层禁止锁仓——已有反向持仓时拒绝反向开仓（平仓放行）。
    if payload.offset == "OPEN":
        try:
            await ensure_no_locked_position(
                account_id=account_id,
                contract=payload.contract,
                direction=payload.direction,
                offset=payload.offset,
            )
        except LockedPositionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    # 2) 平仓计划：必须先拿到可用且新鲜的柜台持仓快照（W2-13）。
    #    - 快照缺失/过期/ok=false/Redis 异常 → 409 fail-closed，不报单；
    #    - CLOSE 按柜台今昨仓拆分（本地 trades 只做诊断）；
    #    - 显式平今/平昨按柜台对应桶校验可平量。
    plans: list[tuple[Offset, Decimal]]
    broker_checked_at: str | None = None
    if payload.offset != "OPEN":
        snapshot = await _broker_positions(account_id)
        if snapshot.state != SNAPSHOT_OK:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"柜台同步中/快照不可用（{snapshot.detail}），已拒绝平仓；"
                    "请等待柜台对账恢复后重试"
                ),
            )
        broker_checked_at = (
            snapshot.checked_at.isoformat() if snapshot.checked_at is not None else None
        )
        _log_close_position_diagnostics(
            contract=payload.contract,
            close_direction=payload.direction,
            local=await _account_positions(account_id),
            broker=snapshot.positions,
        )
        position_direction = "SHORT" if payload.direction == "LONG" else "LONG"
        if payload.offset == "CLOSE":
            plans = split_close_plans(
                contract=payload.contract,
                close_direction=payload.direction,
                quantity=Decimal(payload.quantity),
                positions=snapshot.positions,
                is_shfe=instrument.exchange in SHFE_LIKE_EXCHANGES,
            )
            if not plans:
                today, yesterday = closeable_quantity(
                    snapshot.positions, payload.contract, position_direction
                )
                raise HTTPException(
                    status_code=400,
                    detail=f"可平量不足：{payload.contract} {position_direction} 柜台可平 "
                    f"{format((today + yesterday).normalize(), 'f')} 手"
                    f"（今 {format(today.normalize(), 'f')} / 昨 {format(yesterday.normalize(), 'f')}，"
                    f"请求 {payload.quantity}）",
                )
        else:
            today, yesterday = closeable_quantity(
                snapshot.positions, payload.contract, position_direction
            )
            closeable = today if payload.offset == "CLOSE_TODAY" else yesterday
            if Decimal(payload.quantity) > closeable:
                raise HTTPException(
                    status_code=400,
                    detail=f"可平量不足：{payload.contract} {position_direction} 柜台"
                    f"{'今仓' if payload.offset == 'CLOSE_TODAY' else '昨仓'}可平 "
                    f"{format(closeable.normalize(), 'f')} 手（请求 {payload.quantity}）",
                )
            plans = [(Offset(payload.offset), Decimal(payload.quantity))]
    else:
        plans = [(Offset(payload.offset), Decimal(payload.quantity))]

    # 人工单每次唯一：幂等键含 signal_id；若为 None，同合约同方向同开平
    # 的第二笔人工单会与第一笔撞键并被出口丢弃（实盘/仿真都会踩）。
    # P0-1：orders.signal_id 是 varchar(32)，完整 UUID hex 会到 39 字符，
    # 导致整个提交投影 INSERT 失败（三字段/挂单状态全丢）。截断到 24 hex
    # 后为 31 字符，仍在 32 上限内，碰撞概率可忽略。
    signal_id = f"manual-{uuid4().hex[:24]}"

    # B-014：受理时的账号环境快照，写入放行审计（出口仍按当前库值重判）。
    (
        account_environment,
        effective_environment_value,
        environment_warning_value,
        live_check,
        account_owner_id,
    ) = await _account_environment_context(account_id)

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
                    "owner_id": account_owner_id,
                    # B-014 / INV-87-15：环境判定依据可追溯（出口以当前库值为准）。
                    "account_environment": account_environment,
                    "effective_environment": effective_environment_value,
                    "environment_warning": environment_warning_value,
                    "live_check": live_check,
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
                    # W2-13：平仓计划的持仓来源与柜台快照时间（审计可追溯）。
                    "position_source": "broker" if payload.offset != "OPEN" else None,
                    "broker_snapshot_checked_at": broker_checked_at,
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
