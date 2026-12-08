"""持仓只读路由（G-01-E1-D）：柜台快照优先、本地成交投影兜底。

从 ``trading.py`` 原样迁出 ``GET /positions`` 及其专属 helper，保持
path/method/schema/tags/operationId 与稳定分页语义不变。柜台快照
（trade_gateway 写 Redis）可用时以柜台为账户持仓权威，缺失/损坏时
fail-closed 回退本地账号级投影并显式标注 ``broker_error``（F-08）。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

import redis.asyncio as redis
from fastapi import APIRouter, Query
from sqlalchemy import select

from ...common.beijing_time import to_cst
from ...common.instrument_registry import get_instrument
from ...common.settings import settings
from ...common.types import ZERO
from ..application.execution.broker_snapshot import read_broker_position_snapshot
from ..application.execution.projections import (
    DerivedPosition,
    project_account_trades,
    project_trades,
)
from ..application.risk_protection import R10_TICK_MAX_AGE_SECONDS
from ..infrastructure.market_data.quote_reader import (
    QuotePurpose,
    QuoteSnapshotReader,
)
from ..infrastructure.persistence.models import TradeAccount
from . import trading_shared as shared
from .account_scope import resolve_account_scope
from .auth import CurrentUser
from .trading_shared import _fmt, _load_trade_dicts, _session

router = APIRouter()

# F10 §7.5：持仓浮盈浮亏来源。BROKER=柜台逐持仓 PositionProfit；
# DERIVED=后端用快照均价 + 后端行情（F80-B reader 按环境选源）计算；None=不可得，
# 前端显示 --（不得回退 0、不得用本地 tick 兜底）。
FLOAT_PNL_SOURCE_BROKER = "BROKER"
FLOAT_PNL_SOURCE_DERIVED = "DERIVED"


def _optional_decimal(value: Any) -> Decimal | None:
    """宽松解析柜台数值字段；缺失/非法/非有限一律 None（绝不按 0 兜底）。"""
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _contract_key(contract: str) -> str:
    """统一合约键：去掉交易所前缀（SHFE.rb2701 → rb2701）。"""
    value = str(contract).strip()
    return value.split(".")[-1] if "." in value else value


def _quote_last_for_position(
    payload: dict[str, Any] | None, contract: str
) -> Decimal | None:
    """展示行情快照最新价；合约不可确认或过期即不可用（INV-R10-16 同口径）。"""
    if not payload:
        return None
    try:
        ts = datetime.fromisoformat(str(payload.get("ts")))
    except (TypeError, ValueError):
        return None
    if ts.tzinfo is not None:
        ts = to_cst(ts).replace(tzinfo=None)
    if abs((datetime.now() - ts).total_seconds()) > R10_TICK_MAX_AGE_SECONDS:
        return None
    seen = str(payload.get("contract") or "").strip()
    if not seen or _contract_key(seen) != _contract_key(contract):
        return None
    last = _optional_decimal(payload.get("last"))
    if last is None or last <= ZERO:
        return None
    return last


def _derived_float_pnl(
    *,
    direction: str,
    quantity: Decimal,
    avg_price: Decimal | None,
    multiplier: Decimal | None,
    quote: dict[str, Any] | None,
    contract: str,
) -> Decimal | None:
    """后端计算浮动盈亏：方向 × (最新价 − 快照均价) × 数量 × 乘数。"""
    if avg_price is None or multiplier is None or multiplier <= ZERO or quantity <= ZERO:
        return None
    last = _quote_last_for_position(quote, contract)
    if last is None:
        return None
    sign = Decimal("1") if direction == "LONG" else Decimal("-1")
    return (last - avg_price) * quantity * multiplier * sign


async def _read_quote_snapshot(
    reader: QuoteSnapshotReader,
    *,
    symbol: str,
    contract: str,
    account_id: int | None,
    environment: str | None,
) -> dict[str, Any] | None:
    """展示用行情快照（经 reader）；不可用返回 None，只让 DERIVED 浮盈为 null。"""
    try:
        snapshot = await reader.read_async(
            environment=environment or "LIVE",
            account_id=account_id,
            symbol=symbol,
            contract=contract,
            purpose=QuotePurpose.DISPLAY,
        )
    except Exception:  # noqa: BLE001 - 行情不可用时降级为 null，不伪造
        return None
    if not snapshot.available:
        return None
    return snapshot.to_payload()


async def _broker_position_snapshot(
    account_ids: list[int] | None,
) -> tuple[list[dict[str, Any]], str | None, bool, bool, str | None]:
    """读取 trade_gateway 写入的柜台持仓快照 → (positions, checked_at, ok, available, error)。

    注意：API 不直接持有 CTP 会话；trade_gateway 是唯一交易连接。
    ``error`` 为显式不可用原因：快照 JSON 损坏或 Redis 不可用时，绝不能
    返回 ``source=BROKER, positions=[]``（F-08：会把"快照损坏"显示成"无持仓"）。
    fail-closed 视为不可用，由调用方回退本地投影并明确标注 broker_error。
    """
    (
        rows_by_account,
        checked_at,
        ok,
        available,
        error,
    ) = await read_broker_position_snapshot(account_ids)
    if error is not None:
        return [], checked_at, False, False, error
    out: list[dict[str, Any]] = []
    if not rows_by_account:
        return out, checked_at, ok, available, None

    client = redis.from_url(settings.redis_url, decode_responses=True)
    reader = QuoteSnapshotReader(async_client=client, capability_client=client)
    # F10 §7.5：同一账号/合约的行情快照在一次读取内复用，避免逐行重复 GET。
    quotes: dict[tuple[int | None, str], dict[str, Any] | None] = {}
    environments: dict[int, str | None] = {}

    async def _quote(account_id: int, symbol: str, contract: str) -> dict[str, Any] | None:
        key = (account_id, contract)
        if key not in quotes:
            if account_id not in environments:
                environments[account_id] = await shared._account_environment(account_id)
            quotes[key] = await _read_quote_snapshot(
                reader,
                symbol=symbol,
                contract=contract,
                account_id=account_id,
                environment=environments[account_id],
            )
        return quotes[key]

    try:
        for account_id, rows in rows_by_account.items():
            for row in rows:
                quantity = Decimal(str(row.get("Position", "0") or "0"))
                if quantity <= 0:
                    continue
                contract = str(row.get("InstrumentID", ""))
                symbol = "".join(ch for ch in contract if not ch.isdigit())
                direction = "SHORT" if str(row.get("PosiDirection", "2")) == "3" else "LONG"
                avg: Decimal | None = None
                multiplier: Decimal | None = None
                cost = _optional_decimal(row.get("PositionCost"))
                try:
                    instrument = get_instrument(symbol, contract)
                except KeyError:
                    instrument = None
                if instrument is not None:
                    multiplier = instrument.multiplier
                    if cost is not None and cost != ZERO and quantity > ZERO and multiplier > ZERO:
                        avg = abs(cost) / (quantity * multiplier)
                # 柜台逐持仓 PositionProfit 优先；缺失/非法才走后端 DERIVED。
                broker_profit = _optional_decimal(row.get("PositionProfit"))
                float_pnl: Decimal | None
                float_pnl_source: str | None
                if broker_profit is not None:
                    float_pnl = broker_profit
                    float_pnl_source = FLOAT_PNL_SOURCE_BROKER
                else:
                    float_pnl = _derived_float_pnl(
                        direction=direction,
                        quantity=quantity,
                        avg_price=avg,
                        multiplier=multiplier,
                        quote=await _quote(account_id, symbol, contract),
                        contract=contract,
                    )
                    float_pnl_source = (
                        FLOAT_PNL_SOURCE_DERIVED if float_pnl is not None else None
                    )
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
                        "float_pnl": _fmt(float_pnl),
                        "float_pnl_source": float_pnl_source,
                        "updated_at": checked_at,
                        "source": "BROKER",
                    }
                )
    except Exception:  # noqa: BLE001 - 行情/行解析异常时回退本地投影并显式标注
        return [], None, False, False, "redis_unavailable"
    finally:
        await client.aclose()
    return out, checked_at, ok, available, None


def _position_sort_key(position: dict[str, Any]) -> tuple[Any, ...]:
    """持仓稳定排序键（R-26 工作台分页）：合约 ASC、LONG 先于 SHORT、
    账号/来源/实例/品种依次决胜，保证同数据多次请求分页结果一致。
    """
    account = position.get("account_id")
    return (
        str(position.get("contract") or ""),
        0 if position.get("direction") == "LONG" else 1,
        int(account) if account is not None else -1,
        str(position.get("source") or ""),
        str(position.get("instance_id") or ""),
        str(position.get("symbol") or ""),
    )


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
        # F10 §7.5：本地成交投影不是柜台快照，不参与浮盈计算；显式 null
        # 让前端显示 --，不得用本地行情/0 兜底。
        "float_pnl": None,
        "float_pnl_source": None,
        "updated_at": None,
        "source": "LOCAL",
    }


@router.get("/positions")
async def list_positions(
    user: CurrentUser,
    instance_id: str | None = None,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
    page: Annotated[int, Query(ge=1, description="页码（1 起）")] = 1,
    limit: Annotated[int, Query(ge=1, le=500, description="每页条数（1–500）")] = 20,
) -> dict[str, object]:
    """当前持仓：默认展示柜台上报仓位，缺失柜台快照时回退本地成交投影。

    P2-01：默认只聚合当前用户自有账号；显式 ``account_id``/``owner_id``
    才扩到他人，``aggregate=true`` 才请求跨 owner 全量。

    本地兜底口径：无 ``instance_id`` 时用**账号级**投影（跨实例净额，
    保护单/手工平仓能与开仓策略腿互抵）；显式 ``instance_id`` 保留
    实例级过滤（诊断/实例详情兼容）。柜台优先的选源不变。

    R-26：``positions`` 在最终选源（BROKER 或 LOCAL）后按稳定键排序再分页；
    ``total`` 是当前归属/实例筛选后的全量行数。``local_positions``/
    ``broker_positions`` 保留全量诊断视图，不参与分页。
    """
    scope = await resolve_account_scope(
        user,
        account_id=account_id,
        owner_id=owner_id,
        aggregate=aggregate,
        db=shared.database,
    )
    target_ids = scope["account_ids"]
    trades = await _load_trade_dicts(target_ids)
    if instance_id:
        local = [
            _position_to_dict(p)
            for p in project_trades(trades).positions
            if p.instance_id == instance_id
        ]
    else:
        local = [
            _position_to_dict(p) for p in project_account_trades(trades).positions
        ]
    broker: list[dict[str, Any]] = []
    checked_at: str | None = None
    broker_ok = False
    broker_available = False
    broker_error: str | None = None
    if instance_id is None:
        if target_ids is None:
            async with _session() as session:
                snapshot_ids = list(
                    (await session.execute(select(TradeAccount.id))).scalars().all()
                )
        else:
            snapshot_ids = target_ids
        (
            broker,
            checked_at,
            broker_ok,
            broker_available,
            broker_error,
        ) = await _broker_position_snapshot(snapshot_ids)
    # 柜台快照存在时以柜台为账户持仓权威；本地投影保留给实例归因/诊断。
    positions = broker if broker_available else local
    # R-26：稳定排序后再分页；账号隔离在查询阶段已完成，分页不会跨账号混排。
    ordered = sorted(positions, key=_position_sort_key)
    total = len(ordered)
    offset = (page - 1) * limit
    page_positions = ordered[offset : offset + limit]
    return {
        "positions": page_positions,
        "total": total,
        "page": page,
        "limit": limit,
        "local_positions": local,
        "broker_positions": broker,
        "source": "BROKER" if broker_available else "LOCAL",
        "broker_available": broker_available,
        "broker_ok": broker_ok,
        "broker_error": broker_error,
        "broker_checked_at": checked_at,
        "account_id": scope["account_id"],
        "owner_id": scope["owner_id"],
        "scope": scope["scope"],
        # P2-01：aggregate 只在显式 aggregate=true 时为真，admin 身份不再隐含全量。
        "aggregate": scope["aggregate"],
    }
