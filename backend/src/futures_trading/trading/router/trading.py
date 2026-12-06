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

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any
from uuid import uuid4

import redis.asyncio as redis
from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from ...common.beijing_time import day_bounds_cst, sql_cst_date, to_cst
from ...common.instrument_registry import get_instrument, known_symbols
from ...common.settings import settings
from ...common.types import ZERO, Price, Quantity
from ..application import settlement_fetch as settlement_fetch_jobs
from ..application.account_environment import effective_environment
from ..application.account_service import AccountService
from ..application.broker_snapshot import read_broker_position_snapshot
from ..application.dtos import OrderCommand
from ..application.equity_curve import build_equity_curve
from ..application.main_contract_service import resolve as resolve_main_contract
from ..application.margin_risk import R10_TICK_MAX_AGE_SECONDS
from ..application.order_outbox import (
    CancelTargetUnavailableError,
    enqueue,
    enqueue_cancel,
)
from ..application.projections import (
    PNL_SOURCE_UNKNOWN,
    DerivedPosition,
    estimate_account,
    project_account_trades,
    project_trades,
    trade_pnl,
)
from ..application.reconcile_status import ReconcileFailureClass
from ..application.settlement import (
    SettlementPosition,
    SettlementTooLargeError,
    build_ctp_document,
    build_document,
    import_settlement,
    parse_ctp_settlement,
    parse_settlement_auto,
    parse_settlement_csv,
)
from ..application.settlement_export import (
    SettlementExportEmptyError,
    build_detail_sections,
    build_settlement_csv,
    has_exportable_rows,
)
from ..application.strategy_service import record_audit
from ..domain.model.order import Direction, Offset, PriceType
from ..infrastructure.market_data.quote_reader import (
    QuotePurpose,
    QuoteSnapshotReader,
)
from ..infrastructure.messaging.bus import MessageBus
from ..infrastructure.messaging.bus_order_port import command_to_payload
from ..infrastructure.parquet_store import load_bars_df
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    SETTLEMENT_FETCH_STATUSES,
    AuditLog,
    DailyPnl,
    Order,
    OrderAmendIntent,
    Settlement,
    SettlementDocument,
    SettlementFetchJob,
    Signal,
    StrategyInstance,
    Trade,
    TradeAccount,
)
from .account_scope import resolve_account_scope
from .auth import CurrentUser

router = APIRouter(prefix="/api/trading", tags=["trading"])
logger = logging.getLogger(__name__)


def _fmt(value: Decimal | None) -> str | None:
    """Decimal → str（去尾零；format 'f' 避开 normalize 的科学计数法）。"""
    if value is None:
        return None
    return format(value.normalize(), "f")


def _is_admin(user: CurrentUser) -> bool:
    return user.role == "admin"


async def _owned_account_ids(user: CurrentUser) -> list[int] | None:
    """当前用户自有账号 ids；管理员 → None（可跨账号）。

    仅用于**单条资源**（撤单/改单/成交详情）的归属校验；列表接口的默认
    范围见 ``resolve_account_scope``（P2-01：管理员默认也只看自有账号）。
    """
    if _is_admin(user):
        return None
    rows = await AccountService().list_accounts(owner_id=user.id, is_admin=False)
    return [int(row["id"]) for row in rows]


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


def _api_error(
    status_code: int, code: str, message: str, **context: object
) -> HTTPException:
    """本批新增端点统一错误体（W12-B1 §8.1.1）。"""
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "context": dict(context)},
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


async def _account_environment(account_id: int | None) -> str | None:
    """账号环境（展示选源用）；无账号/查库失败返回 None（按无 active 账号处理）。"""
    if account_id is None:
        return None
    try:
        async with _session() as session:
            row = await session.get(TradeAccount, int(account_id))
    except Exception as exc:  # noqa: BLE001 - 展示选源失败降级为无账号，不拖垮接口
        logger.warning("读取账号 %s 环境失败（展示按无 active 账号处理）: %s", account_id, exc)
        return None
    return effective_environment(row.environment) if row is not None else None


async def _last_prices(account_id: int | None = None) -> dict[str, Decimal]:
    """最新价（仅展示/估算）：reader 选源；快照不可用时回落日线静态收盘。

    LIVE 账号不会把 TQ 快照当成最新价（reader 只返回 CTP）；日线回落只用于
    静态估算，不产生涨跌幅、不进入 R-10/保护单（设计 §10.4）。
    """
    prices: dict[str, Decimal] = {}
    environment = await _account_environment(account_id)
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


async def _load_trade_dicts(account_ids: list[int] | None = None) -> list[dict[str, Any]]:
    """trades JOIN orders → projections 输入 dict 列表（按 ts 正序）。

    P1-2：账号归属以 ``coalesce(Trade.account_id, Order.account_id)`` 为准。
    不能用 OR 匹配两侧——否则「订单 A + 成交 B」这类不一致历史行会同时出现
    在 A、B 两个账号的投影里（跨账号混算）。

    每条 dict 显式带 ``account_id``（同一 coalesce 口径）：账号级投影
    （``project_account_trades``）按账号 + 合约分组，``aggregate=true``
    跨账号取数时绝不能把不同账号的同合约持仓合并/互抵。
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
                "account_id": (
                    trade.account_id
                    if trade.account_id is not None
                    else order.account_id
                ),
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
    import redis.asyncio as redis

    client = redis.from_url(settings.redis_url, decode_responses=True)
    reader = QuoteSnapshotReader(async_client=client, capability_client=client)
    # F10 §7.5：同一账号/合约的行情快照在一次读取内复用，避免逐行重复 GET。
    quotes: dict[tuple[int | None, str], dict[str, Any] | None] = {}
    environments: dict[int, str | None] = {}

    async def _quote(account_id: int, symbol: str, contract: str) -> dict[str, Any] | None:
        key = (account_id, contract)
        if key not in quotes:
            if account_id not in environments:
                environments[account_id] = await _account_environment(account_id)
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
        db=database,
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


@router.get("/orders")
async def list_orders(
    user: CurrentUser,
    status: Annotated[
        str | None,
        Query(description="PENDING/SUBMITTED/PARTIAL/FILLED/CANCELLED/REJECTED"),
    ] = None,
    # 不用 Query(False)：路由被测试直接调用时默认值必须是真正的 bool。
    open: bool = False,
    instance_id: str | None = None,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
    contract: str | None = None,
    direction: str | None = None,
    offset: str | None = None,
    start: str | None = None,
    end: str | None = None,
    page: Annotated[int, Query(ge=1, description="页码（1 起）")] = 1,
    limit: Annotated[int, Query(ge=1, le=500, description="每页条数（1–500）")] = 20,
) -> dict[str, object]:
    """订单列表（分页；可按账号/状态/实例/活动态/合约/方向/开平/时间过滤）。

    P2-01：默认只查当前用户自有账号；``owner_id``/``aggregate`` 需管理员显式传入。

    W12-B1-C03：``open=true`` 只返回 ``PENDING/SUBMITTED/PARTIAL`` 且
    ``filled_quantity < quantity`` 的订单；与 ``status`` 同时使用语义冲突，
    直接 422（不静默忽略任一条件）。

    R-26：``total`` 是当前筛选条件下全量条数；排序固定为
    ``created_at DESC, id DESC``，保证分页稳定。``start``/``end`` 是订单时间
    （``orders.created_at``，DB UTC 口径），沿用 trade 的 ISO 解析与逆序 422。
    """
    if open and status:
        # 契约 §8.1.4：两种过滤互斥，避免前端以为取交集却拿到空集。
        raise HTTPException(
            status_code=422,
            detail={
                "code": "ORDER_FILTER_CONFLICT",
                "message": "open 与 status 不能同时使用",
                "context": {"open": open, "status": status},
            },
        )
    start_at = _trade_time_bound(start, "start")
    end_at = _trade_time_bound(end, "end")
    if start_at is not None and end_at is not None and start_at > end_at:
        raise _api_error(
            422,
            "TRADE_TIME_RANGE_INVALID",
            "start 不能晚于 end",
            start=start,
            end=end,
        )
    scope = await resolve_account_scope(
        user,
        account_id=account_id,
        owner_id=owner_id,
        aggregate=aggregate,
        db=database,
    )
    account_ids = scope["account_ids"]
    conditions: list[Any] = []
    if account_ids is not None:
        conditions.append(Order.account_id.in_(account_ids))
    if open:
        conditions.append(Order.status.in_(CANCELLABLE_ORDER_STATUSES))
        conditions.append(Order.filled_quantity < Order.quantity)
    if status:
        conditions.append(Order.status == status.upper())
    if instance_id:
        conditions.append(Order.instance_id == instance_id)
    if contract:
        conditions.append(Order.contract == contract)
    if direction:
        conditions.append(Order.direction == direction.upper())
    if offset:
        conditions.append(Order.offset == offset.upper())
    if start_at is not None:
        conditions.append(Order.created_at >= start_at)
    if end_at is not None:
        conditions.append(Order.created_at <= end_at)
    async with _session() as session:
        total = int(
            (
                await session.scalar(
                    select(func.count()).select_from(Order).where(*conditions)
                )
            )
            or 0
        )
        stmt = (
            select(Order)
            .where(*conditions)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .offset((page - 1) * limit)
            .limit(limit)
        )
        rows = (await session.execute(stmt)).scalars().all()
    orders: list[dict[str, Any]] = []
    for row in rows:
        item = _row_to_dict(row)
        # P2-05：显式命名本地接收时间（= orders.created_at，订单建单/首次投影
        # 接收时间）；柜台报单时间 broker_insert_time/broker_trading_day 原样
        # 由 row 列输出，旧行为 NULL。
        item["local_received_at"] = item.get("created_at")
        orders.append(item)
    return {
        "orders": orders,
        "total": total,
        "page": page,
        "limit": limit,
        "account_id": scope["account_id"],
        "owner_id": scope["owner_id"],
        "scope": scope["scope"],
        "aggregate": scope["aggregate"],
    }


# W1-06：仅非终态订单可撤；终态重复撤单 409 + 明确提示（幂等语义）。
CANCELLABLE_ORDER_STATUSES = frozenset({"PENDING", "SUBMITTED", "PARTIAL"})

# W12-B1-C05：改单 = 撤单 + 重下剩余量。撤单确认必须在 10s 内从 PG
# 观察到 CANCELLED（来源是 trade_gateway 的 OnRtnOrder 投影/柜台快照兜底），
# 超时绝不重下——旧的撤单链路本来就不在内存里臆测终态。
ORDER_AMEND_CANCEL_CONFIRM_SECONDS = 10.0
ORDER_AMEND_POLL_INTERVAL_SECONDS = 0.2
# 改单只允许活动且未进入部分成交的状态（PARTIAL 需先撤单，见契约 §8.1.4）。
AMENDABLE_ORDER_STATUSES = frozenset({"PENDING", "SUBMITTED"})
# 单飞租约（DB 级）：覆盖 10s 撤单确认 + 重下/审计；进程崩溃后最多
# 60s 自动失效（由下一次抢占清理过期 ACTIVE 行），不会永久锁死订单。
ORDER_AMEND_LEASE_SECONDS = 60.0
AMEND_INTENT_ACTIVE = "ACTIVE"
AMEND_INTENT_EXPIRED = "EXPIRED"
AMEND_INTENT_REPLACED = "REPLACED"
AMEND_INTENT_REPLACE_FAILED = "REPLACE_FAILED"
AMEND_INTENT_CANCEL_NOT_CONFIRMED = "CANCEL_NOT_CONFIRMED"
AMEND_INTENT_TERMINAL = "TERMINAL"
AMEND_INTENT_FAILED = "FAILED"
# 撤单确认轮询中出现的终态：订单已不可能按撤单语义改单，返回 409 而非 504。
CANCEL_CONFIRM_TERMINAL_STATUSES = frozenset({"FILLED", "REJECTED"})


async def _claim_amend_intent(
    *, order_id: str, account_id: int, actor: str, new_signal_id: str
) -> int:
    """抢占改单单飞租约（DB 部分唯一索引，跨进程/多 worker 有效）。

    先条件 UPDATE 清理过期 ACTIVE 行（崩溃兜底），再 INSERT；并发冲突由
    ``uq_order_amend_intents_active`` 拒绝，返回 409 ``ORDER_AMEND_IN_PROGRESS``。
    抢占失败不产生任何副作用（不审计、不撤单、不重下）。
    """
    now = datetime.now(UTC)
    try:
        async with _session() as session:
            await session.execute(
                update(OrderAmendIntent)
                .where(
                    OrderAmendIntent.order_id == order_id,
                    OrderAmendIntent.status == AMEND_INTENT_ACTIVE,
                    OrderAmendIntent.expires_at < now,
                )
                .values(status=AMEND_INTENT_EXPIRED, updated_at=now)
            )
            intent = OrderAmendIntent(
                order_id=order_id,
                account_id=account_id,
                actor=actor,
                new_signal_id=new_signal_id,
                status=AMEND_INTENT_ACTIVE,
                created_at=now,
                updated_at=now,
                expires_at=now + timedelta(seconds=ORDER_AMEND_LEASE_SECONDS),
            )
            session.add(intent)
            await session.flush()
            return int(intent.id)
    except IntegrityError as exc:
        raise _amend_error(
            409,
            "ORDER_AMEND_IN_PROGRESS",
            "该订单已有改单请求正在处理，请刷新订单状态后重试",
            order_id=order_id,
        ) from exc


async def _release_amend_intent(intent_id: int, status: str) -> None:
    """把租约置终态（成功/504/502/异常统一出口调用）。

    释放失败只记日志、不覆盖业务结果：``expires_at`` 到期后下一次抢占会
    自动清理，最多阻塞一个租约周期；让释放异常改变已发生的撤单/重下事实
    反而会诱导用户重复操作。
    """
    try:
        async with _session() as session:
            await session.execute(
                update(OrderAmendIntent)
                .where(
                    OrderAmendIntent.id == intent_id,
                    OrderAmendIntent.status == AMEND_INTENT_ACTIVE,
                )
                .values(status=status, updated_at=datetime.now(UTC))
            )
    except Exception:  # noqa: BLE001 - 租约到期兜底，释放失败不得改变业务结果
        logger.exception("改单单飞租约释放失败：intent=%s status=%s", intent_id, status)


def _amend_error(
    status_code: int, code: str, message: str, **context: object
) -> HTTPException:
    """改单错误体（新增端点统一 code/message/context，契约 §8.1.1）。"""
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, "context": dict(context)},
    )


class AmendOrderIn(BaseModel):
    """改单请求：至少一项，且必须产生实际变化（契约 §8.1.4 W12-B1-C05）。

    ``quantity`` 是**目标总数量**（不是增量），必须大于已成交量；重下量由
    后端按 ``quantity - filled_quantity`` 计算。``limit_price`` 只允许
    修改 LIMIT 单的价格。
    """

    # 契约 §8.1.1：价格一律字符串传输；用 str 接收后自行解析，保证
    # 业务 422 走本批统一错误体（而不是 FastAPI 默认校验列表）。
    limit_price: str | None = Field(default=None, description="新限价字符串（仅 LIMIT 单）")
    quantity: int | None = Field(default=None, description="目标总数量（须大于已成交量）")
    reason: str | None = Field(default=None, max_length=200)


def _parse_amend_price(value: str | None) -> Decimal | None:
    """改单限价字符串 → Decimal；非法格式 422 ``AMEND_PRICE_INVALID``。"""
    if value is None:
        return None
    try:
        parsed = Decimal(value.strip())
    except ArithmeticError as exc:
        raise _amend_error(
            422, "AMEND_PRICE_INVALID", "限价格式非法", limit_price=value
        ) from exc
    if not parsed.is_finite():
        raise _amend_error(422, "AMEND_PRICE_INVALID", "限价格式非法", limit_price=value)
    return parsed


async def _resolve_amend_account(order: Order, user: CurrentUser) -> int:
    """解析改单目标账号并做归属校验（越权/不存在统一 404）。

    与撤单（C04）同语义：普通用户缺省用当前激活账号；无激活账号是
    **前置条件缺失**（409 ``NO_ACTIVE_ACCOUNT``），不是订单不存在，不得
    伪装成 404；订单不属于激活账号才是 404（不泄露他人订单存在性）。
    管理员可跨账号（用订单自身账号路由）。
    """
    if _is_admin(user):
        if order.account_id is None:
            raise _amend_error(
                409,
                "ORDER_NOT_AMENDABLE",
                f"订单 {order.order_id} 缺少交易账号，无法改单",
                order_id=order.order_id,
            )
        return int(order.account_id)
    active = (
        await AccountService().get_active_id(owner_id=user.id)
        if getattr(user, "id", None) is not None
        else None
    )
    if active is None:
        raise _amend_error(
            409,
            "NO_ACTIVE_ACCOUNT",
            "当前用户没有激活交易账号，请先激活后再改单",
            order_id=order.order_id,
        )
    if order.account_id is None or int(order.account_id) != int(active):
        raise _amend_error(
            404, "ORDER_NOT_FOUND", f"订单 {order.order_id} 不存在", order_id=order.order_id
        )
    return int(active)


async def _wait_for_cancel_confirmation(order_pk: int) -> str:
    """轮询 PG 直到撤单结果：``CANCELLED`` / ``FILLED`` / ``REJECTED`` / ``TIMEOUT``。

    只读取 trade_gateway 投影落库的 ``orders.status``（真实柜台回报），
    不做任何本地状态推测。``FILLED/REJECTED`` 必须原样返回：它们不是
    "撤单未确认"，而是订单已进入终态，调用方要返回 409 而不是 504。
    超时返回后调用方必须 504 且不得重下。
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ORDER_AMEND_CANCEL_CONFIRM_SECONDS
    while True:
        async with _session() as session:
            status = (
                await session.execute(select(Order.status).where(Order.id == order_pk))
            ).scalar_one_or_none()
        normalized = str(status or "").upper()
        if normalized == "CANCELLED":
            return "CANCELLED"
        if normalized in CANCEL_CONFIRM_TERMINAL_STATUSES:
            return normalized
        remaining = deadline - loop.time()
        if remaining <= 0:
            return "TIMEOUT"
        await asyncio.sleep(min(ORDER_AMEND_POLL_INTERVAL_SECONDS, remaining))


async def _record_amend_result(detail: dict[str, Any]) -> None:
    """改单结果审计（尽力而为）。

    动作（撤单/重下）已经发生、无法回滚；结果审计失败不得改变返回给用户的
    真实状态，否则用户会重复操作——只记录错误日志，请求审计已在动作前落库。
    """
    try:
        await record_audit("order.amend.result", "api_dashboard", detail)
    except Exception:  # noqa: BLE001 - 审计失败不能掩盖已发生的撤单/重下事实
        logger.exception("改单结果审计失败：%s", detail.get("order_id"))


async def _amend_via_outbox(
    order: Order,
    user: CurrentUser,
    payload: AmendOrderIn,
    *,
    target_account: int,
    status: str,
    filled: Decimal,
    old_limit_price: Decimal | None,
    target_quantity: Decimal,
    new_limit_price: Decimal | None,
    new_signal_id: str,
    intent_id: int,
) -> dict[str, object]:
    """O4-A2/O4-D：改单的撤单腿/重下腿永远走 outbox（不 direct publish）。

    事务边界（设计页 §23.4/§30，INV-O1/O4A-1）：
    - ``order.amend.request`` 审计与 CANCEL outbox（``enqueue_cancel``，target=原订单）
      同一事务提交；提交后**不** direct ``publish_order_cancel``，由 dispatcher 投递。
    - 等待语义完全复用 ``_wait_for_cancel_confirmation``：只有 ``CANCELLED`` 继续；
      ``FILLED/REJECTED`` → 409、超时 → 504，两者都绝不写 replacement outbox。
    - 撤单确认后重读成交量并计算 remaining；``order.amend.result`` 审计与 replacement
      ORDER outbox（新 signal_id，``client_request_id=amend-<intent_id>`` 防同一 intent
      重复入队）同一事务提交；提交后**不** direct ``publish_order_command``。
    - 任一入队失败：事务回滚（不会出现“审计有、outbox 无”），返回 502。

    租约/状态机沿用 ``OrderAmendIntent``（ACTIVE → REPLACED/REPLACE_FAILED/
    CANCEL_NOT_CONFIRMED/TERMINAL/FAILED），不新增状态。
    """
    intent_status = AMEND_INTENT_FAILED
    try:
        request_detail: dict[str, Any] = {
            "order_id": order.order_id,
            "account_id": target_account,
            "contract": order.contract,
            "direction": order.direction,
            "offset": order.offset,
            "price_type": order.price_type,
            "before_status": status,
            "old_quantity": _fmt(Decimal(order.quantity)),
            "old_limit_price": _fmt(old_limit_price),
            "target_quantity": str(target_quantity),
            "new_limit_price": _fmt(new_limit_price),
            "filled_quantity": _fmt(filled),
            "order_ref": order.order_ref,
            "front_id": order.front_id,
            "session_id": order.session_id,
            "new_signal_id": new_signal_id,
            "reason": payload.reason,
            "result": "requested",
            "delivery": "outbox",
        }
        try:
            async with _session() as session:
                cancel_row, _ = await enqueue_cancel(
                    session,
                    outbox_id=str(uuid4()),
                    target_order_id=order.order_id,
                    account_id=target_account,
                    actor=user.username,
                    reason=payload.reason or "amend",
                )
                request_detail["outbox_id"] = cancel_row.outbox_id
                session.add(
                    AuditLog(
                        action="order.amend.request",
                        actor=user.username,
                        detail=request_detail,
                    )
                )
        except CancelTargetUnavailableError as exc:
            # 校验后订单已被撤/成交（并发窗口）：明确 409，不建行、不重下。
            intent_status = AMEND_INTENT_TERMINAL
            raise _amend_error(
                409,
                "ORDER_NOT_AMENDABLE",
                f"订单在改单前已不可撤：{exc}，未重新下单",
                order_id=order.order_id,
                before_status=status,
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 入队失败必须 502，且审计随事务回滚
            logger.error(
                "改单撤单 outbox 入队失败 order_id=%s: %s", order.order_id, exc
            )
            raise _amend_error(
                502,
                "AMEND_CANCEL_OUTBOX_FAILED",
                "撤单指令入队失败，订单未变更，请稍后重试",
                order_id=order.order_id,
            ) from exc

        outcome = await _wait_for_cancel_confirmation(int(order.id))
        if outcome in CANCEL_CONFIRM_TERMINAL_STATUSES:
            intent_status = AMEND_INTENT_TERMINAL
            await _record_amend_result(
                {
                    "order_id": order.order_id,
                    "account_id": target_account,
                    "result": "order_terminal",
                    "outcome": outcome,
                    "new_signal_id": new_signal_id,
                    "cancel_outbox_id": cancel_row.outbox_id,
                }
            )
            raise _amend_error(
                409,
                "ORDER_NOT_AMENDABLE",
                f"订单在撤单确认过程中已进入终态 {outcome}，未重新下单",
                order_id=order.order_id,
                before_status=status,
                after_status=outcome,
            )
        if outcome != "CANCELLED":
            intent_status = AMEND_INTENT_CANCEL_NOT_CONFIRMED
            await _record_amend_result(
                {
                    "order_id": order.order_id,
                    "account_id": target_account,
                    "result": "cancel_not_confirmed",
                    "outcome": outcome,
                    "new_signal_id": new_signal_id,
                    "cancel_outbox_id": cancel_row.outbox_id,
                }
            )
            raise _amend_error(
                504,
                "CANCEL_NOT_CONFIRMED",
                (
                    f"撤单未在 {ORDER_AMEND_CANCEL_CONFIRM_SECONDS:.0f} 秒内确认，"
                    "原订单可能仍然有效；未重新下单，请刷新订单后重试"
                ),
                order_id=order.order_id,
                outcome=outcome,
            )

        # 撤单确认后重读最新成交量：撤单前可能发生部分成交，重下量以当前为准。
        async with _session() as session:
            confirmed = await session.get(Order, order.id)
        filled_now = (
            Decimal(confirmed.filled_quantity or ZERO) if confirmed is not None else filled
        )
        remaining = Decimal(format((target_quantity - filled_now).normalize(), "f"))
        if remaining <= ZERO:
            intent_status = AMEND_INTENT_REPLACE_FAILED
            await _record_amend_result(
                {
                    "order_id": order.order_id,
                    "account_id": target_account,
                    "result": "replace_skipped",
                    "filled_quantity": _fmt(filled_now),
                    "new_signal_id": new_signal_id,
                    "cancel_outbox_id": cancel_row.outbox_id,
                }
            )
            raise _amend_error(
                502,
                "REPLACE_FAILED",
                "原挂单已撤销，但目标总量已被成交覆盖，未重新下单，请手动核对",
                order_id=order.order_id,
                filled_quantity=_fmt(filled_now),
            )

        command = OrderCommand(
            instance_id="manual",
            contract=order.contract,
            symbol=order.symbol,
            direction=Direction(str(order.direction)),
            offset=Offset(str(order.offset)),
            quantity=Quantity(remaining),
            price_type=PriceType(str(order.price_type)),
            limit_price=Price(new_limit_price) if new_limit_price is not None else None,
            signal_id=new_signal_id,
            account_id=target_account,
            # 保留原单的保护单参数，避免改单丢失用户已设置的止损/止盈。
            stop_loss_price=(
                Price(order.stop_loss_price) if order.stop_loss_price is not None else None
            ),
            take_profit_price=(
                Price(order.take_profit_price) if order.take_profit_price is not None else None
            ),
            trailing_mode=str(order.trailing_mode or "NONE"),
            trail_distance=order.trail_distance,
        )
        replace_detail: dict[str, Any] = {
            "order_id": order.order_id,
            "account_id": target_account,
            "result": "replaced",
            "new_signal_id": new_signal_id,
            "remaining_quantity": _fmt(remaining),
            "target_quantity": str(target_quantity),
            "filled_quantity": _fmt(filled_now),
            "price_type": order.price_type,
            "new_limit_price": _fmt(new_limit_price),
            "delivery": "outbox",
        }
        try:
            now = datetime.now(UTC)
            async with _session() as session:
                replacement_row = await enqueue(
                    outbox_id=str(uuid4()),
                    source="MANUAL",
                    account_id=target_account,
                    instance_id="manual",
                    idempotency_key=command.idempotency_key,
                    contract=command.contract,
                    symbol=command.symbol,
                    direction=str(command.direction),
                    offset=str(command.offset),
                    quantity=command.quantity,
                    payload=command_to_payload(command),  # type: ignore[arg-type]
                    expires_at=now
                    + timedelta(seconds=settings.outbox_manual_ttl_seconds),
                    signal_id=new_signal_id,
                    # 同一 amend intent 重试/并发不得写出第二行 replacement；
                    # 504 后用户新 intent → 新 id，允许重新改单。
                    client_request_id=f"amend-{intent_id}",
                    now=now,
                    session=session,
                )
                replace_detail["outbox_id"] = replacement_row.outbox_id
                session.add(
                    AuditLog(
                        action="order.amend.result",
                        actor=user.username,
                        detail=replace_detail,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - 旧单已撤，重下入队失败必须 502
            intent_status = AMEND_INTENT_REPLACE_FAILED
            await _record_amend_result(
                {
                    "order_id": order.order_id,
                    "account_id": target_account,
                    "result": "replace_failed",
                    "new_signal_id": new_signal_id,
                    "remaining_quantity": _fmt(remaining),
                    "error": str(exc),
                    "cancel_outbox_id": cancel_row.outbox_id,
                }
            )
            raise _amend_error(
                502,
                "REPLACE_FAILED",
                "原挂单已撤销，重新下单失败，请手动重新下单",
                order_id=order.order_id,
                new_signal_id=new_signal_id,
            ) from exc

        intent_status = AMEND_INTENT_REPLACED
        return {
            "accepted": True,
            "old_order_id": order.order_id,
            "cancel_status": "CANCELLED",
            "remaining_quantity": _fmt(remaining),
            "new_signal_id": new_signal_id,
            "price_type": order.price_type,
            "limit_price": _fmt(new_limit_price),
            "account_id": target_account,
            "queued": True,
            "cancel_outbox_ids": [cancel_row.outbox_id],
            "replace_outbox_ids": [replacement_row.outbox_id],
            "note": (
                "撤单已确认；剩余量已入队 trade.order（outbox 投递，新单尚未确认，"
                "请刷新订单列表核对）"
            ),
        }
    finally:
        await _release_amend_intent(intent_id, intent_status)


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


OUTBOX_CANCEL_UNAVAILABLE = "OUTBOX_CANCEL_UNAVAILABLE"


def _cancel_audit_detail(
    order: Order,
    *,
    account_id: int,
    status: str,
    reason: str | None,
    result: str,
    outbox_id: str | None = None,
) -> dict[str, Any]:
    """撤单审计 detail（附加 outbox 证据）。"""
    detail: dict[str, Any] = {
        "order_id": order.order_id,
        "account_id": account_id,
        "contract": order.contract,
        "direction": order.direction,
        "offset": order.offset,
        "quantity": str(order.quantity),
        "filled_quantity": str(order.filled_quantity),
        "before_status": status,
        "order_ref": order.order_ref,
        "front_id": order.front_id,
        "session_id": order.session_id,
        "result": result,
        "reason": reason,
    }
    if outbox_id is not None:
        detail["outbox_id"] = outbox_id
    return detail


async def _cancel_via_outbox(
    order: Order,
    user: CurrentUser,
    *,
    target_account: int,
    status: str,
    reason: str | None,
) -> dict[str, object]:
    """O4-A：audit + CANCEL outbox 同事务，不 direct publish（INV-O4A-1/2）。

    重复“在途”撤单返回既有行（``duplicate=true``），不新增行也不 500；
    订单在事务内已转为终态/无可撤量 → 409（不建行）。
    """
    outbox_id = str(uuid4())
    created = False
    try:
        async with _session() as session:
            row, created = await enqueue_cancel(
                session,
                outbox_id=outbox_id,
                target_order_id=order.order_id,
                account_id=target_account,
                actor=user.username,
                reason=reason,
            )
            resolved_outbox_id = row.outbox_id
            session.add(
                AuditLog(
                    action="order.cancel.request",
                    actor=user.username,
                    detail=_cancel_audit_detail(
                        order,
                        account_id=target_account,
                        status=status,
                        reason=reason,
                        result="requested" if created else "deduplicated",
                        outbox_id=resolved_outbox_id,
                    ),
                )
            )
    except CancelTargetUnavailableError as exc:
        # 预检后订单被并发撤/成交（窗口）：仍要留审计，否则唯一“已拒绝”
        # 证据只剩响应体。审计失败不得掩盖 409。
        try:
            await record_audit(
                "order.cancel.request",
                user.username,
                {
                    **_cancel_audit_detail(
                        order,
                        account_id=target_account,
                        status=status,
                        reason=reason,
                        result="unavailable",
                    ),
                    "error": str(exc),
                },
            )
        except Exception:  # noqa: BLE001 - 审计失败不得掩盖 409
            logger.exception("撤单 409 审计写入失败 order_id=%s", order.order_id)
        raise HTTPException(
            status_code=409,
            detail=f"订单 {order.order_id} 已不可撤：{exc}",
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 入队失败必须 503，不得假装已投递
        logger.error("撤单 outbox 入队失败 order_id=%s: %s", order.order_id, exc)
        raise HTTPException(
            status_code=503,
            detail={
                "code": OUTBOX_CANCEL_UNAVAILABLE,
                "message": "撤单指令暂不可入队，请稍后重试",
            },
        ) from exc
    return {
        "accepted": True,
        "queued": True,
        "order_id": order.order_id,
        "account_id": target_account,
        "status": status,
        "state": "QUEUED",
        "outbox_ids": [resolved_outbox_id],
        "duplicate": not created,
        "note": "撤单指令已入队，等待交易出口受理；执行结果见订单状态 / trade.order.status",
    }


@router.post("/orders/{order_id}/cancel", status_code=202)
async def cancel_order(
    order_id: str,
    user: CurrentUser,
    payload: CancelOrderIn | None = None,
) -> dict[str, object]:
    """系统撤单（W1-06/O4-D）：写审计 + CANCEL outbox（同事务）→ 202。

    本接口不直连 CTP；trade_gateway 路由到账号会话并做 fail-closed 撤单。
    O4-D 硬切后撤单永远写 CANCEL outbox（不 direct publish），由 dispatcher
    投递。调用方应轮询 ``GET /api/trading/orders`` 直至 ``status=CANCELLED``。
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

    return await _cancel_via_outbox(
        order,
        user,
        target_account=target_account,
        status=status,
        reason=payload.reason if payload is not None else None,
    )


@router.post("/orders/{order_id}/amend", status_code=202)
async def amend_order(
    order_id: str, payload: AmendOrderIn, user: CurrentUser
) -> dict[str, object]:
    """手工单改价/改量（W12-B1-C05）：撤单 + 重下剩余量。

    硬约束（契约 §8.1.4 / §8.1.10）：

    - 仅 ``instance_id='manual'``（策略单返回 409）；
    - 仅 ``PENDING/SUBMITTED``（PARTIAL 及终态返回 409）；
    - 改价仅 LIMIT；``quantity`` 是目标总量且必须大于已成交量；
    - 数据库级单飞：同一订单同一时刻只允许一个 amend（``order_amend_intents``
      部分唯一索引），并发抢占失败返回 409 ``ORDER_AMEND_IN_PROGRESS``；
    - ``order.amend.request`` 审计与 CANCEL outbox 同事务提交（失败即不撤单）；
    - 10s 内轮询 PG 到 ``CANCELLED``，超时返回 504 且**绝不重下**；轮询中
      出现 ``FILLED/REJECTED`` 是终态，返回 409 ``ORDER_NOT_AMENDABLE``；
    - 重下使用新 ``signal_id``（不复用旧幂等键），失败返回 502。

    本接口不直连 CTP：撤单/重下的 outbox 行由 dispatcher 投递给 trade_gateway。
    O4-D 硬切后永远走 outbox：``order.amend.request`` + CANCEL outbox、
    ``order.amend.result`` + replacement ORDER outbox 分别同事务提交且不
    direct publish；响应含 ``queued/cancel_outbox_ids/replace_outbox_ids``。
    """
    async with _session() as session:
        order = (
            await session.execute(select(Order).where(Order.order_id == order_id))
        ).scalar_one_or_none()
    if order is None:
        raise _amend_error(404, "ORDER_NOT_FOUND", f"订单 {order_id} 不存在", order_id=order_id)
    target_account = await _resolve_amend_account(order, user)

    status = str(order.status).upper()
    if str(order.instance_id) != "manual":
        raise _amend_error(
            409,
            "ORDER_NOT_AMENDABLE_STRATEGY",
            "策略单不允许改价/改量，请撤单后由策略重新下单",
            order_id=order.order_id,
            instance_id=order.instance_id,
        )
    if status not in AMENDABLE_ORDER_STATUSES:
        raise _amend_error(
            409,
            "ORDER_NOT_AMENDABLE",
            (
                f"订单状态 {status} 不可改单（仅 PENDING/SUBMITTED；"
                "部分成交请先撤单再手动重下）"
            ),
            order_id=order.order_id,
            before_status=status,
        )

    filled = Decimal(order.filled_quantity or ZERO)
    limit_price_in = _parse_amend_price(payload.limit_price)
    if limit_price_in is None and payload.quantity is None:
        raise _amend_error(
            422, "AMEND_NO_CHANGE", "改单至少需要 limit_price 或 quantity 之一",
            order_id=order.order_id,
        )
    if limit_price_in is not None:
        if str(order.price_type).upper() != PriceType.LIMIT.value:
            raise _amend_error(
                422,
                "AMEND_PRICE_TYPE",
                "仅限价单可修改价格",
                order_id=order.order_id,
                price_type=order.price_type,
            )
        if limit_price_in <= ZERO:
            raise _amend_error(
                422,
                "AMEND_PRICE_TYPE",
                "限价必须大于 0",
                order_id=order.order_id,
                limit_price=str(limit_price_in),
            )
    if payload.quantity is not None and (
        payload.quantity <= 0 or Decimal(payload.quantity) <= filled
    ):
        raise _amend_error(
            422,
            "AMEND_QUANTITY_BELOW_FILLED",
            f"目标总量必须大于已成交量 {_fmt(filled)}",
            order_id=order.order_id,
            quantity=payload.quantity,
            filled_quantity=_fmt(filled),
        )

    # DB 数值列（QTY numeric(18,4) / MONEY numeric(20,8)）读回带尾零，
    # 统一去尾零后再比较/投递，与项目 _fmt 数值约定一致。
    target_quantity = Decimal(
        format(
            (
                Decimal(payload.quantity)
                if payload.quantity is not None
                else Decimal(order.quantity)
            ).normalize(),
            "f",
        )
    )
    old_limit_price = Decimal(order.limit_price) if order.limit_price is not None else None
    new_limit_price = limit_price_in if limit_price_in is not None else old_limit_price
    if new_limit_price is not None:
        new_limit_price = Decimal(format(new_limit_price.normalize(), "f"))
    price_changed = limit_price_in is not None and old_limit_price != limit_price_in
    quantity_changed = (
        payload.quantity is not None and Decimal(order.quantity) != Decimal(payload.quantity)
    )
    if not price_changed and not quantity_changed:
        raise _amend_error(
            422, "AMEND_NO_CHANGE", "改单未产生任何变化", order_id=order.order_id
        )

    # 每次改单生成全新 signal_id：重下必须是独立订单，不能复用旧幂等键
    # （旧键已被 trade_gateway 占位，复用会被判重复丢弃）。长度上限同
    # manual_order：orders.signal_id 是 varchar(32)。
    new_signal_id = f"manual-{uuid4().hex[:24]}"

    # 严重级并发修复：同一订单同时只允许一个 amend。抢占在审计/撤单之前，
    # 冲突方立即 409 ORDER_AMEND_IN_PROGRESS，不产生任何副作用；成功后
    # 无论 202/504/502/异常都经 finally 释放租约（进程崩溃由 expires_at 兜底）。
    intent_id = await _claim_amend_intent(
        order_id=order.order_id,
        account_id=target_account,
        actor=user.username,
        new_signal_id=new_signal_id,
    )
    # O4-D 硬切：撤单腿/重下腿永远经 outbox（不 direct publish）。
    return await _amend_via_outbox(
        order,
        user,
        payload,
        target_account=target_account,
        status=status,
        filled=filled,
        old_limit_price=old_limit_price,
        target_quantity=target_quantity,
        new_limit_price=new_limit_price,
        new_signal_id=new_signal_id,
        intent_id=intent_id,
    )


def _trade_time_bound(value: str | None, field: str) -> datetime | None:
    """解析 ISO 时间 query（C06）：非法格式 422（结构化错误体）。

    无时区的时间按 UTC 解释（与 ``projections._parse_ts`` 一致）；
    带时区的先转 UTC 再比较，避免本地/UTC 混用。
    """
    if value is None or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "TRADE_TIME_INVALID",
                "message": f"{field} 不是合法的 ISO 时间",
                "context": {"field": field, "value": value},
            },
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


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
        db=database,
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
        db=database,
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


class SettlementAutoIn(BaseModel):
    """C20 import-auto：前端读取文件文本后提交，不做 multipart。"""

    text: str = Field(min_length=1)
    account_id: int = Field(description="结算单所属交易账号（必填）")
    source: str | None = Field(default=None, min_length=1, max_length=32)
    date: datetime | None = None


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
    if not positions and payload.equity is None and not payload.cash:
        # INV-S2-06：整体无资金且无持仓不落结算行、不落 document。
        raise _api_error(
            422,
            "SETTLEMENT_FORMAT_UNRECOGNIZED",
            "结算单未识别到资金或持仓",
            account_id=payload.account_id,
        )
    await _ensure_account_exists(payload.account_id)
    result = await import_settlement(
        date=payload.date,
        source=payload.source,
        account_id=payload.account_id,
        positions=positions,
        equity=payload.equity,
        cash=payload.cash,
        document=build_document(
            positions=positions,
            equity=payload.equity,
            cash=payload.cash,
            parse_status="raw_missing",
        ),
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
    except SettlementTooLargeError as exc:
        raise _api_error(
            422, "SETTLEMENT_TOO_LARGE", str(exc), account_id=payload.account_id
        ) from exc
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
        document=build_ctp_document(payload.text, parsed),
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
    except SettlementTooLargeError as exc:
        raise _api_error(
            422, "SETTLEMENT_TOO_LARGE", str(exc), account_id=payload.account_id
        ) from exc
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
            equity=group.get("equity"),
            document=build_document(
                positions=group["positions"],
                equity=group.get("equity"),
                raw_format="csv",
                raw_text=payload.text,
                parse_status="parsed",
            ),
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


async def _account_name_map(session: Any, account_ids: set[int]) -> dict[int, str]:
    """账号 id → 名称（结算记录展示用）。

    R-17.3：历史已删账号可能没有对应行（或 ``account_id`` 已被 FK 置空），
    调用方按缺失落 ``None``，由前端显示“已删除”；查询本身不因历史账号报错。
    """
    if not account_ids:
        return {}
    rows = await session.execute(
        select(TradeAccount.id, TradeAccount.name).where(
            TradeAccount.id.in_(account_ids)
        )
    )
    return {int(account_id): str(name) for account_id, name in rows.all()}


def _cst_date_start(day: date) -> datetime:
    """Asia/Shanghai 自然日 00:00 → UTC 时刻。

    ``settlements.date`` 以带时区的时间戳存储（导入时按 CST 自然日 00:00
    规范后转 UTC 落库），因此日期过滤不能拿 ``date`` 直接与 UTC naive 值
    比较：必须把北京自然日的起止先转成同一时区口径的绝对时刻。
    """
    return day_bounds_cst(day)[0]


def _cst_day_expr(column: Any) -> Any:
    """timestamptz 列 → Asia/Shanghai 自然日（SQL 下推）。

    同账号同日判定不能用时间戳精确相等：历史行可能落在 UTC 00:00，新行落在
    CST 00:00 → UTC 前一日 16:00，两者其实是同一个 CST 自然日。统一按
    ``date(timezone('Asia/Shanghai', date))`` 比较，兼顾新旧数据（INV-S2-10）。
    """
    return sql_cst_date(column)


def _business_date(value: datetime) -> date:
    """DB 时间戳 → Asia/Shanghai 自然日（naive 按 UTC 兼容历史）。

    naive 值视为 UTC 再转 CST（保留历史落库口径），因此不能直接交给
    ``to_cst``（它把 naive 当 CST）；aware 值的转换统一走 helper。
    """
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return to_cst(moment).date()


@router.get("/settlements")
async def list_settlements(
    user: CurrentUser,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
    start_date: date | None = None,
    end_date: date | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, object]:
    """结算单列表；P2-01 默认只查当前用户自有账号（显式全量才含 NULL 归属行）。

    R-17.3：普通用户 ``aggregate=true``（不传 ``account_id``）是**本人全部账号**
    总视图——含已停用/历史账号，但绝不扩到他人；管理员 ``aggregate=true`` 仍是
    全量，``owner_id`` 仍按 owner 聚合。

    本批新增：``start_date``/``end_date`` 按 Asia/Shanghai 交易日自然日过滤
    （含起止），``page`` + ``limit`` 分页，``total`` 为过滤后总数；排序固定
    ``date DESC, imported_at DESC, id DESC``。同账号同日存在正式结算单
    （``source NOT LIKE 'ctp:%'``）时，隐藏自动持仓快照行（不删数据）。
    """
    if start_date is not None and end_date is not None and start_date > end_date:
        raise HTTPException(status_code=422, detail="起始日期不能晚于结束日期")
    is_admin = _is_admin(user)
    if not is_admin and (owner_id is not None or aggregate):
        # 普通用户不能跨 owner 查询；aggregate 只允许“本人总视图”。
        if owner_id is not None:
            raise HTTPException(
                status_code=403, detail="普通用户不能跨交易账号或全量查看交易数据"
            )
        if account_id is not None:
            raise HTTPException(
                status_code=422, detail="aggregate 不能与 account_id/owner_id 同时使用"
            )
        scope: dict[str, Any] = {
            "account_ids": await _owned_account_ids(user),
            "account_id": None,
            "owner_id": int(user.id),
            "scope": "self",
            "aggregate": True,
        }
    else:
        scope = await resolve_account_scope(
            user,
            account_id=account_id,
            owner_id=owner_id,
            aggregate=aggregate,
            db=database,
        )
    account_ids = scope["account_ids"]
    # 用别名区分“外层待返回行”与“同账号同日的正式单存在性”子查询。
    row_alias = aliased(Settlement)
    formal = aliased(Settlement)
    formal_exists = (
        select(formal.id)
        .where(
            formal.account_id.is_not_distinct_from(row_alias.account_id),
            _cst_day_expr(formal.date) == _cst_day_expr(row_alias.date),
            ~formal.source.like("ctp:%"),
        )
        .exists()
    )
    filters: list[Any] = [
        # 自动快照 = source LIKE 'ctp:%'；同账号同日有正式单时整行不返回。
        ~and_(row_alias.source.like("ctp:%"), formal_exists)
    ]
    if account_ids is not None:
        # 非显式全量时只返回范围内账号；历史 NULL 归属行不返回（不猜归属）。
        filters.append(row_alias.account_id.in_(account_ids))
    if start_date is not None:
        filters.append(row_alias.date >= _cst_date_start(start_date))
    if end_date is not None:
        filters.append(
            row_alias.date < _cst_date_start(end_date + timedelta(days=1))
        )
    async with _session() as session:
        total = (
            await session.execute(
                select(func.count()).select_from(row_alias).where(*filters)
            )
        ).scalar_one()
        stmt = (
            select(row_alias)
            .where(*filters)
            .order_by(
                row_alias.date.desc(),
                row_alias.imported_at.desc(),
                row_alias.id.desc(),
            )
            .offset((page - 1) * limit)
            .limit(limit)
        )
        rows = (await session.execute(stmt)).scalars().all()
        names = await _account_name_map(
            session,
            {
                int(row.account_id)
                for row in rows
                if row.account_id is not None
            },
        )
    items: list[dict[str, Any]] = []
    for row in rows:
        item = _row_to_dict(row)
        item["account_name"] = (
            names.get(int(row.account_id)) if row.account_id is not None else None
        )
        items.append(item)
    return {
        "settlements": items,
        "account_id": scope["account_id"],
        "owner_id": scope["owner_id"],
        "scope": scope["scope"],
        "aggregate": scope["aggregate"],
        "total": total,
        "page": page,
        "limit": limit,
    }


async def _require_account_or_404(account_id: int) -> None:
    async with _session() as session:
        if await session.get(TradeAccount, account_id) is None:
            raise _api_error(
                404,
                "ACCOUNT_NOT_FOUND",
                f"交易账号 {account_id} 不存在",
                account_id=account_id,
            )


@router.post("/settlements/import-auto")
async def import_settlement_auto_api(
    payload: SettlementAutoIn, user: CurrentUser
) -> dict[str, object]:
    """自动识别 CTP/CSV 并导入结算单（W12-B1-C20，仅管理员）。

    复用现有 CTP/CSV 解析与 ``import_settlement``（幂等覆盖、持仓对账、
    审计）；失败按契约返回 ``SETTLEMENT_EMPTY/FORMAT_UNRECOGNIZED/PARSE_FAILED``。
    不做 multipart：前端读取文件文本后提交本端点。
    """
    if not _is_admin(user):
        raise _api_error(403, "ADMIN_REQUIRED", "仅管理员可导入结算单")
    if not payload.text.strip():
        raise _api_error(422, "SETTLEMENT_EMPTY", "结算单内容为空")
    await _require_account_or_404(payload.account_id)
    try:
        parsed = parse_settlement_auto(
            payload.text,
            default_date=payload.date,
            default_source=payload.source,
        )
    except SettlementTooLargeError as exc:
        raise _api_error(
            422,
            "SETTLEMENT_TOO_LARGE",
            str(exc),
            account_id=payload.account_id,
        ) from exc
    except (ValueError, ArithmeticError) as exc:
        raise _api_error(
            422,
            "SETTLEMENT_PARSE_FAILED",
            f"结算单解析失败：{exc}",
            account_id=payload.account_id,
        ) from exc
    if parsed is None:
        raise _api_error(
            422,
            "SETTLEMENT_FORMAT_UNRECOGNIZED",
            "无法识别结算单格式（支持 CTP 标准文本或归一化 CSV）",
            account_id=payload.account_id,
        )

    results: list[dict[str, object]] = []
    if parsed["format"] == "ctp":
        result = await import_settlement(
            date=parsed["date"],
            source=payload.source or "ctp",
            account_id=payload.account_id,
            positions=parsed["positions"],
            equity=parsed["equity"],
            cash=parsed["cash"],
            document=build_ctp_document(payload.text, parsed),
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
                "format": "ctp",
            },
        )
    else:
        for group in parsed["groups"]:
            result = await import_settlement(
                date=group["date"],
                source=group["source"],
                account_id=payload.account_id,
                positions=group["positions"],
                equity=group.get("equity"),
                document=build_document(
                    positions=group["positions"],
                    equity=group.get("equity"),
                    raw_format="csv",
                    raw_text=payload.text,
                    parse_status="parsed",
                ),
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
                    "format": "csv",
                },
            )
    return {
        "imported": len(results),
        "format": parsed["format"],
        "results": results,
    }


def _parse_iso_day(value: str | None, field: str) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise _api_error(
            422,
            "SETTLEMENT_DATE_INVALID",
            f"{field} 日期格式非法，应为 YYYY-MM-DD",
            field=field,
        ) from exc


@router.get("/settlements/equity-curve")
async def settlement_equity_curve(
    user: CurrentUser,
    account_id: int = Query(ge=1),
    start: str | None = None,
    end: str | None = None,
) -> dict[str, Any]:
    """结算权益曲线 + 13 项指标（W12-B1-C21）。

    权益只取 ``settlements.diff_summary.equity``，不插值；数据不足返回
    200 + null 指标 + ``missing`` 标注。普通用户越权与不存在统一 404。
    """
    async with _session() as session:
        account = await session.get(TradeAccount, account_id)
    if account is None or (not _is_admin(user) and account.owner_id != user.id):
        raise _api_error(
            404,
            "ACCOUNT_NOT_FOUND",
            f"交易账号 {account_id} 不存在",
            account_id=account_id,
        )
    start_day = _parse_iso_day(start, "start")
    end_day = _parse_iso_day(end, "end")
    if start_day is not None and end_day is not None and start_day > end_day:
        raise _api_error(
            422,
            "SETTLEMENT_DATE_RANGE",
            "start 不能晚于 end",
            start=start_day.isoformat(),
            end=end_day.isoformat(),
        )
    return await build_equity_curve(account_id, start=start_day, end=end_day)


# 结算单拉取观测（Wave S3-C）：admin-only，白名单字段，不含原文/凭证/PII。
_SETTLEMENT_FETCH_JOB_FIELDS: tuple[str, ...] = (
    "account_id",
    "trading_day",
    "source",
    "status",
    "attempts",
    "next_attempt_at",
    "last_error_code",
    "last_error_msg",
    "settlement_id",
    "raw_bytes",
    "created_at",
    "updated_at",
)
_SETTLEMENT_FETCH_JOB_STATUSES = frozenset(SETTLEMENT_FETCH_STATUSES)
_SETTLEMENT_FETCH_ERROR_MSG_LIMIT = 256


def _require_admin(user: CurrentUser, action: str) -> None:
    """观测接口统一 admin 门禁（普通用户 403）。"""
    if not _is_admin(user):
        raise _api_error(403, "ADMIN_REQUIRED", f"仅管理员可{action}")


async def _settlement_fetcher_heartbeat() -> dict[str, Any]:
    """读 fetcher 心跳（Redis ``proc:settlement_fetcher:hb``，只读）。

    只返回存活状态/最近时间/年龄，不含账号、凭证或原文；Redis 不可用时
    降级为 ``alive=false`` + ``error=redis_unavailable``，不让观测接口 500。
    """
    key = f"{settings.redis_key_prefix}:proc:settlement_fetcher:hb"
    try:
        client = redis.from_url(settings.redis_url, decode_responses=True)
        try:
            value = await client.get(key)
        finally:
            await client.aclose()
    except Exception as exc:  # noqa: BLE001 - 观测接口不因 Redis 故障失败
        logger.warning("读取结算单 fetcher 心跳失败: %s", exc)
        return {
            "alive": False,
            "last_seen_at": None,
            "age_seconds": None,
            "error": "redis_unavailable",
        }
    if not value:
        return {"alive": False, "last_seen_at": None, "age_seconds": None}
    try:
        seen = datetime.fromisoformat(str(value))
    except ValueError:
        return {"alive": True, "last_seen_at": str(value), "age_seconds": None}
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    age = max(0, int((datetime.now(UTC) - seen).total_seconds()))
    return {"alive": True, "last_seen_at": seen.isoformat(), "age_seconds": age}


@router.get("/settlements/fetch/summary")
async def settlement_fetch_summary(user: CurrentUser) -> dict[str, Any]:
    """结算单自动拉取摘要（admin-only；W3-17）。

    计数/成功率来自 ``settlement_fetch.summarize``；fetcher 心跳来自 Redis。
    **绝不返回**原文、凭证、客户号或账号 PII（INV-S3-01）。
    """
    _require_admin(user, "查看结算单拉取摘要")
    summary = await settlement_fetch_jobs.summarize()
    summary["fetcher_heartbeat"] = await _settlement_fetcher_heartbeat()
    return summary


@router.get("/settlements/fetch/jobs")
async def settlement_fetch_jobs_list(
    user: CurrentUser,
    status: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """结算单拉取作业分页（admin-only；W3-17）。

    ``status`` 只接受合法状态枚举（大小写不敏感），非法值 422；响应字段是
    严格白名单——不含租约、hash、trigger，也不含原文/凭证/PII；
    ``last_error_msg`` 再次截断 256 字（DB 层已截断，防未来写入放大）。
    """
    _require_admin(user, "查看结算单拉取作业")
    if status is not None:
        normalized = status.strip().upper()
        if normalized not in _SETTLEMENT_FETCH_JOB_STATUSES:
            raise _api_error(
                422,
                "SETTLEMENT_FETCH_STATUS_INVALID",
                f"未知作业状态：{status}",
                status=status,
            )
        status = normalized
    async with _session() as session:
        filters: list[Any] = []
        if status is not None:
            filters.append(SettlementFetchJob.status == status)
        count_stmt = select(func.count()).select_from(SettlementFetchJob)
        if filters:
            count_stmt = count_stmt.where(*filters)
        total = (await session.execute(count_stmt)).scalar_one()
        rows = (
            (
                await session.execute(
                    select(SettlementFetchJob)
                    .where(*filters)
                    .order_by(
                        SettlementFetchJob.updated_at.desc(),
                        SettlementFetchJob.id.desc(),
                    )
                    .offset((page - 1) * limit)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
    items: list[dict[str, Any]] = []
    for row in rows:
        item: dict[str, Any] = {}
        for field in _SETTLEMENT_FETCH_JOB_FIELDS:
            value = getattr(row, field)
            if isinstance(value, (date, datetime)):
                value = value.isoformat()
            elif field == "last_error_msg" and isinstance(value, str):
                value = value[:_SETTLEMENT_FETCH_ERROR_MSG_LIMIT]
            item[field] = value
        items.append(item)
    return {
        "jobs": items,
        "total": total,
        "page": page,
        "limit": limit,
        "status": status,
    }


# 详情只返回结算行白名单列；新增敏感列（如未来的原文列）不得进入响应（INV-S2-01）。
_SETTLEMENT_DETAIL_FIELDS: tuple[str, ...] = (
    "id",
    "account_id",
    "date",
    "source",
    "diff_summary",
    "settlement_positions",
    "imported_at",
)


def _settlement_not_found(settlement_id: int) -> HTTPException:
    """详情/导出统一不可见错误（不存在/越权/NULL 行普通用户不区分）。"""
    return _api_error(
        404,
        "SETTLEMENT_NOT_FOUND",
        f"结算单 {settlement_id} 不存在",
        settlement_id=settlement_id,
    )


def _settlement_snapshot_superseded(settlement_id: int) -> HTTPException:
    """同账号同日已有正式单：该自动快照详情/导出 404（INV-S2-10）。"""
    return _api_error(
        404,
        "SETTLEMENT_SNAPSHOT_SUPERSEDED",
        "该自动快照已被同日正式结算单取代",
        settlement_id=settlement_id,
    )


def _settlement_json_value(value: object) -> object:
    """白名单列值 → JSON 标量（Decimal 保精度、datetime ISO）。"""
    if isinstance(value, Decimal):
        return _fmt(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _settlement_stored_positions(value: object) -> list[dict[str, Any]] | None:
    """``settlement_positions`` JSONB → 旧行派生展示用的持仓列表。"""
    if not isinstance(value, list):
        return None
    return [dict(item) for item in value if isinstance(item, dict)]


async def _settlement_snapshot_is_superseded(row: Settlement) -> bool:
    """同账号同日是否存在正式单（与列表隐藏口径一致：source NOT LIKE 'ctp:%'）。

    按 CST 自然日比较，不用时间戳精确相等：兼容历史 UTC 00:00 行与新
    CST 00:00 → UTC 行（INV-S2-10）。
    """
    async with _session() as session:
        formal = (
            await session.execute(
                select(Settlement.id)
                .where(
                    Settlement.account_id.is_not_distinct_from(row.account_id),
                    _cst_day_expr(Settlement.date) == _business_date(row.date),
                    ~Settlement.source.like("ctp:%"),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    return formal is not None


async def _load_visible_settlement(
    settlement_id: int, user: CurrentUser
) -> tuple[Settlement, SettlementDocument | None]:
    """加载单条结算记录并按 owner/admin 鉴权（INV-S2-09/10）。

    普通用户仅本人 owner 账号；admin 任意；``account_id IS NULL`` 历史行仅
    admin 可见。不可见统一 404，不区分“不存在/越权”。快照 superseded 只在
    鉴权通过后判定，避免向他人泄露快照状态。
    """
    async with _session() as session:
        row = await session.get(Settlement, settlement_id)
        if row is None:
            raise _settlement_not_found(settlement_id)
        document = (
            await session.execute(
                select(SettlementDocument).where(
                    SettlementDocument.settlement_id == row.id
                )
            )
        ).scalar_one_or_none()
    if not _is_admin(user):
        owned = await _owned_account_ids(user)
        if (
            row.account_id is None
            or owned is None
            or int(row.account_id) not in owned
        ):
            raise _settlement_not_found(settlement_id)
    if str(row.source).startswith("ctp:") and await _settlement_snapshot_is_superseded(row):
        raise _settlement_snapshot_superseded(settlement_id)
    return row, document


@router.get("/settlements/{settlement_id}")
async def get_settlement_detail(
    settlement_id: int, user: CurrentUser
) -> dict[str, object]:
    """结算单详情（Wave S2-B）：结算行白名单 + 结构化板块 + 导出能力。

    只返回 ``_SETTLEMENT_DETAIL_FIELDS`` 白名单列与 sections/状态字段，
    ``raw_text/raw_format/raw_sha256`` 永不进入响应（INV-S2-01/11）。旧行无
    document → ``legacy_missing``；有 ``settlement_positions`` 时派生持仓并标
    ``derived_from``，其它板块不伪造（INV-S2-03）。
    """
    row, document = await _load_visible_settlement(settlement_id, user)
    sections, sections_status, derived_from = build_detail_sections(
        sections=document.sections if document is not None else None,
        parse_status=document.parse_status if document is not None else None,
        stored_positions=_settlement_stored_positions(row.settlement_positions),
    )
    payload: dict[str, object] = {
        name: _settlement_json_value(getattr(row, name))
        for name in _SETTLEMENT_DETAIL_FIELDS
    }
    payload.update(
        {
            "sections": sections,
            "sections_status": sections_status,
            "parse_warnings": (
                list(document.parse_warnings or []) if document is not None else []
            ),
            "exportable": has_exportable_rows(sections),
            "source_kind": (
                "snapshot" if str(row.source).startswith("ctp:") else "formal"
            ),
            "derived_from": derived_from,
        }
    )
    return payload


def _settlement_csv_day(value: datetime) -> str:
    """CSV 文件名日期：按 Asia/Shanghai 展示，禁止手工 +8（INV-S2-17）。"""
    moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return to_cst(moment).strftime("%Y%m%d")


@router.get("/settlements/{settlement_id}/export.csv")
async def export_settlement_csv(
    settlement_id: int, user: CurrentUser
) -> Response:
    """单文件 CSV 导出（Wave S2-B）：与详情同权限/同可见性。

    固定 17 列中文表头、UTF-8 BOM、CRLF；先完整构建 bytes 再一次性响应，
    构建失败抛 5xx 且不写半截文件（INV-S2-13）。无可导出内容 →
    422 ``SETTLEMENT_EXPORT_EMPTY``。审计只记 id/行数/字节数与操作者，
    **不含任何单元格内容**（INV-S2-15）。
    """
    row, document = await _load_visible_settlement(settlement_id, user)
    sections, _, _ = build_detail_sections(
        sections=document.sections if document is not None else None,
        parse_status=document.parse_status if document is not None else None,
        stored_positions=_settlement_stored_positions(row.settlement_positions),
    )
    try:
        payload, rows = build_settlement_csv(sections)
    except SettlementExportEmptyError as exc:
        raise _api_error(
            422,
            "SETTLEMENT_EXPORT_EMPTY",
            "该结算单没有可导出的板块或持仓",
            settlement_id=settlement_id,
        ) from exc
    except Exception:  # noqa: BLE001 - 记录后原样抛出；框架返回 5xx，不返回半截文件
        logger.exception("结算单 %s CSV 构建失败", settlement_id)
        raise
    await record_audit(
        "settlement.export",
        user.username,
        {
            "settlement_id": settlement_id,
            "rows": rows,
            "bytes": len(payload),
            "actor": user.username,
        },
    )
    day = row.date if isinstance(row.date, datetime) else datetime.now(UTC)
    filename = f"settlement-{settlement_id}-{_settlement_csv_day(day)}.csv"
    return Response(
        content=payload,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


_RECONCILE_STATUS_DEFAULTS: dict[str, Any] = {
    "error_class": None,
    "last_sync_at": None,
    "last_success_at": None,
    "retry_count": 0,
    "next_retry_at": None,
    "external_orders": None,
    "external_trades": None,
    "backfill_stats": None,
    # 旧 payload 无 block：由 ok 推导；unknown 保持 None（状态不可知）。
    "block": None,
}


def _parse_reconcile_payload(raw: object) -> dict[str, Any] | None:
    """解析 Redis 对账 JSON；非 dict/非法 JSON 一律 None（按 unknown，不 500）。"""
    if raw is None:
        return None
    if isinstance(raw, bytes):
        try:
            raw = raw.decode()
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _reconcile_status_from_payload(payload: object) -> dict[str, Any]:
    """补齐新字段默认值；旧 payload（无 error_class 等）原样兼容。

    非 dict（``[]``/``"x"``/``123``/``null``）按 unknown 返回，不抛 500。
    """
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "status": "unknown",
            "checked_at": None,
            "diffs": [],
            **_RECONCILE_STATUS_DEFAULTS,
        }
    status = {
        **_RECONCILE_STATUS_DEFAULTS,
        **payload,
        "status": payload.get("status") or ("ready" if payload.get("ok") else "error"),
    }
    if not isinstance(status.get("block"), bool):
        status["block"] = not bool(status.get("ok"))
    return status


def _degraded_overlay(legacy: dict[str, Any]) -> dict[str, Any]:
    """全局预检 degraded 覆盖账号级聚合：不能被账号旧 ok=true 掩盖。"""
    return {
        "ok": False,
        "status": "degraded",
        "error_class": legacy.get("error_class") or "UNKNOWN",
        "block": True,
        "degraded": True,
        "checked_at": legacy.get("checked_at"),
        "last_sync_at": legacy.get("last_sync_at"),
        "last_success_at": legacy.get("last_success_at"),
        "retry_count": legacy.get("retry_count") or 0,
        "next_retry_at": legacy.get("next_retry_at"),
        "external_orders": legacy.get("external_orders"),
        "external_trades": legacy.get("external_trades"),
        "backfill_stats": legacy.get("backfill_stats"),
        "failures": legacy.get("failures") or [],
    }


def _aggregate_reconcile_fields(known: list[dict[str, Any]]) -> dict[str, Any]:
    """多账号聚合：顶层也带新字段（明细仍在 accounts 内逐账号独立）。"""
    if not known:
        return {**_RECONCILE_STATUS_DEFAULTS, "error_class": None}
    failed = [item for item in known if not item.get("ok")]
    if failed:
        error_class = str(failed[0].get("error_class") or "UNKNOWN")
    elif any(
        str(item.get("error_class") or "") == ReconcileFailureClass.EXTERNAL_BACKFILL
        for item in known
    ):
        error_class = str(ReconcileFailureClass.EXTERNAL_BACKFILL)
    else:
        error_class = str(ReconcileFailureClass.NONE)
    external_orders = [
        int(item["external_orders"])
        for item in known
        if item.get("external_orders") is not None
    ]
    external_trades = [
        int(item["external_trades"])
        for item in known
        if item.get("external_trades") is not None
    ]
    next_retries = [
        str(item["next_retry_at"]) for item in known if item.get("next_retry_at")
    ]
    return {
        "error_class": error_class,
        "last_sync_at": max(
            (str(item.get("last_sync_at") or "") for item in known), default=""
        )
        or None,
        "last_success_at": max(
            (str(item.get("last_success_at") or "") for item in known), default=""
        )
        or None,
        "retry_count": max((int(item.get("retry_count") or 0) for item in known), default=0),
        "next_retry_at": min(next_retries) if next_retries else None,
        "external_orders": sum(external_orders) if external_orders else None,
        "external_trades": sum(external_trades) if external_trades else None,
        "backfill_stats": None,
        "block": any(bool(item.get("block")) for item in known),
    }


@router.get("/reconciliation")
async def reconciliation_status(
    user: CurrentUser,
    account_id: int | None = None,
    owner_id: int | None = None,
    aggregate: bool = False,
) -> dict[str, object]:
    """交易出口最近一次 CTP 对账结果（W2-09：按账号隔离）。

    有 account_id 时只读 ``trade:reconcile:<account_id>``；旧全局键仅当
    账号键不存在时兼容读取并标注 ``legacy=true``，不作为唯一判定来源。
    P2-01：默认只读取当前用户自有账号（管理员），显式 ``owner_id``/``aggregate``
    才扩到他人/全量。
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
                row = await session.get(TradeAccount, account_id)
            if row is None:
                raise HTTPException(
                    status_code=404, detail=f"交易账号 {account_id} 不存在"
                )
            owner_context = int(row.owner_id) if row.owner_id is not None else None
            account_raw = await client.get(f"{legacy_key}:{account_id}")
            legacy_raw = await client.get(legacy_key)
            raw = account_raw if account_raw is not None else legacy_raw
            source = "account" if account_raw is not None else "legacy"
            if raw is None:
                return {
                    "ok": False,
                    "status": "unknown",
                    "checked_at": None,
                    "diffs": [],
                    **_RECONCILE_STATUS_DEFAULTS,
                    "account_id": account_id,
                    "owner_id": owner_context,
                    "scope": "account",
                    "aggregate": False,
                    "source": source,
                }
            legacy_payload = (
                _reconcile_status_from_payload(_parse_reconcile_payload(legacy_raw))
                if legacy_raw is not None
                else None
            )
            payload = _reconcile_status_from_payload(_parse_reconcile_payload(raw))
            # 全局预检 degraded 优先于账号级旧 ok=true：不能掩盖不可用状态。
            if legacy_payload is not None and legacy_payload.get("status") == "degraded":
                payload.update(_degraded_overlay(legacy_payload))
            payload.update(
                {
                    "account_id": account_id,
                    "owner_id": owner_context,
                    "scope": "account",
                    "aggregate": False,
                    "source": source,
                }
            )
            return payload

        scope = await resolve_account_scope(
            user,
            account_id=None,
            owner_id=owner_id,
            aggregate=aggregate,
            db=database,
        )
        if scope["account_ids"] is None:
            async with _session() as session:
                account_ids = list(
                    (
                        await session.execute(
                            select(TradeAccount.id).order_by(TradeAccount.id)
                        )
                    )
                    .scalars()
                    .all()
                )
        else:
            account_ids = list(scope["account_ids"])
        accounts: dict[str, Any] = {}
        for target in account_ids:
            raw = await client.get(f"{legacy_key}:{target}")
            accounts[str(target)] = (
                _reconcile_status_from_payload(_parse_reconcile_payload(raw))
                if raw is not None
                else None
            )
        legacy_raw = await client.get(legacy_key)
        legacy_payload = (
            _reconcile_status_from_payload(_parse_reconcile_payload(legacy_raw))
            if legacy_raw is not None
            else None
        )
        known = [item for item in accounts.values() if item is not None]
        if not known and legacy_raw is None:
            return {
                "ok": False,
                "status": "unknown",
                "checked_at": None,
                "diffs": [],
                **_RECONCILE_STATUS_DEFAULTS,
                "account_id": None,
                "accounts": accounts,
                "owner_id": scope["owner_id"],
                "scope": scope["scope"],
                "aggregate": scope["aggregate"],
                "source": "account",
            }
        result: dict[str, Any] = {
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
            **_aggregate_reconcile_fields(known),
            "owner_id": scope["owner_id"],
            "scope": scope["scope"],
            "aggregate": scope["aggregate"],
            "legacy": legacy_payload,
            "source": "account",
        }
        # P2-13：全局预检 degraded 必须让聚合顶层 ok=false/error_class/block
        # 一致，不能被账号级旧 ok=true 掩盖。
        if legacy_payload is not None and legacy_payload.get("status") == "degraded":
            result.update(_degraded_overlay(legacy_payload))
        return result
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
