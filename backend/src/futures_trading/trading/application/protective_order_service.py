"""平台级保护单服务（M4-G-1：表/状态机/API）。

保护单只减仓；止损与止盈共用同一状态机。执行触发由 trade_gateway 后续接入，
本模块先保证归属、触发价、数量、状态合法。

W12-B（契约 §8.1.6 C07/C08/C09）在此补充：
- 新建/改价前必须确认该账号该合约存在对应方向持仓（柜台快照优先，快照不可用
  fail-closed），并按 tick_size 与持仓均价校验触发价；
- 移动止损已下线（R-08）：新请求 ``trailing_mode != NONE`` 一律 422，
  旧 trailing 行只读、可撤、不迁移；
- OCO 组改价在同一事务内完成，任一腿非 ARMED 即整体回滚；
- 策略维护的保护单（``instance_id`` 非空）禁止人工改价（C08/C09）；策略侧
  只能经 ``update_strategy_protective_order`` 更新本实例自身的 ARMED 单腿。
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic
from typing import Any, TypedDict, cast
from uuid import uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.contract_key import contract_key
from ...common.errors import ValidationError
from ...common.instrument_registry import get_instrument
from ...common.settings import settings
from ...common.types import ZERO
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    ROLL_PLAN_TERMINAL_STATUSES,
    AuditLog,
    Order,
    ProtectiveOrder,
    RiskEvent,
    RollPlan,
    StrategyInstance,
    Trade,
    TradeAccount,
)
from .projections import project_account_trades

logger = logging.getLogger(__name__)

KINDS = ("STOP_LOSS", "TAKE_PROFIT")
STATUSES = ("ARMED", "TRIGGERED", "EXECUTING", "FILLED", "CANCELLED", "REJECTED")
TRAILING_MODES = ("NONE", "TICKS", "PERCENT", "ATR")
ACTIVE_STATUSES = ("ARMED", "TRIGGERED", "EXECUTING")

# 柜台持仓快照 TTL/新鲜度阈值：与 manual_order 的平仓校验保持一致（W2-13）。
BROKER_SNAPSHOT_MAX_AGE_SECONDS = 180.0
BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS = 5.0
# 快照状态（与 lock_guard/manual_order 同义）；ok 之外一律 fail-closed。
SNAPSHOT_OK = "ok"
SNAPSHOT_MISSING = "missing"
SNAPSHOT_UNRELIABLE = "unreliable"
SNAPSHOT_STALE = "stale"

# CTP-E：保护单页只读展示的“最近 P0”事件来源。查询按 risk_events.rule 前缀
# + severity=P0 + detail.protective_id，取每张保护单最近一条（不判断是否恢复，
# 也不改变保护单状态机）。PROTECTIVE_* 前缀覆盖 TD/行情不可用与回退拒绝。
PROTECTIVE_RISK_RULE_PREFIX = "PROTECTIVE"
PROTECTIVE_RISK_SEVERITY = "P0"

# F-10-P1-C：柜台持仓归零统一 sweep（成交后快照 + 60s 周期对账共用）。
# scope = account_id + contract + position_direction；柜台累计持仓为 0 时把该
# scope 下所有 ARMED 保护单置 CANCELLED，只改 DB、不调交易所撤单。
AUDIT_PROTECTIVE_AUTO_CANCEL = "protective.auto_cancel"
AUTO_CANCEL_REASON_BROKER_FLAT_CONFIRMED = "BROKER_FLAT_CONFIRMED"
AUTO_CANCEL_SOURCE_FILL_SNAPSHOT = "FILL_SNAPSHOT"
AUTO_CANCEL_SOURCE_RECONCILE_SNAPSHOT = "RECONCILE_SNAPSHOT"
AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS = "ROLL_IN_PROGRESS"
AUTO_CANCEL_SKIP_ROLL_ROW = "ROLL_ROW"
# B-020：部分平仓后按权威持仓缩量 ARMED 保护单（只缩不增）。
# 审计与 flat sweep 分开，便于追溯是“归零撤销”还是“剩余持仓缩量”。
AUDIT_PROTECTIVE_QUANTITY_SYNC = "protective.quantity.sync"
QUANTITY_SYNC_SKIP_FLAT = "FLAT"
QUANTITY_SYNC_SKIP_OCO_NOT_ARMED = "OCO_GROUP_NOT_ARMED"
QUANTITY_SYNC_SKIP_GROUP_BLOCKED = "GROUP_BLOCKED"
# B-020 P1：新单/滞后快照宽限。刚创建的保护单（created_at）不得被同一轮
# 旧持仓快照缩回；成交扩量（FillWriter 按累计成交量扩大）单独用 Redis 短期
# 标记表达，**不再依赖 updated_at**——trailing/策略高频改价会持续刷新
# updated_at，用它做宽限会导致部分平仓后的保护单长期不缩。
QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE = "NEW_ORDER_GRACE"
QUANTITY_SYNC_DEFERRED_SCOPE_UNAVAILABLE = "SCOPE_QUANTITY_UNAVAILABLE"
QUANTITY_SYNC_DEFERRED_SCOPE_INVALID = "SCOPE_QUANTITY_INVALID"
QUANTITY_SYNC_DEFERRED_INSTANCE_UNAVAILABLE = "INSTANCE_QUANTITY_UNAVAILABLE"
QUANTITY_SYNC_DEFERRED_INSTANCE_INVALID = "INSTANCE_QUANTITY_INVALID"
QUANTITY_SYNC_DEFERRED_GROUP = "GROUP_DEFERRED"
# 数量扩大标记读取失败（Redis 不可用）：该批行全部 deferred，宁可晚缩也不误缩。
QUANTITY_SYNC_DEFERRED_MARKER_UNAVAILABLE = "QUANTITY_MARKER_UNAVAILABLE"
# 同一 scope/原因 60s 内只写一条 RiskEvent，避免高频快照刷屏；写入失败不影响收敛。
PROTECTIVE_QUANTITY_SYNC_RULE = "PROTECTIVE_QUANTITY_SYNC"
PROTECTIVE_QUANTITY_SYNC_THROTTLE_SECONDS = 60.0
PROTECTIVE_QUANTITY_SYNC_SEVERITY = "P2"
# 触发前确认无持仓（trade_gateway._check_protectives）：不再 claim→execute→
# REJECTED，而是把当前 ARMED 行直接 CANCELLED；只动当前行，不写 error。
PROTECTIVE_CANCEL_NO_POSITION_REASON = "NO_POSITION_BEFORE_TRIGGER"
# 柜台持仓归零 sweep 的新单宽限：成交后 CTP 持仓查询可能尚未反映新开仓，
# 此时旧 flat 快照会与 FillWriter 刚创建的保护单并发。刚创建（created_at
# 晚于 now - MIN_AGE）的 ARMED 一律保持，等下一轮成功快照再判断；对所有
# 来源一致，不按 instance_id 区分。
PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS = 30.0
# B-020 P1：成交扩量短期标记。FillWriter 按累计成交量扩大 ARMED 保护单后
# 写 `{prefix}:protective:qty_expanded:<protective_id>`，覆盖“柜台持仓快照
# 尚未反映新成交”的窗口；TTL = 平仓宽限 + 30s 余量。仅数量扩大时写，改价/
# trailing/策略改价不写，避免高频更新把宽限无限续期。
PROTECTIVE_QTY_EXPANDED_MARKER_TTL_SECONDS = PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS + 30.0
# 标记读写不得拖慢成交/保护单主流程：短超时，异常只告警（限频）。
PROTECTIVE_MARKER_REDIS_TIMEOUT_SECONDS = 0.5

# R-08：策略侧更新自身 ARMED 保护单（内部程序入口）。拒绝证据写 risk_events，
# 同一 (instance_id, reason_code, symbol, kind) 60s 内只写一条，避免每根 bar 刷屏；
# 身份不一致是内部不变量破坏，用 P0，其余业务拒绝 P1。
PROTECTIVE_STRATEGY_UPDATE_RULE = "PROTECTIVE_STRATEGY_UPDATE"
PROTECTIVE_STRATEGY_UPDATE_THROTTLE_SECONDS = 60.0
PROTECTIVE_STRATEGY_IDENTITY_MISMATCH = "PROTECTIVE_STRATEGY_IDENTITY_MISMATCH"


class ProtectiveError(Exception):
    """保护单业务错误（带 HTTP 状态码与稳定错误码）。

    路由层映射为 ``{"detail": {"code", "message", "context"}}``（契约 §8.1.1）；
    与 ``KeyError``（404 不存在/越权）和 ``ValidationError``（旧 422 字符串）区分。
    """

    def __init__(
        self, status_code: int, code: str, message: str, **context: Any
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.context = context


def _fmt(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _ensure_not_strategy_managed(
    rows: list[ProtectiveOrder], **context: Any
) -> None:
    """C08/C09：策略维护的保护单（``instance_id`` 非空）不允许人工改价。

    策略维护单的价格由策略代码（成交后 ``upsert_bracket_from_fill`` /
    策略自身重算）推进，人工改价会与策略下一次重算冲突。人工 API 一律
    走本检查；策略内部更新必须走专用函数
    :func:`update_strategy_protective_order`，不存在布尔放行旁路。
    """
    managed = [row for row in rows if row.instance_id]
    if managed:
        raise ProtectiveError(
            409,
            "PROTECTIVE_STRATEGY_MANAGED",
            "该保护单由策略维护，价格由策略自动更新，不接受人工修改",
            instance_ids=sorted({str(row.instance_id) for row in managed}),
            **context,
        )


def _view(
    row: ProtectiveOrder, *, risk: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """保护单响应视图。

    ``risk`` 仅由列表接口批量注入（每张单最近一条 P0 风险事件）；单条操作
    路径不查询，保持 ``None``，不额外增加写路径延迟。只读展示，不参与状态机。
    """
    return {
        "id": row.id,
        "protective_id": row.protective_id,
        "owner_id": row.owner_id,
        "account_id": row.account_id,
        "instance_id": row.instance_id,
        "parent_order_id": row.parent_order_id,
        # 换月迁移标记（设计 §8/§14.4）：新单记录计划与旧保护单，普通单均为 None。
        "roll_plan_id": row.roll_plan_id,
        "roll_source_protective_id": row.roll_source_protective_id,
        "contract": row.contract,
        "symbol": row.symbol,
        "position_direction": row.position_direction,
        "kind": row.kind,
        "trigger_price": _fmt(row.trigger_price),
        "trigger_when": row.trigger_when,
        "quantity": _fmt(row.quantity),
        "trailing_mode": row.trailing_mode,
        "trail_distance": _fmt(row.trail_distance),
        "trail_reference": _fmt(row.trail_reference),
        "oco_group": row.oco_group,
        "status": row.status,
        "created_by": row.created_by,
        "triggered_at": row.triggered_at.isoformat() if row.triggered_at else None,
        # CTP-D：触发成功时的行情来源/报价时间（未触发为 None）。
        "trigger_quote_source": row.trigger_quote_source,
        "trigger_quote_ts": (
            row.trigger_quote_ts.isoformat() if row.trigger_quote_ts else None
        ),
        # CTP-E：最近一条 P0 风险事件（TD/行情不可用等）；无则全为 None。
        "last_risk_rule": risk["rule"] if risk else None,
        "last_risk_severity": risk["severity"] if risk else None,
        "last_risk_detail": risk["detail"] if risk else None,
        "last_risk_at": risk["created_at"] if risk else None,
        "executed_order_id": row.executed_order_id,
        "error": row.error,
        "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(),
    }


def _trigger_when(position_direction: str, kind: str) -> str:
    if position_direction == "LONG":
        return "LTE" if kind == "STOP_LOSS" else "GTE"
    return "GTE" if kind == "STOP_LOSS" else "LTE"


def _validate(
    *,
    position_direction: str,
    kind: str,
    trigger_price: Decimal,
    quantity: Decimal,
    trailing_mode: str,
    trail_distance: Decimal | None,
) -> None:
    if position_direction not in {"LONG", "SHORT"}:
        raise ValidationError("position_direction 必须是 LONG/SHORT")
    if kind not in KINDS:
        raise ValidationError(f"kind 必须是 {KINDS}")
    if trigger_price <= 0:
        raise ValidationError("trigger_price 必须为正")
    if quantity <= 0:
        raise ValidationError("quantity 必须为正")
    if trailing_mode not in TRAILING_MODES:
        raise ValidationError(f"trailing_mode 必须是 {TRAILING_MODES}")
    if trailing_mode != "NONE" and kind != "STOP_LOSS":
        raise ValidationError("移动止损只能用于 STOP_LOSS")
    if trailing_mode == "ATR":
        raise ValidationError("ATR 移动止损暂未实现，请使用 TICKS/PERCENT")
    if trailing_mode != "NONE" and (trail_distance is None or trail_distance <= 0):
        raise ValidationError("启用移动止损时 trail_distance 必须为正")


def _normalize_contract(contract: str) -> str:
    """合约归一化：tq_stream 形如 ``SHFE.rb2701``，柜台/订单只认 ``rb2701``。"""
    value = str(contract).strip()
    return value.split(".")[-1] if "." in value else value


def _tick_size(symbol: str) -> Decimal:
    """品种最小变动价位；注册表缺失时 422（不允许用 1 蒙混过关）。"""
    try:
        instrument = get_instrument(symbol)
    except KeyError as exc:
        raise ProtectiveError(
            422, "INSTRUMENT_UNKNOWN", f"品种 {symbol} 缺少合约元数据，无法校验触发价"
        ) from exc
    return Decimal(str(instrument.tick_size))


def _check_tick_alignment(trigger_price: Decimal, tick_size: Decimal) -> None:
    """触发价必须落在 tick_size 整数倍上（W12-B1-C07，422）。"""
    if tick_size <= 0:
        raise ProtectiveError(422, "INSTRUMENT_UNKNOWN", "tick_size 非法，无法校验触发价")
    ticks = trigger_price / tick_size
    if ticks != ticks.to_integral_value():
        raise ProtectiveError(
            422,
            "PRICE_NOT_ALIGNED_TICK",
            f"触发价 {trigger_price} 未按最小变动价位 {tick_size} 对齐",
            trigger_price=str(trigger_price),
            tick_size=str(tick_size),
        )


def _check_trigger_range(
    *,
    position_direction: str,
    kind: str,
    trigger_price: Decimal,
    avg_price: Decimal,
    tick_size: Decimal,
) -> None:
    """触发价相对持仓均价的边界（W12-B1-C07，422）。

    多头：止损 ≤ 均价−1 tick；止盈 ≥ 均价+1 tick。空头反向。
    边界严格按“1 tick”计算，恰好等于均价 ± 1 tick 视为合法。
    """
    lower = avg_price - tick_size
    upper = avg_price + tick_size
    if position_direction == "LONG":
        invalid = (
            kind == "STOP_LOSS" and trigger_price > lower
        ) or (kind == "TAKE_PROFIT" and trigger_price < upper)
    else:
        invalid = (
            kind == "STOP_LOSS" and trigger_price < upper
        ) or (kind == "TAKE_PROFIT" and trigger_price > lower)
    if invalid:
        relation = "≤ 均价−1tick" if kind == "STOP_LOSS" else "≥ 均价+1tick"
        if position_direction == "SHORT":
            relation = "≥ 均价+1tick" if kind == "STOP_LOSS" else "≤ 均价−1tick"
        raise ProtectiveError(
            422,
            "TRIGGER_PRICE_OUT_OF_RANGE",
            (
                f"{'多头' if position_direction == 'LONG' else '空头'}"
                f"{'止损' if kind == 'STOP_LOSS' else '止盈'}触发价必须{relation}"
                f"（均价 {avg_price}，tick {tick_size}）"
            ),
            trigger_price=str(trigger_price),
            avg_price=str(avg_price),
            tick_size=str(tick_size),
        )


async def _account(session: Any, account_id: int, owner_id: int, is_admin: bool) -> TradeAccount:
    account = cast(TradeAccount | None, await session.get(TradeAccount, account_id))
    if account is None:
        raise KeyError(f"交易账号 {account_id} 不存在")
    if not is_admin and account.owner_id != owner_id:
        raise KeyError(f"交易账号 {account_id} 不存在")
    return account


async def _broker_position_snapshot(
    account_id: int,
) -> tuple[list[dict[str, Any]], str, str]:
    """读取柜台持仓快照并校验可用性（``ok`` 之外一律 fail-closed）。

    返回 ``(positions, state, detail)``。规则与 ``manual_order._broker_positions``
    对齐：快照必须 ok=true、checked_at 新鲜（180s）、账号级对账 ok。
    后台 API 不直连 CTP，避免创建第二个交易会话。
    """
    import redis.asyncio as redis  # noqa: PLC0415 - 仅本函数需要

    client = redis.from_url(settings.redis_url, decode_responses=True)
    try:
        raw = await client.get(
            f"{settings.redis_key_prefix}:trade:broker_positions:{account_id}"
        )
        if not raw:
            return [], SNAPSHOT_MISSING, "没有柜台持仓快照（同步尚未完成或已过期）"
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            return [], SNAPSHOT_UNRELIABLE, "柜台持仓快照损坏"
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return [], SNAPSHOT_UNRELIABLE, "柜台对账未通过或快照不完整"
        try:
            checked_at = datetime.fromisoformat(str(payload.get("checked_at")))
        except (TypeError, ValueError):
            return [], SNAPSHOT_UNRELIABLE, "快照缺少有效 checked_at"
        if checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=UTC)
        age = (datetime.now(UTC) - checked_at).total_seconds()
        if age > BROKER_SNAPSHOT_MAX_AGE_SECONDS:
            return (
                [],
                SNAPSHOT_STALE,
                f"快照已过期 {age:.0f}s（阈值 {BROKER_SNAPSHOT_MAX_AGE_SECONDS:.0f}s）",
            )
        if age < -BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS:
            return [], SNAPSHOT_STALE, "快照时间在未来（时钟异常）"
        reconcile_raw = await client.get(
            f"{settings.redis_key_prefix}:trade:reconcile:{account_id}"
        )
        if not reconcile_raw:
            return [], SNAPSHOT_UNRELIABLE, "最近对账状态不可用"
        try:
            reconcile_payload = json.loads(reconcile_raw)
        except (TypeError, ValueError):
            return [], SNAPSHOT_UNRELIABLE, "最近对账状态损坏"
        if not isinstance(reconcile_payload, dict) or reconcile_payload.get("ok") is not True:
            return [], SNAPSHOT_UNRELIABLE, "柜台对账未通过"
        positions = [
            row for row in (payload.get("positions") or []) if isinstance(row, dict)
        ]
        return positions, SNAPSHOT_OK, ""
    except Exception as exc:  # noqa: BLE001 - Redis 异常同样 fail-closed
        return [], SNAPSHOT_MISSING, f"柜台持仓快照读取失败: {exc}"
    finally:
        await client.aclose()


async def _local_avg_price(
    session: Any, account_id: int, contract: str, direction: str
) -> Decimal | None:
    """本账号该合约该方向的持仓均价（trades 账号级投影；柜台快照无均价字段）。

    账号级投影按（账号, 合约）分组并跨实例合并长短腿：保护单平仓实例与
    开仓策略实例属于同一账户视角，不会被拆成互不相抵的多条腿。取该
    方向唯一腿的 ``avg_price``（``_Leg`` 已按今昨桶结转成本）即可。

    外部终端开仓等本地无成交的场景返回 None，调用方必须 fail-closed，
    不得用当前价/主力价代替持仓均价。

    账号归属与 ``trading._load_trade_dicts`` 同口径：``coalesce(Trade.account_id,
    Order.account_id)``（成交行账号缺失/不一致时按订单账号归属）。
    """
    result = await session.execute(
        select(Trade, Order)
        .join(Order, Trade.order_pk == Order.id)
        .where(func.coalesce(Trade.account_id, Order.account_id) == account_id)
        .order_by(Trade.ts)
    )
    trades = [
        {
            "instance_id": order.instance_id,
            "account_id": (
                trade.account_id if trade.account_id is not None else order.account_id
            ),
            "contract": order.contract,
            "symbol": order.symbol,
            "direction": order.direction,
            "offset": order.offset,
            "quantity": str(trade.quantity),
            "price": str(trade.price),
            "ts": trade.ts.isoformat(),
        }
        for trade, order in result.all()
        if _normalize_contract(str(order.contract)) == contract
    ]
    total_quantity = ZERO
    total_cost = ZERO
    for position in project_account_trades(trades).positions:
        if (
            _normalize_contract(position.contract) != contract
            or position.direction != direction
            or position.avg_price is None
        ):
            continue
        total_quantity += position.quantity
        total_cost += position.quantity * position.avg_price
    if total_quantity <= ZERO:
        return None
    return total_cost / total_quantity


async def _require_position_and_price(
    session: Any,
    *,
    account_id: int,
    contract: str,
    symbol: str,
    position_direction: str,
    kind: str,
    trigger_price: Decimal,
) -> None:
    """C07/C08 共用：持仓存在性（柜台优先）+ tick 对齐 + 相对均价边界。"""
    positions, state, detail = await _broker_position_snapshot(account_id)
    if state != SNAPSHOT_OK:
        raise ProtectiveError(
            404,
            "POSITION_UNAVAILABLE",
            f"柜台持仓快照不可用（{detail}），已拒绝保护单操作；请等待对账恢复后重试",
            account_id=account_id,
            contract=contract,
            state=state,
        )
    wanted = "SHORT" if str(position_direction).upper() == "SHORT" else "LONG"
    matched = [
        row
        for row in positions
        if _normalize_contract(str(row.get("InstrumentID", ""))) == contract
        and ("SHORT" if str(row.get("PosiDirection", "2")) == "3" else "LONG") == wanted
        and Decimal(str(row.get("Position", "0") or "0")) > 0
    ]
    if not matched:
        raise ProtectiveError(
            409,
            "NO_POSITION",
            f"账号 {account_id} 合约 {contract} 没有{wanted}持仓，不能创建/修改保护单",
            account_id=account_id,
            contract=contract,
            position_direction=wanted,
        )
    tick = _tick_size(symbol)
    _check_tick_alignment(trigger_price, tick)
    avg_price = await _local_avg_price(session, account_id, contract, wanted)
    if avg_price is None:
        raise ProtectiveError(
            404,
            "POSITION_AVG_UNAVAILABLE",
            "无法确认持仓均价（本地无该合约成交投影），已拒绝保护单操作",
            account_id=account_id,
            contract=contract,
            position_direction=wanted,
        )
    _check_trigger_range(
        position_direction=wanted,
        kind=kind,
        trigger_price=trigger_price,
        avg_price=avg_price,
        tick_size=tick,
    )


async def create_protective_order(
    *,
    account_id: int,
    contract: str,
    symbol: str,
    position_direction: str,
    kind: str,
    trigger_price: Decimal,
    quantity: Decimal,
    owner_id: int,
    is_admin: bool = False,
    instance_id: str | None = None,
    parent_order_id: str | None = None,
    trailing_mode: str = "NONE",
    trail_distance: Decimal | None = None,
    oco_group: str | None = None,
    created_by: str = "system",
) -> dict[str, Any]:
    contract = _normalize_contract(contract)
    if not contract:
        raise ValidationError("合约不能为空")
    # W12-B：symbol 决定 tick_size 与 SHFE 平今/平昨分支，不能由客户端
    # 任意指定；一律从 contract 推导，客户端传入时仅校验一致。
    derived_symbol = "".join(ch for ch in contract if not ch.isdigit())
    supplied_symbol = str(symbol).strip()
    if supplied_symbol and supplied_symbol != derived_symbol:
        raise ValidationError(
            f"symbol({supplied_symbol}) 与 contract({contract}) 不一致，"
            f"应为 {derived_symbol}"
        )
    symbol = derived_symbol
    # W12-B1-C07：移动止损已下线（R-08/UI 入口已删）。新请求一律拒绝；
    # 旧 trailing 数据仍可读、可撤、不迁移。
    if trailing_mode not in (None, "NONE"):
        raise ProtectiveError(
            422,
            "TRAILING_DEPRECATED",
            "移动止损已下线，请改为手动更新止损价",
            trailing_mode=trailing_mode,
        )
    _validate(
        position_direction=position_direction,
        kind=kind,
        trigger_price=trigger_price,
        quantity=quantity,
        trailing_mode=trailing_mode,
        trail_distance=trail_distance,
    )
    async with database.session() as session:
        account = await _account(session, account_id, owner_id, is_admin)
        await _require_position_and_price(
            session,
            account_id=account_id,
            contract=contract,
            symbol=symbol,
            position_direction=position_direction,
            kind=kind,
            trigger_price=trigger_price,
        )
        if instance_id:
            instance = (
                await session.execute(
                    select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
                )
            ).scalar_one_or_none()
            if instance is None or (not is_admin and instance.owner_id != owner_id):
                raise ValidationError(f"策略实例 {instance_id} 不属于当前用户")
        row = ProtectiveOrder(
            protective_id=f"po-{uuid4().hex[:12]}",
            owner_id=int(account.owner_id or owner_id),
            account_id=account_id,
            instance_id=instance_id,
            parent_order_id=parent_order_id,
            contract=contract,
            symbol=symbol,
            position_direction=position_direction,
            kind=kind,
            trigger_price=trigger_price,
            trigger_when=_trigger_when(position_direction, kind),
            quantity=quantity,
            trailing_mode=trailing_mode,
            trail_distance=trail_distance,
            oco_group=oco_group,
            status="ARMED",
            created_by=created_by,
        )
        session.add(row)
        await session.flush()
        session.add(
            AuditLog(
                action="protective.create",
                actor=created_by,
                detail={"protective_id": row.protective_id, "account_id": account_id, "kind": kind},
            )
        )
        return _view(row)


async def _latest_p0_risks(
    session: Any, rows: list[ProtectiveOrder]
) -> dict[str, dict[str, Any]]:
    """批量取每张保护单最近一条 P0 ``PROTECTIVE_*`` 风险事件（只读）。

    契约：
    - 仅 ``severity='P0'`` 且 ``rule`` 以 ``PROTECTIVE`` 开头；
    - 按 ``detail.protective_id`` 精确匹配，并以 ``detail.account_id`` 与保护单
      ``account_id`` 交叉校验，防跨账号串号；detail 缺 account_id 的历史事件
      仍按 protective_id 归属；
    - 每张单只返回最近一条（``risk_events.id`` 最大），不判断是否已恢复，
      也不改变保护单状态机。
    """
    if not rows:
        return {}
    ids = [row.protective_id for row in rows]
    account_by_id = {row.protective_id: row.account_id for row in rows}
    stmt = (
        select(RiskEvent)
        .where(
            RiskEvent.severity == PROTECTIVE_RISK_SEVERITY,
            RiskEvent.rule.like(f"{PROTECTIVE_RISK_RULE_PREFIX}%"),
            RiskEvent.detail["protective_id"].astext.in_(ids),
        )
        .order_by(RiskEvent.id.desc())
    )
    events = (await session.execute(stmt)).scalars().all()
    result: dict[str, dict[str, Any]] = {}
    for event in events:
        detail = event.detail if isinstance(event.detail, dict) else {}
        protective_id = str(detail.get("protective_id") or "")
        if not protective_id or protective_id in result:
            continue
        expected_account = account_by_id.get(protective_id)
        detail_account = detail.get("account_id")
        if (
            expected_account is not None
            and detail_account is not None
            and str(detail_account) != str(expected_account)
        ):
            continue
        result[protective_id] = {
            "rule": event.rule,
            "severity": event.severity,
            "detail": detail,
            "created_at": event.created_at.isoformat(),
        }
    return result


async def list_protective_orders(
    *,
    owner_id: int,
    is_admin: bool = False,
    account_id: int | None = None,
    status: str | None = None,
    kind: str | None = None,
    oco_group: str | None = None,
    owner_filter: int | None = None,
) -> list[dict[str, Any]]:
    """保护单列表；``owner_filter`` 由路由层传入（管理员默认只看自己）。

    普通用户固定按 ``owner_id`` 隔离；管理员不传 ``owner_filter`` 时为全量
    （服务层保留原语义，列表 API 的默认收窄在路由层决定）。显式
    ``account_id`` 一律校验存在性，普通用户还要求归属自己。

    F-116/F-117（R-26）：``kind``/``oco_group`` 与其它筛选同链路**下推到 SQL**，
    返回过滤后的全量行（路由层切页、``total`` 取该全量长度）。不得先取全表
    再在 Python 内存过滤，否则分页与 total 会失真；非法 kind/空 oco_group
    直接 422，不做静默忽略。
    """
    if kind is not None and kind not in KINDS:
        raise ValidationError(f"kind 必须是 {KINDS}")
    group: str | None = None
    if oco_group is not None:
        group = str(oco_group).strip()
        if not group or len(group) > 64:
            raise ValidationError("oco_group 必须为非空字符串，最多 64 字符")
    async with database.session() as session:
        # R-26：列表稳定排序，避免同秒创建时翻页顺序漂移。
        stmt = select(ProtectiveOrder).order_by(
            ProtectiveOrder.created_at.desc(), ProtectiveOrder.id.desc()
        )
        if not is_admin:
            stmt = stmt.where(ProtectiveOrder.owner_id == owner_id)
        elif owner_filter is not None:
            stmt = stmt.where(ProtectiveOrder.owner_id == owner_filter)
        if account_id is not None:
            await _account(session, account_id, owner_id, is_admin)
            stmt = stmt.where(ProtectiveOrder.account_id == account_id)
        if status:
            stmt = stmt.where(ProtectiveOrder.status == status.upper())
        if kind is not None:
            stmt = stmt.where(ProtectiveOrder.kind == kind)
        if group is not None:
            stmt = stmt.where(ProtectiveOrder.oco_group == group)
        rows = list((await session.execute(stmt)).scalars().all())
        risks = await _latest_p0_risks(session, rows)
        return [_view(row, risk=risks.get(row.protective_id)) for row in rows]


async def _get(session: Any, protective_id: int, owner_id: int, is_admin: bool) -> ProtectiveOrder:
    row = cast(ProtectiveOrder | None, await session.get(ProtectiveOrder, protective_id))
    if row is None or (not is_admin and row.owner_id != owner_id):
        raise KeyError(f"保护单 {protective_id} 不存在")
    return row


async def cancel_protective_order(
    protective_id: int, *, owner_id: int, is_admin: bool = False, actor: str = "system"
) -> dict[str, Any]:
    async with database.session() as session:
        row = await _get(session, protective_id, owner_id, is_admin)
        if row.status != "ARMED":
            raise ValidationError(f"保护单状态 {row.status} 不能撤销")
        row.status = "CANCELLED"
        row.updated_at = datetime.now(UTC)
        session.add(
            AuditLog(
                action="protective.cancel",
                actor=actor,
                detail={"protective_id": row.protective_id, "account_id": row.account_id},
            )
        )
        await session.flush()
        return _view(row)


async def update_protective_order(
    protective_id: int,
    *,
    owner_id: int,
    is_admin: bool = False,
    trigger_price: Decimal | None = None,
    quantity: Decimal | None = None,
    trailing_mode: str | None = None,
    trail_distance: Decimal | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    async with database.session() as session:
        row = await _get(session, protective_id, owner_id, is_admin)
        # W12-B1-C08：策略维护单只读（人工 API 锁死）；策略侧改走专用内部函数。
        _ensure_not_strategy_managed(
            [row],
            protective_id=row.protective_id,
        )
        # W12-B1-C08：旧 trailing 行保留可读/可撤，但不再提供编辑能力；
        # 不迁移、不级联修改。
        if row.trailing_mode != "NONE":
            raise ProtectiveError(
                409,
                "TRAILING_LEGACY_READONLY",
                "该保护单使用已下线的移动止损，只可查看或撤销，不能再修改",
                protective_id=row.protective_id,
            )
        if row.status != "ARMED":
            raise ProtectiveError(
                409,
                "PROTECTIVE_NOT_ARMED",
                f"保护单状态 {row.status} 不能修改（仅 ARMED 可编辑）",
                protective_id=row.protective_id,
                status=row.status,
            )
        if trailing_mode not in (None, "NONE") or trail_distance is not None:
            raise ProtectiveError(
                422,
                "TRAILING_DEPRECATED",
                "移动止损已下线，请改为手动更新止损价",
                protective_id=row.protective_id,
            )
        next_price = row.trigger_price if trigger_price is None else trigger_price
        next_qty = row.quantity if quantity is None else quantity
        _validate(
            position_direction=row.position_direction,
            kind=row.kind,
            trigger_price=next_price,
            quantity=next_qty,
            trailing_mode=row.trailing_mode,
            trail_distance=row.trail_distance,
        )
        if trigger_price is not None:
            await _require_position_and_price(
                session,
                account_id=row.account_id,
                contract=_normalize_contract(row.contract),
                symbol=row.symbol or "".join(
                    ch for ch in row.contract if not ch.isdigit()
                ),
                position_direction=row.position_direction,
                kind=row.kind,
                trigger_price=trigger_price,
            )
        row.trigger_price = next_price
        row.quantity = next_qty
        row.trigger_when = _trigger_when(row.position_direction, row.kind)
        row.updated_at = datetime.now(UTC)
        session.add(
            AuditLog(
                action="protective.update",
                actor=actor,
                detail={
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "trigger_price": str(next_price),
                    "quantity": str(next_qty),
                },
            )
        )
        await session.flush()
        return _view(row)


async def update_oco_group(
    oco_group: str,
    *,
    owner_id: int,
    is_admin: bool = False,
    stop_loss_price: Decimal | None = None,
    take_profit_price: Decimal | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    """OCO 组改价（W12-B1-C09）：同一事务更新组内全部 ARMED 腿。

    任一腿由策略维护（``instance_id`` 非空）、任一腿非 ARMED、或组内存在
    旧 trailing 只读腿 → 409，整体回滚（含策略维护锁，不允许“改手工腿、
    跳过策略腿”的部分更新）；组不存在/越权 → 404（不泄露存在性）；
    价格校验同 C07/C08。
    """
    if stop_loss_price is None and take_profit_price is None:
        raise ProtectiveError(
            422, "OCO_NO_CHANGE", "至少提供止损价或止盈价并产生实际变化"
        )
    requested: dict[str, Decimal] = {}
    if stop_loss_price is not None:
        requested["STOP_LOSS"] = stop_loss_price
    if take_profit_price is not None:
        requested["TAKE_PROFIT"] = take_profit_price
    group = str(oco_group).strip()
    if not group:
        # 契约 §8.1.1：本批新增端点统一 {code,message,context} 错误体。
        raise ProtectiveError(404, "OCO_NOT_FOUND", "OCO 组不存在", oco_group="")
    async with database.session() as session:
        rows = list(
            (
                await session.execute(
                    select(ProtectiveOrder)
                    .where(
                        ProtectiveOrder.oco_group == group,
                        ProtectiveOrder.kind.in_(KINDS),
                    )
                    .order_by(ProtectiveOrder.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            raise ProtectiveError(
                404, "OCO_NOT_FOUND", "OCO 组不存在", oco_group=group
            )
        if not is_admin and any(int(row.owner_id) != int(owner_id) for row in rows):
            # 越权与不存在同码，不泄露他人 OCO 组存在性（§8.1.2）。
            raise ProtectiveError(
                404, "OCO_NOT_FOUND", "OCO 组不存在", oco_group=group
            )
        # W12-B1-C09：混合组（任一脚为策略维护）整组拒绝，避免只改手工腿
        # 造成 OCO 两腿价格由不同来源维护；策略侧只允许更新单腿。
        _ensure_not_strategy_managed(
            rows,
            oco_group=group,
        )
        non_armed = [row for row in rows if row.status != "ARMED"]
        if non_armed:
            raise ProtectiveError(
                409,
                "OCO_NOT_EDITABLE",
                "OCO 组内存在已触发/已撤销的腿，整组不可编辑",
                oco_group=group,
                statuses=sorted({row.status for row in non_armed}),
            )
        legacy = [row for row in rows if row.trailing_mode != "NONE"]
        if legacy:
            raise ProtectiveError(
                409,
                "TRAILING_LEGACY_READONLY",
                "OCO 组包含已下线的移动止损腿，只可查看或撤销，不能再修改",
                oco_group=group,
            )
        for kind, price in requested.items():
            if not any(row.kind == kind for row in rows):
                raise ProtectiveError(
                    422,
                    "OCO_LEG_MISSING",
                    f"OCO 组 {group} 没有 {kind} 腿，无法更新该价格",
                    oco_group=group,
                    kind=kind,
                )
            if price <= 0:
                raise ProtectiveError(
                    422, "OCO_NO_CHANGE", "触发价必须为正", oco_group=group, kind=kind
                )
        # 先完成全部校验，再统一写；任何一条失败都整体回滚。
        unchanged = all(
            all(
                row.trigger_price == price
                for row in rows
                if row.kind == kind
            )
            for kind, price in requested.items()
        )
        if unchanged:
            raise ProtectiveError(
                422,
                "OCO_NO_CHANGE",
                "止损价/止盈价与当前值相同，未产生变化",
                oco_group=group,
            )
        for kind, price in requested.items():
            for row in rows:
                if row.kind != kind:
                    continue
                await _require_position_and_price(
                    session,
                    account_id=row.account_id,
                    contract=_normalize_contract(row.contract),
                    symbol=row.symbol or "".join(
                        ch for ch in row.contract if not ch.isdigit()
                    ),
                    position_direction=row.position_direction,
                    kind=row.kind,
                    trigger_price=price,
                )
        updated: list[dict[str, Any]] = []
        now = datetime.now(UTC)
        for kind, price in requested.items():
            for row in rows:
                if row.kind != kind:
                    continue
                row.trigger_price = price
                row.trigger_when = _trigger_when(row.position_direction, row.kind)
                row.updated_at = now
                updated.append(_view(row))
        session.add(
            AuditLog(
                action="protective.oco.update",
                actor=actor,
                detail={
                    "oco_group": group,
                    "protective_ids": [row.protective_id for row in rows],
                    "changes": {kind: str(price) for kind, price in requested.items()},
                },
            )
        )
        await session.flush()
        return {
            "oco_group": group,
            "updated": updated,
            "legs": [_view(row) for row in rows],
        }


def _strategy_update_error(
    status_code: int, code: str, message: str, **context: Any
) -> ProtectiveError:
    return ProtectiveError(status_code, code, message, **context)


async def update_strategy_protective_order(
    *,
    instance_id: str,
    account_id: int,
    contract: str,
    symbol: str,
    kind: str,
    trigger_price: Decimal | None = None,
    quantity: Decimal | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """R-08：策略侧更新**本实例自身**且仍 ARMED 的保护单（内部专用）。

    身份（``instance_id``/``account_id``）与合约由父进程从实例冻结快照注入，
    绝不信任用户代码回传；定位键
    ``(instance_id, account_id, contract, symbol, kind)`` 唯一性只按 **ARMED**
    行判定：同键 0 行 → 404 不泄露他人单；同键有历史终态行但 ARMED 0 行 →
    ``PROTECTIVE_NOT_ARMED``（附带本实例状态）；ARMED 恰 1 行 → 更新；
    ARMED 多行 → 409 不自动选。历史 ``CANCELLED/FILLED`` 行不参与歧义判定。

    只允许改触发价/数量；不可改 kind/方向/合约/OCO 组/归属。数量强制
    ``≤ protective_parent_remaining``，无法可信计算时拒绝数量更新。成功写
    ``protective.update`` 审计（``detail.source="strategy"``、actor=instance_id、
    before/after/changed）；同值更新也写一条 ``changed=false``，但不改行状态。
    """
    instance = str(instance_id or "").strip()
    if not instance:
        raise _strategy_update_error(
            409,
            "PROTECTIVE_STRATEGY_UPDATE_NO_INSTANCE",
            "策略实例标识缺失，拒绝更新保护单",
        )
    if account_id is None:
        raise _strategy_update_error(
            409,
            "PROTECTIVE_STRATEGY_UPDATE_NO_ACCOUNT",
            "策略实例未绑定交易账号，拒绝更新保护单",
        )
    normalized_kind = str(kind or "").strip().upper()
    if normalized_kind not in KINDS:
        raise _strategy_update_error(
            422,
            "PROTECTIVE_KIND_INVALID",
            f"kind 只支持 {KINDS}",
            kind=kind,
        )
    normalized_contract = _normalize_contract(contract)
    normalized_symbol = str(symbol or "").strip()
    if not normalized_contract or not normalized_symbol:
        raise _strategy_update_error(
            409,
            "NO_POSITION",
            "策略实例缺少合约/品种归属，拒绝更新保护单",
            contract=contract,
            symbol=symbol,
        )
    if trigger_price is None and quantity is None:
        raise ValidationError("至少需要 trigger_price 或 quantity")
    if trigger_price is not None:
        trigger_price = Decimal(str(trigger_price))
        if not trigger_price.is_finite() or trigger_price <= 0:
            raise _strategy_update_error(
                422,
                "PROTECTIVE_TRIGGER_PRICE_INVALID",
                "trigger_price 必须为正数",
                protective_kind=normalized_kind,
            )
    if quantity is not None:
        quantity = Decimal(str(quantity))
        if (
            not quantity.is_finite()
            or quantity <= 0
            or quantity != quantity.to_integral_value()
        ):
            raise _strategy_update_error(
                422,
                "PROTECTIVE_QUANTITY_INVALID",
                "quantity 必须为正整数",
                protective_kind=normalized_kind,
            )

    async with database.session() as session:
        # P0：先按同键取全部行（含历史终态）并加行锁；不可在 SQL 里直接筛
        # ARMED 后再判 0/多张——正常多轮开平仓后同键会累积 N 张
        # CANCELLED/FILLED，若按全量行判多张会误报 AMBIGUOUS，R-08 失效。
        all_rows = list(
            (
                await session.execute(
                    select(ProtectiveOrder)
                    .where(
                        ProtectiveOrder.instance_id == instance,
                        ProtectiveOrder.account_id == int(account_id),
                        ProtectiveOrder.contract == normalized_contract,
                        ProtectiveOrder.symbol == normalized_symbol,
                        ProtectiveOrder.kind == normalized_kind,
                    )
                    .order_by(ProtectiveOrder.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if not all_rows:
            raise _strategy_update_error(
                404,
                "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND",
                "未找到本实例可更新的 ARMED 保护单",
                instance_id=instance,
                account_id=account_id,
                contract=normalized_contract,
                symbol=normalized_symbol,
                kind=normalized_kind,
            )
        armed_rows = [row for row in all_rows if row.status == "ARMED"]
        if not armed_rows:
            # 查询已强制 instance+account，同键历史行都是本实例自己的单；
            # 只回传本实例状态，不泄露他人单。
            statuses = sorted({str(row.status) for row in all_rows})
            raise _strategy_update_error(
                409,
                "PROTECTIVE_NOT_ARMED",
                f"本实例保护单状态 {','.join(statuses)} 不能修改（仅 ARMED 可编辑）",
                instance_id=instance,
                account_id=account_id,
                contract=normalized_contract,
                symbol=normalized_symbol,
                kind=normalized_kind,
                status=statuses[0] if len(statuses) == 1 else ",".join(statuses),
                statuses=statuses,
            )
        if len(armed_rows) > 1:
            raise _strategy_update_error(
                409,
                "PROTECTIVE_STRATEGY_UPDATE_AMBIGUOUS",
                "同品种同类型存在多张 ARMED 策略保护单，无法唯一确定更新目标",
                instance_id=instance,
                account_id=account_id,
                contract=normalized_contract,
                symbol=normalized_symbol,
                kind=normalized_kind,
                protective_ids=[row.protective_id for row in armed_rows],
            )
        row = armed_rows[0]
        # 查询条件已强制 instance+account；此处再断言一次，命中说明内部不变量
        # 被破坏（不得静默更新他人单）。
        if int(row.account_id) != int(account_id) or str(row.instance_id or "") != instance:
            raise _strategy_update_error(
                409,
                PROTECTIVE_STRATEGY_IDENTITY_MISMATCH,
                "保护单归属与策略实例不一致，拒绝更新",
                instance_id=instance,
                account_id=account_id,
                protective_id=row.protective_id,
            )
        if row.trailing_mode != "NONE":
            raise _strategy_update_error(
                409,
                "TRAILING_LEGACY_READONLY",
                "该保护单使用已下线的移动止损，只可查看或撤销，不能再修改",
                protective_id=row.protective_id,
            )

        before_price = Decimal(row.trigger_price)
        before_quantity = Decimal(row.quantity)
        next_price = before_price if trigger_price is None else trigger_price
        next_quantity = before_quantity if quantity is None else quantity
        _validate(
            position_direction=row.position_direction,
            kind=row.kind,
            trigger_price=next_price,
            quantity=next_quantity,
            trailing_mode=row.trailing_mode,
            trail_distance=row.trail_distance,
        )
        if trigger_price is not None:
            await _require_position_and_price(
                session,
                account_id=int(row.account_id),
                contract=_normalize_contract(row.contract),
                symbol=row.symbol
                or "".join(ch for ch in row.contract if not ch.isdigit()),
                position_direction=row.position_direction,
                kind=row.kind,
                trigger_price=trigger_price,
            )
        if quantity is not None:
            remaining, remaining_reason = await protective_parent_remaining(
                row.protective_id,
                row.parent_order_id,
                db_session=session,
            )
            if remaining is None:
                raise _strategy_update_error(
                    409,
                    "PROTECTIVE_QUANTITY_UNAVAILABLE",
                    f"无法确认父单剩余可保护量，拒绝数量更新（{remaining_reason}）",
                    protective_id=row.protective_id,
                )
            if quantity > remaining:
                raise _strategy_update_error(
                    409,
                    "PROTECTIVE_QUANTITY_EXCEEDS_REMAINING",
                    f"保护单数量 {quantity} 超过父单剩余可保护量 {remaining}",
                    protective_id=row.protective_id,
                    remaining=str(remaining),
                )

        changed = before_price != next_price or before_quantity != next_quantity
        if changed:
            row.trigger_price = next_price
            row.quantity = next_quantity
            row.trigger_when = _trigger_when(row.position_direction, row.kind)
            row.updated_at = datetime.now(UTC)
        session.add(
            AuditLog(
                action="protective.update",
                actor=instance,
                detail={
                    "source": "strategy",
                    "strategy_instance_id": instance,
                    "protective_id": row.protective_id,
                    "account_id": int(row.account_id),
                    "contract": row.contract,
                    "kind": row.kind,
                    "before_trigger_price": str(before_price),
                    "after_trigger_price": str(next_price),
                    "before_quantity": str(before_quantity),
                    "after_quantity": str(next_quantity),
                    "changed": changed,
                    "reason": str(reason or ""),
                },
            )
        )
        await session.flush()
        result = _view(row)
        result["changed"] = changed
        return result


async def record_strategy_protective_update_rejection(
    *,
    instance_id: str,
    account_id: int | None,
    reason_code: str,
    symbol: str,
    kind: str,
    contract: str | None = None,
    protective_id: str | None = None,
    severity: str = "P1",
) -> None:
    """写策略保护单更新拒绝的 RiskEvent（同原因 60s 节流，失败不拖垮 bar）。

    使用独立会话提交：调用方的保护单事务已回滚，拒绝证据仍必须留下。任何
    写库异常只记录日志，绝不向策略执行链路抛出。
    """
    if not instance_id or not reason_code:
        return
    sid = str(instance_id)
    code = str(reason_code)
    symbol_text = str(symbol or "")
    kind_text = str(kind or "")
    detail = {
        "reason_code": code,
        "symbol": symbol_text,
        "kind": kind_text,
        "account_id": account_id,
        "contract": contract,
        "protective_id": protective_id,
    }
    try:
        async with database.session() as session:
            since = datetime.now(UTC) - timedelta(
                seconds=PROTECTIVE_STRATEGY_UPDATE_THROTTLE_SECONDS
            )
            existing = await session.execute(
                select(RiskEvent.id)
                .where(
                    RiskEvent.rule == PROTECTIVE_STRATEGY_UPDATE_RULE,
                    RiskEvent.instance_id == sid,
                    RiskEvent.created_at >= since,
                    RiskEvent.detail["reason_code"].astext == code,
                    RiskEvent.detail["symbol"].astext == symbol_text,
                    RiskEvent.detail["kind"].astext == kind_text,
                )
                .limit(1)
            )
            if existing.first() is not None:
                return
            session.add(
                RiskEvent(
                    rule=PROTECTIVE_STRATEGY_UPDATE_RULE,
                    severity=severity,
                    instance_id=sid,
                    detail=detail,
                )
            )
    except Exception as exc:  # noqa: BLE001 - 拒绝证据写入失败不得拖垮策略 bar
        logger.warning(
            "策略保护单更新拒绝 RiskEvent 写入失败（instance=%s code=%s）：%s",
            sid,
            code,
            exc,
        )


class _UpsertBracketValues(TypedDict):
    """``_upsert_bracket`` 的关键字参数；避免 ``**dict[str, object]`` 丢失类型。"""

    parent_order_id: str
    account_id: int
    instance_id: str | None
    contract: str
    symbol: str
    direction: str
    quantity: Decimal
    stop_loss_price: Decimal | None
    take_profit_price: Decimal | None
    trailing_mode: str
    trail_distance: Decimal | None
    quantity_by_kind: Mapping[str, Decimal] | None


async def _upsert_bracket(
    session: AsyncSession,
    *,
    parent_order_id: str,
    account_id: int,
    instance_id: str | None,
    contract: str,
    symbol: str,
    direction: str,
    quantity: Decimal,
    stop_loss_price: Decimal | None,
    take_profit_price: Decimal | None,
    trailing_mode: str,
    trail_distance: Decimal | None,
    quantity_by_kind: Mapping[str, Decimal] | None = None,
) -> None:
    account = cast(TradeAccount | None, await session.get(TradeAccount, account_id))
    if account is None or account.owner_id is None:
        return
    if trailing_mode not in TRAILING_MODES:
        trailing_mode = "NONE"
    if trailing_mode != "NONE" and stop_loss_price is None:
        trailing_mode = "NONE"
    oco_group = parent_order_id if stop_loss_price is not None and take_profit_price is not None else None
    for kind, price in (("STOP_LOSS", stop_loss_price), ("TAKE_PROFIT", take_profit_price)):
        if price is None:
            continue
        # P1-2：保护单数量语义 = 剩余保护量。resync 重建时可传入按
        # “父单累计成交量 - 该保护单已平量”算出的分 kind 数量，避免把
        # 部分平仓重武装后的剩余量又覆盖回父单累计成交量。
        kind_quantity = quantity
        if quantity_by_kind is not None:
            kind_quantity = quantity_by_kind.get(kind, quantity)
        if kind_quantity <= 0:
            continue
        existing = (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.parent_order_id == parent_order_id,
                    ProtectiveOrder.kind == kind,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.status == "ARMED":
                # B-020 P1：只有数量扩大（新成交按累计成交量扩保护量）才写
                # 短期标记；改价/trailing 不扩大数量，不写，避免宽限被续期。
                if kind_quantity > Decimal(existing.quantity):
                    await _mark_quantity_expanded(existing.protective_id)
                existing.quantity = kind_quantity
                existing.updated_at = datetime.now(UTC)
            continue
        session.add(
            ProtectiveOrder(
                protective_id=f"po-{uuid4().hex[:12]}",
                owner_id=int(account.owner_id or 0),
                account_id=account_id,
                instance_id=instance_id if instance_id and instance_id != "manual" else None,
                parent_order_id=parent_order_id,
                contract=contract,
                symbol=symbol,
                position_direction=direction,
                kind=kind,
                trigger_price=price,
                trigger_when=_trigger_when(direction, kind),
                quantity=kind_quantity,
                trailing_mode=trailing_mode if kind == "STOP_LOSS" else "NONE",
                trail_distance=trail_distance if kind == "STOP_LOSS" else None,
                oco_group=oco_group,
                status="ARMED",
                created_by="system",
            )
        )


async def upsert_bracket_from_fill(
    *,
    parent_order_id: str,
    account_id: int,
    instance_id: str | None,
    contract: str,
    symbol: str,
    direction: str,
    quantity: Decimal,
    stop_loss_price: Decimal | None,
    take_profit_price: Decimal | None,
    trailing_mode: str = "NONE",
    trail_distance: Decimal | None = None,
    db_session: AsyncSession | None = None,
    quantity_by_kind: Mapping[str, Decimal] | None = None,
) -> None:
    """成交后按父订单创建/更新止损、止盈保护单。

    保护单数量语义是**剩余保护量**：FillWriter 传父单累计成交量（尚无
    保护单/无平仓时等价）；resync 重建时传“父单累计成交量 - 已平量”，
    可通过 ``quantity_by_kind`` 按 kind 分别指定，避免把部分平仓量加回。

    ``db_session`` 传入时复用调用方事务：FillWriter 让成交落库与保护单创建
    原子提交，避免“成交成功但保护单静默丢失”（P1-10）。不传则保持旧行为，
    自开事务（API/其它调用方兼容）。
    """
    if quantity <= 0 or (stop_loss_price is None and take_profit_price is None):
        return
    values: _UpsertBracketValues = {
        "parent_order_id": parent_order_id,
        "account_id": account_id,
        "instance_id": instance_id,
        "contract": contract,
        "symbol": symbol,
        "direction": direction,
        "quantity": quantity,
        "stop_loss_price": stop_loss_price,
        "take_profit_price": take_profit_price,
        "trailing_mode": trailing_mode,
        "trail_distance": trail_distance,
        "quantity_by_kind": quantity_by_kind,
    }
    if db_session is not None:
        await _upsert_bracket(db_session, **values)
        return
    async with database.session() as session:
        await _upsert_bracket(session, **values)


async def advance_trailing_stop(
    protective_id: int, *, last_price: Decimal, tick_size: Decimal
) -> dict[str, Any] | None:
    """按最新价推进移动止损；只允许止损朝有利方向移动。"""
    async with database.session() as session:
        row = cast(ProtectiveOrder | None, await session.get(ProtectiveOrder, protective_id))
        if row is None or row.status != "ARMED" or row.trailing_mode == "NONE":
            return None
        if row.trail_distance is None or row.trail_distance <= 0 or tick_size <= 0:
            return _view(row)
        reference = Decimal(str(row.trail_reference)) if row.trail_reference is not None else last_price
        changed = False
        if row.position_direction == "LONG":
            next_reference = max(reference, last_price)
            distance = (
                row.trail_distance * tick_size
                if row.trailing_mode == "TICKS"
                else next_reference * row.trail_distance / Decimal("100")
            )
            next_stop = next_reference - distance
            if next_stop > row.trigger_price:
                row.trigger_price = next_stop
                changed = True
            if row.trail_reference is None or next_reference != reference:
                row.trail_reference = next_reference
                changed = True
        else:
            next_reference = min(reference, last_price)
            distance = (
                row.trail_distance * tick_size
                if row.trailing_mode == "TICKS"
                else next_reference * row.trail_distance / Decimal("100")
            )
            next_stop = next_reference + distance
            if next_stop < row.trigger_price:
                row.trigger_price = next_stop
                changed = True
            if row.trail_reference is None or next_reference != reference:
                row.trail_reference = next_reference
                changed = True
        if changed:
            row.updated_at = datetime.now(UTC)
            await session.flush()
        return _view(row)


async def list_armed_protective_orders() -> list[ProtectiveOrder]:
    async with database.session() as session:
        return list(
            (
                await session.execute(
                    select(ProtectiveOrder)
                    .where(ProtectiveOrder.status == "ARMED")
                    .order_by(ProtectiveOrder.id)
                )
            ).scalars().all()
        )


async def list_stuck_protective_orders(account_id: int | None = None) -> list[ProtectiveOrder]:
    """列出崩溃后停在 TRIGGERED/EXECUTING 的保护单（P1-4 恢复扫描）。

    进程在抢占 ARMED→TRIGGERED 或置 EXECUTING 后崩溃时，这些单不会被
    ``list_armed_protective_orders`` 选中，必须由 resync 完成/启动时按持仓
    对账恢复，否则保护单永久卡住、剩余仓位裸奔。
    """
    async with database.session() as session:
        stmt = select(ProtectiveOrder).where(
            ProtectiveOrder.status.in_(("TRIGGERED", "EXECUTING"))
        )
        if account_id is not None:
            stmt = stmt.where(ProtectiveOrder.account_id == account_id)
        return list(
            (await session.execute(stmt.order_by(ProtectiveOrder.id))).scalars().all()
        )


async def claim_triggered(
    protective_id: int,
    *,
    actor: str = "trade_gateway",
    quote_source: str | None = None,
    quote_ts: datetime | None = None,
    reduce_only: bool = False,
) -> bool:
    """原子抢占 ARMED→TRIGGERED；返回是否由当前 worker 抢到。

    F-07：自动状态变更必须落 audit_log（触发 + OCO 兄弟撤销），
    与状态写入同一事务，审计失败则整体回滚。

    CTP-D（设计 §8.3）：触发成功同时写 ``trigger_quote_source``/
    ``trigger_quote_ts``（来源证据）；调用方必须在「来源 + TD 健康」都已
    确认后才 claim，禁止先 claim 再等行情。
    """
    if quote_source not in (None, "ctp", "tq_fallback"):
        raise ValidationError(f"非法保护单触发行情来源：{quote_source}")
    async with database.session() as session:
        row = await _get(session, protective_id, 0, True)
        if row.status != "ARMED":
            return False
        row.status = "TRIGGERED"
        row.triggered_at = datetime.now(UTC)
        row.trigger_quote_source = quote_source
        row.trigger_quote_ts = quote_ts
        row.updated_at = datetime.now(UTC)
        cancelled_siblings: list[str] = []
        if row.oco_group:
            siblings = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.oco_group == row.oco_group,
                        ProtectiveOrder.id != row.id,
                        ProtectiveOrder.status == "ARMED",
                    )
                )
            ).scalars().all()
            for sibling in siblings:
                sibling.status = "CANCELLED"
                sibling.updated_at = datetime.now(UTC)
                cancelled_siblings.append(sibling.protective_id)
                session.add(
                    AuditLog(
                        action="protective.oco.cancel",
                        actor=actor,
                        detail={
                            "protective_id": sibling.protective_id,
                            "account_id": sibling.account_id,
                            "oco_group": row.oco_group,
                            "triggered_protective_id": row.protective_id,
                            "before_status": "ARMED",
                            "after_status": "CANCELLED",
                        },
                    )
                )
        session.add(
            AuditLog(
                action="protective.trigger",
                actor=actor,
                detail={
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "oco_group": row.oco_group,
                    "before_status": "ARMED",
                    "after_status": "TRIGGERED",
                    "oco_cancelled": cancelled_siblings,
                    "quote_source": quote_source,
                    "quote_ts": quote_ts.isoformat() if quote_ts is not None else None,
                    "reduce_only": reduce_only,
                },
            )
        )
        await session.flush()
        return True


async def rearm_protective(
    protective_id: int,
    *,
    quantity: Decimal,
    error: str | None = None,
    actor: str = "trade_gateway",
) -> None:
    """部分成交后把剩余量重新武装（保留剩余仓位保护）。

    只在保护单仍处于触发执行链路（TRIGGERED/EXECUTING）时生效；若已被
    其它 worker 置为终态则不覆盖。F-07：实际 rearm 写 audit_log。
    """
    if quantity <= 0:
        return
    async with database.session() as session:
        row = await _get(session, protective_id, 0, True)
        if row.status not in {"TRIGGERED", "EXECUTING"}:
            return
        before = row.status
        row.status = "ARMED"
        row.quantity = quantity
        row.error = error
        # 回 ARMED 后旧的触发行情证据必须清空：否则状态快照会把上一轮
        # tq_fallback/ctp 来源与时间误当成当前触发依据（review P1）。
        row.trigger_quote_source = None
        row.trigger_quote_ts = None
        row.updated_at = datetime.now(UTC)
        session.add(
            AuditLog(
                action="protective.rearm",
                actor=actor,
                detail={
                    "protective_id": row.protective_id,
                    "account_id": row.account_id,
                    "before_status": before,
                    "after_status": "ARMED",
                    "quantity": str(quantity),
                    "error": error,
                },
            )
        )
        await session.flush()


async def mark_triggered_result(
    protective_id: int,
    *,
    status: str,
    order_id: str | None = None,
    error: str | None = None,
    actor: str = "trade_gateway",
) -> None:
    if status not in {"EXECUTING", "FILLED", "REJECTED", "CANCELLED"}:
        raise ValidationError(f"非法保护单结果状态：{status}")
    async with database.session() as session:
        row = await _get(session, protective_id, 0, True)
        before = row.status
        row.status = status
        row.executed_order_id = order_id or row.executed_order_id
        row.error = error
        row.updated_at = datetime.now(UTC)
        # F-07：FILLED/REJECTED/EXECUTING 等自动结果变更写审计；重复写同状态
        # 不重复审计（幂等）。
        if before != status:
            session.add(
                AuditLog(
                    action="protective.result",
                    actor=actor,
                    detail={
                        "protective_id": row.protective_id,
                        "account_id": row.account_id,
                        "before_status": before,
                        "after_status": status,
                        "executed_order_id": row.executed_order_id,
                        "error": error,
                    },
                )
            )
        await session.flush()


async def cancel_armed_protective_without_position(
    protective_id: int,
    *,
    reason: str = PROTECTIVE_CANCEL_NO_POSITION_REASON,
    actor: str = "trade_gateway",
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """触发前确认无持仓：把当前 ARMED 保护单直接取消（幂等、不写 error）。

    只按 ``protective_id`` + ``status='ARMED'`` 条件更新当前行，不按账号/
    合约批量撤销（策略行持仓是实例级的，不能套用账号 flat sweep）；行状态
    已被并发改变时返回 ``None``，不重复审计、不抛错。

    写 ``protective.result`` 审计（``before_status=ARMED``、
    ``after_status=CANCELLED``、``reason=NO_POSITION_BEFORE_TRIGGER``）；
    不写 ``error``（避免前端失败红标）、不调交易所撤单。
    """
    moment = now or datetime.now(UTC)
    async with database.session() as session:
        row = (
            await session.execute(
                update(ProtectiveOrder)
                .where(
                    ProtectiveOrder.id == protective_id,
                    ProtectiveOrder.status == "ARMED",
                )
                .values(status="CANCELLED", updated_at=moment)
                .returning(
                    ProtectiveOrder.protective_id,
                    ProtectiveOrder.account_id,
                    ProtectiveOrder.contract,
                    ProtectiveOrder.position_direction,
                    ProtectiveOrder.instance_id,
                    ProtectiveOrder.symbol,
                    ProtectiveOrder.oco_group,
                    ProtectiveOrder.kind,
                    ProtectiveOrder.quantity,
                    ProtectiveOrder.roll_plan_id,
                )
            )
        ).first()
        if row is None:
            return None
        detail: dict[str, Any] = {
            "protective_id": row.protective_id,
            "account_id": row.account_id,
            "contract": row.contract,
            "position_direction": row.position_direction,
            "instance_id": row.instance_id,
            "symbol": row.symbol,
            "oco_group": row.oco_group,
            "kind": row.kind,
            "quantity": format(Decimal(row.quantity).normalize(), "f"),
            "roll_plan_id": row.roll_plan_id,
            "before_status": "ARMED",
            "after_status": "CANCELLED",
            "reason": reason,
        }
        session.add(
            AuditLog(action="protective.result", actor=actor, detail=detail)
        )
        return detail


async def _closed_quantity(session: Any, protective_id: str) -> Decimal:
    total = (
        await session.execute(
            select(func.coalesce(func.sum(Trade.quantity), 0))
            .select_from(Trade)
            .join(Order, Trade.order_pk == Order.id)
            .where(
                Order.signal_id == f"protective-{protective_id}",
                Order.offset.in_(("CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY")),
            )
        )
    ).scalar_one()
    return Decimal(str(total or 0))


async def _closed_projection_state(
    session: Any, protective_id: str
) -> tuple[Decimal, Decimal]:
    """本保护单平仓成交投影：(trades 汇总, 订单累计成交量汇总)。

    前者是账本权威；后者来自订单回报/快照。若前者小于后者，说明有成交
    未补拉（skipped/歧义），此时不能用“父单成交量 - 已平量”自动 rearm。
    """
    signal_id = f"protective-{protective_id}"
    closed_offsets = ("CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY")
    trade_total = await _closed_quantity(session, protective_id)
    order_total = (
        await session.execute(
            select(func.coalesce(func.sum(Order.filled_quantity), 0)).where(
                Order.signal_id == signal_id,
                Order.offset.in_(closed_offsets),
            )
        )
    ).scalar_one()
    return trade_total, Decimal(str(order_total or 0))


async def protective_closed_quantity(
    protective_id: str, *, db_session: AsyncSession | None = None
) -> Decimal:
    """该保护单触发后已平仓的成交量（按执行器 signal_id 精确归集）。

    同一账户/合约可能有多个批次同时持仓；只有 ``signal_id =
    protective-{protective_id}`` 的成交属于本保护单，不能用账户总持仓或
    其它批次的成交量代替。
    """
    if db_session is not None:
        return await _closed_quantity(db_session, protective_id)
    async with database.session() as session:
        return await _closed_quantity(session, protective_id)


async def protective_parent_remaining(
    protective_id: str,
    parent_order_id: str | None,
    *,
    db_session: AsyncSession | None = None,
) -> tuple[Decimal | None, str | None]:
    """本保护单剩余可保护量 = 父单累计成交量 - 本单已平量。

    返回 ``(remaining, reason)``；``remaining is None`` 表示无法可信计算
    （无父单、父单不存在、成交投影不完整等），调用方不得自动 rearm。
    """

    async def _resolve(session: Any) -> tuple[Decimal | None, str | None]:
        if not parent_order_id:
            return None, "保护单缺少父订单，无法确认本单剩余量"
        parent = (
            await session.execute(
                select(Order).where(Order.order_id == parent_order_id)
            )
        ).scalar_one_or_none()
        if parent is None:
            return None, f"父订单 {parent_order_id} 不存在"
        if parent.offset != "OPEN":
            return None, f"父订单 {parent_order_id} 不是开仓单"
        filled = Decimal(str(parent.filled_quantity or 0))
        if filled <= 0:
            return None, f"父订单 {parent_order_id} 累计成交量为 0"
        projected = (
            await session.execute(
                select(func.coalesce(func.sum(Trade.quantity), 0)).where(
                    Trade.order_pk == parent.id
                )
            )
        ).scalar_one()
        projected = Decimal(str(projected or 0))
        if projected < filled:
            return (
                None,
                f"父订单成交投影不完整（filled={filled} trades={projected}）",
            )
        closed, closed_reported = await _closed_projection_state(
            session, protective_id
        )
        if closed < closed_reported:
            return (
                None,
                f"本单平仓成交投影不完整（trades={closed} 订单累计={closed_reported}）",
            )
        if closed > filled:
            return (
                None,
                f"本单已平量 {closed} 超过父单累计成交量 {filled}",
            )
        return filled - closed, None

    if db_session is not None:
        return await _resolve(db_session)
    async with database.session() as session:
        return await _resolve(session)


async def list_residual_protective_orders(
    protective_id: str, *, db_session: AsyncSession | None = None
) -> list[Order]:
    """本保护单仍处于活动状态的残留订单（PENDING/SUBMITTED/PARTIAL）。"""

    async def _resolve(session: Any) -> list[Order]:
        return list(
            (
                await session.execute(
                    select(Order)
                    .where(
                        Order.signal_id == f"protective-{protective_id}",
                        Order.status.in_(("PENDING", "SUBMITTED", "PARTIAL")),
                    )
                    .order_by(Order.id)
                )
            )
            .scalars()
            .all()
        )

    if db_session is not None:
        return await _resolve(db_session)
    async with database.session() as session:
        return await _resolve(session)


async def protective_order_statuses(
    order_ids: list[str], *, db_session: AsyncSession | None = None
) -> dict[str, str]:
    """批量读取订单投影状态（撤单确认的 DB 回退来源）。"""
    if not order_ids:
        return {}

    async def _resolve(session: Any) -> dict[str, str]:
        rows = (
            await session.execute(
                select(Order.order_id, Order.status).where(
                    Order.order_id.in_(order_ids)
                )
            )
        ).all()
        return {str(order_id): str(status) for order_id, status in rows}

    if db_session is not None:
        return await _resolve(db_session)
    async with database.session() as session:
        return await _resolve(session)


def _normalized_scopes(
    scopes: Iterable[tuple[str, str]] | None,
) -> list[tuple[str, str]] | None:
    """``(contract, direction)`` → ``(contract_key, direction)``；None 表示不过滤。"""
    if scopes is None:
        return None
    return [(contract_key(contract), str(direction)) for contract, direction in scopes]


def _scope_filter(items: list[tuple[str, str]]) -> Any:
    """按已归一化 scope 生成 SQL 过滤条件（与 ``contract_key`` 同语义）。"""
    return or_(
        *[
            and_(
                func.lower(func.trim(ProtectiveOrder.contract)) == contract,
                ProtectiveOrder.position_direction == direction,
            )
            for contract, direction in items
        ]
    )


async def _roll_skip_index(
    session: AsyncSession, account_id: int
) -> tuple[set[str], dict[tuple[str, str], str]]:
    """账号非终态换月计划索引：``(active_plan_ids, {(contract_key, direction): plan_id})``。

    flat sweep 与数量收敛共用同一换月边界，避免两处各写一份而产生偏差。
    """
    active_plan_ids: set[str] = set()
    roll_scopes: dict[tuple[str, str], str] = {}
    plans = (
        await session.execute(
            select(
                RollPlan.plan_id,
                RollPlan.old_contract,
                RollPlan.new_contract,
                RollPlan.direction,
            ).where(
                RollPlan.account_id == account_id,
                RollPlan.status.not_in(ROLL_PLAN_TERMINAL_STATUSES),
            )
        )
    ).all()
    for plan_id, old_contract, new_contract, direction in plans:
        active_plan_ids.add(str(plan_id))
        roll_scopes.setdefault(
            (contract_key(old_contract), str(direction)), str(plan_id)
        )
        roll_scopes.setdefault(
            (contract_key(new_contract), str(direction)), str(plan_id)
        )
    return active_plan_ids, roll_scopes


async def cancel_flat_armed_protectives(
    session: AsyncSession,
    *,
    account_id: int,
    active_scopes: Iterable[tuple[str, str]],
    source: str | None = None,
    now: datetime,
    snapshot_at: datetime | None = None,
    target_scopes: Iterable[tuple[str, str]] | None = None,
    reason: str = AUTO_CANCEL_REASON_BROKER_FLAT_CONFIRMED,
    min_age_seconds: float = PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS,
    skip_all_roll_rows: bool = False,
    write_audit: bool = True,
    audit_extra: Mapping[str, Any] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """柜台持仓归零后统一撤销该账号的 ARMED 保护单（调用方负责提交事务）。

    ``active_scopes`` = **成功**柜台持仓快照里累计数量 > 0 的
    ``(contract, position_direction)``。传入 active 而非 flat，是为了覆盖
    “快照返回空列表”的整账号 flat：列表为空时该账号所有 ARMED 保护单的
    scope 都不在 active 里，全部进入撤销候选。

    匹配条件（缺一不可）：``account_id`` + ``contract``（``contract_key`` 归一）
    + ``position_direction`` + ``status='ARMED'``。

    两个调用方共用本 helper（逻辑/事务/审计同一实现）：

    - 默认参数 = 柜台 flat 统一 sweep（F-10-P1-C）：``reason=BROKER_FLAT_CONFIRMED``、
      ``source`` 非空时审计写 ``source/snapshot_at``、30s 新单宽限、终态换月残留可清理。
    - 人工平仓完成（F-10-P1-A）传 ``target_scopes`` 限定 task scope、
      ``active_scopes=()``、``reason=MANUAL_CLOSE_FLAT``、``min_age_seconds=0``、
      ``skip_all_roll_rows=True``、``write_audit=False``（由 ``_finish`` 统一写
      AuditLog）、``audit_extra={"manual_close_task_id": ...}``、``source=None``
      （保持原审计 detail 精确契约，不新增 source/snapshot_at）。

    - INV-P1-1：禁止品种级/``symbol`` 级/“合约总持仓为 0”判据；异账号、异合约
      （含月份）、异方向、反方向持仓都不得命中；``target_scopes`` 进一步收窄。
    - INV-P1-3：只改 ``status``/``updated_at``，不写 ``error``（前端会按
      ``row.error`` 显示失败红标）、不调交易所撤单。
    - INV-P1-5：scope 命中非终态 ``RollPlan``（old/new 合约）或行
      ``roll_plan_id`` 仍属于非终态计划时跳过，避免换月保护单被撤；计划已
      终态或不存在的残留 ``roll_plan_id`` 不再永久保护，按 flat scope 撤销。
      ``skip_all_roll_rows=True``（人工路径）额外把任何非空 ``roll_plan_id``
      行视为跳过，保持 F-10-P1-A 原有边界。
    - 新单宽限：``created_at > now - min_age_seconds`` 的 ARMED 保持，下一轮
      sweep 再判断——成交后 CTP 持仓查询可能尚未反映新开仓，旧 flat 快照不得
      误撤 FillWriter 刚创建的保护单；``created_at`` 缺失时 fail-closed 不撤。
      人工路径传 ``0`` 保持立即撤销。
    - 覆盖人工、策略、保护单触发、外部终端等一切归零来源：不按
      ``instance_id``/``created_by`` 过滤。
    - 幂等：第二次 sweep 只看到剩余 ARMED 行，0 行时不写任何审计
      （INV-P1-4）；重复调用不会重复写审计。

    返回 ``{"cancelled": [...审计 detail...], "skipped": [...]}``；detail 供
    调用方直接写 ``AuditLog``（``write_audit=False`` 时）或作为任务汇总
    ``protective_auto_cancel_ids`` 来源。
    """
    account_id = int(account_id)
    active_keys = {
        (contract_key(contract), str(direction))
        for contract, direction in active_scopes
    }
    target_items = _normalized_scopes(target_scopes)
    if target_items is not None and not target_items:
        return {"cancelled": [], "skipped": []}
    stmt = select(ProtectiveOrder).where(
        ProtectiveOrder.account_id == account_id,
        ProtectiveOrder.status == "ARMED",
    )
    if target_items is not None:
        stmt = stmt.where(_scope_filter(target_items))
    rows = list(
        (
            await session.execute(
                stmt.order_by(ProtectiveOrder.id).with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return {"cancelled": [], "skipped": []}
    active_plan_ids, roll_scopes = await _roll_skip_index(session, account_id)

    cancelled: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    cutoff = now - timedelta(seconds=min_age_seconds)
    for row in rows:
        scope = (contract_key(row.contract), str(row.position_direction))
        if scope in active_keys:
            continue
        # 新单宽限：旧 flat 快照可能早于新开仓保护单创建；created_at 缺失
        # fail-closed。新单静默保持（下一轮再判断），不计 skipped，避免误报换月。
        if _protective_order_within_new_order_grace(row, cutoff):
            continue
        skip_reason = None
        roll_plan_id = None
        # 非终态计划 scope 优先整体跳过（人工路径保持这一优先级：存在换月计划
        # 时不再逐行报 ROLL_ROW）。终态/不存在计划的残留 roll_plan_id 不再永久
        # 保护；skip_all_roll_rows（人工）仍把任何非空 roll_plan_id 行跳过。
        if scope in roll_scopes:
            skip_reason = AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS
            roll_plan_id = roll_scopes[scope]
        elif row.roll_plan_id is not None and (
            skip_all_roll_rows or str(row.roll_plan_id) in active_plan_ids
        ):
            skip_reason = AUTO_CANCEL_SKIP_ROLL_ROW
            roll_plan_id = str(row.roll_plan_id)
        if skip_reason is not None:
            skip_item: dict[str, Any] = {
                "protective_id": row.protective_id,
                "account_id": account_id,
                "contract": row.contract,
                "position_direction": row.position_direction,
                "reason": skip_reason,
                "roll_plan_id": roll_plan_id,
            }
            if source is not None:
                skip_item["source"] = source
            skipped.append(skip_item)
            continue
        row.status = "CANCELLED"
        row.updated_at = now
        detail: dict[str, Any] = {
            "protective_id": row.protective_id,
            "account_id": account_id,
            "contract": row.contract,
            "position_direction": row.position_direction,
            "instance_id": row.instance_id,
            "symbol": row.symbol,
            "oco_group": row.oco_group,
            "kind": row.kind,
            "quantity": format(Decimal(row.quantity).normalize(), "f"),
            "before_status": "ARMED",
            "after_status": "CANCELLED",
            "reason": reason,
            "roll_plan_id": row.roll_plan_id,
        }
        if source is not None:
            detail["source"] = source
            detail["snapshot_at"] = (
                snapshot_at.isoformat() if snapshot_at is not None else None
            )
        if audit_extra:
            detail.update(audit_extra)
        if write_audit:
            session.add(
                AuditLog(
                    action=AUDIT_PROTECTIVE_AUTO_CANCEL,
                    actor="trade_gateway",
                    detail=detail,
                )
            )
        cancelled.append(detail)
    if cancelled or skipped:
        await session.flush()
    return {"cancelled": cancelled, "skipped": skipped}


@dataclass
class _QuantitySyncLeg:
    """数量收敛的单腿中间态（用于 OCO 组内统一取最小值）。"""

    row: ProtectiveOrder
    candidate: Decimal | None = None
    scope_quantity: Decimal | None = None
    skip: dict[str, Any] | None = None
    deferred: dict[str, Any] | None = None


def _protective_order_within_new_order_grace(
    row: ProtectiveOrder, cutoff: datetime
) -> bool:
    """保护单是否处于新单宽限内（B-020 P1）。

    只认 ``created_at``：``updated_at`` 会被 trailing/策略高频改价持续刷新，
    若据此宽限，部分平仓后的保护单会被永久续期而不缩量。成交扩量改由
    ``_mark_quantity_expanded`` 写短期 Redis 标记单独表达。``created_at``
    缺失 fail-closed 视为在宽限内；naive 时间按 UTC 处理，与
    ``cancel_flat_armed_protectives`` 的 ``created_at`` 判定一致。
    """
    created_at = row.created_at
    if created_at is None:
        return True
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return created_at > cutoff


_MARKER_WARN_LAST: dict[str, float] = {}


def _warn_marker_issue(action: str, exc: object) -> None:
    """标记读写失败告警（进程内限频，避免每个成交/每轮 sweep 刷屏）。"""
    now = monotonic()
    if now - _MARKER_WARN_LAST.get(action, 0.0) < PROTECTIVE_QUANTITY_SYNC_THROTTLE_SECONDS:
        return
    _MARKER_WARN_LAST[action] = now
    logger.warning(
        "保护单数量扩大标记%s失败（%.0fs 内只告警一次）：%s",
        action,
        PROTECTIVE_QUANTITY_SYNC_THROTTLE_SECONDS,
        exc,
    )


def _quantity_expanded_marker_key(protective_id: str) -> str:
    return f"{settings.redis_key_prefix}:protective:qty_expanded:{protective_id}"


def _marker_redis_client() -> Any:
    """成交扩量标记专用短超时 Redis client（调用方负责 ``aclose``）。"""
    import redis.asyncio as redis  # noqa: PLC0415 - 仅标记读写路径需要

    return redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=PROTECTIVE_MARKER_REDIS_TIMEOUT_SECONDS,
        socket_timeout=PROTECTIVE_MARKER_REDIS_TIMEOUT_SECONDS,
    )


async def _mark_quantity_expanded(protective_id: str) -> None:
    """成交扩量后写短期标记；失败只告警，绝不阻断成交/保护单主流程。"""
    client = None
    try:
        client = _marker_redis_client()
        await client.set(
            _quantity_expanded_marker_key(protective_id),
            "1",
            ex=int(PROTECTIVE_QTY_EXPANDED_MARKER_TTL_SECONDS),
        )
    except Exception as exc:  # noqa: BLE001 - 标记失败不得阻断成交落库
        _warn_marker_issue("写入", exc)
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()


async def _read_quantity_expanded_markers(
    protective_ids: Iterable[str],
) -> dict[str, bool] | None:
    """批量读取成交扩量标记（``None`` = Redis 读取失败）。

    缺失 key 视为无标记；读取失败返回 ``None``，调用方必须 fail-closed 跳过
    缩量（不可把“读不到”当成“没扩量”误缩）。
    """
    ids = list(dict.fromkeys(protective_ids))
    if not ids:
        return {}
    client = None
    try:
        client = _marker_redis_client()
        values = await client.mget(
            [_quantity_expanded_marker_key(pid) for pid in ids]
        )
    except Exception as exc:  # noqa: BLE001 - 读取失败由调用方 fail-closed
        _warn_marker_issue("读取", exc)
        return None
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.aclose()
    return {pid: bool(value) for pid, value in zip(ids, values, strict=True)}


def _parse_authoritative_quantity(value: object) -> tuple[Decimal | None, str]:
    """权威持仓量解析：``(quantity, state)``，state ∈ ok/flat/invalid。

    只接受有限数；0 归 flat（由 flat sweep 撤销，缩量 helper 不写 0）；
    负数/小数无法解释为持仓手数，归 invalid 并 fail-closed。
    """
    try:
        quantity = Decimal(str(value))
    except (ArithmeticError, ValueError, TypeError):
        return None, "invalid"
    if not quantity.is_finite():
        return None, "invalid"
    if quantity == ZERO:
        return ZERO, "flat"
    if quantity < ZERO or quantity != quantity.to_integral_value():
        return None, "invalid"
    return quantity, "ok"


def _quantity_text(value: Decimal | None) -> str | None:
    return format(Decimal(value).normalize(), "f") if value is not None else None


async def _note_quantity_sync_deferred(
    session: AsyncSession,
    *,
    account_id: int,
    contract: str,
    position_direction: str,
    instance_id: str | None,
    reason: str,
    source: str | None,
    snapshot_at: datetime | None,
    protective_ids: list[str],
) -> None:
    """写数量收敛 deferred 风险事件（同账号/合约/方向/实例/原因 60s 节流）。

    与 ``record_strategy_protective_update_rejection`` 一样，证据写入失败只告警，
    绝不把调用方（成交落库/对账/保护单触发）拖垮。
    """
    scope_key = contract_key(contract)
    detail = {
        "account_id": account_id,
        "contract": contract,
        "contract_key": scope_key,
        "position_direction": str(position_direction),
        "instance_id": instance_id,
        "reason": reason,
        "source": source,
        "snapshot_at": snapshot_at.isoformat() if snapshot_at is not None else None,
        "protective_ids": protective_ids,
    }
    try:
        since = datetime.now(UTC) - timedelta(
            seconds=PROTECTIVE_QUANTITY_SYNC_THROTTLE_SECONDS
        )
        stmt = select(RiskEvent.id).where(
            RiskEvent.rule == PROTECTIVE_QUANTITY_SYNC_RULE,
            RiskEvent.created_at >= since,
            RiskEvent.detail["account_id"].astext == str(account_id),
            RiskEvent.detail["contract_key"].astext == scope_key,
            RiskEvent.detail["position_direction"].astext == str(position_direction),
            RiskEvent.detail["reason"].astext == reason,
        )
        if instance_id is None:
            stmt = stmt.where(RiskEvent.instance_id.is_(None))
        else:
            stmt = stmt.where(RiskEvent.instance_id == str(instance_id))
        if (await session.execute(stmt.limit(1))).first() is not None:
            return
        session.add(
            RiskEvent(
                rule=PROTECTIVE_QUANTITY_SYNC_RULE,
                severity=PROTECTIVE_QUANTITY_SYNC_SEVERITY,
                instance_id=instance_id,
                detail=detail,
            )
        )
    except Exception as exc:  # noqa: BLE001 - 证据写入失败不得拖垮持仓收敛调用方
        logger.warning(
            "保护单数量收敛 deferred RiskEvent 写入失败（account=%s contract=%s reason=%s）：%s",
            account_id,
            contract,
            reason,
            exc,
        )


async def sync_armed_protective_quantities(
    session: AsyncSession,
    *,
    account_id: int,
    scope_totals: Mapping[tuple[str, str], Decimal],
    instance_totals: Mapping[tuple[str, str, str], Decimal] | None = None,
    resolve_instance_total: Callable[
        [str, str, str], Awaitable[Decimal | None]
    ]
    | None = None,
    source: str | None,
    now: datetime,
    snapshot_at: datetime | None = None,
    skip_all_roll_rows: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """按权威剩余持仓单调缩量 ARMED 保护单（B-020，调用方负责提交事务）。

    ``scope_totals`` = 成功柜台快照解析出的 ``(contract, direction) → 累计持仓``
    （含 0；0 由 flat sweep 撤销，本 helper 跳过）。手工单（``instance_id`` 空）
    用 scope 口径；策略单（``instance_id`` 非空）只认实例持仓：

    - 生产路径提供 ``resolve_instance_total`` 按需解析（异常/None → 该组 deferred）；
    - ``instance_totals`` 仅供测试直接注入策略实例持仓（生产不传）；
    - 两者都缺失 → 策略单 deferred，绝不用账号持仓替代实例持仓（INV-B020-03）。

    行为边界：

    - 只缩不增（``quantity = min(quantity, 持仓)``）；同值不写库、不写审计；
    - 新单宽限：``created_at`` 晚于 ``now - PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS``
      的 ARMED 行跳过（``NEW_ORDER_GRACE``），不写数量/审计/0；``created_at``
      缺失 fail-closed 同样跳过。**不再用 ``updated_at``**（trailing/策略改价会持续刷新它）；
    - 成交扩量标记：``_upsert_bracket``（经 ``upsert_bracket_from_fill``，含
      resync 路径）数量扩大时写 ``{prefix}:protective:qty_expanded:<protective_id>``
      （TTL = 宽限 + 余量），带标记的行按 ``NEW_ORDER_GRACE`` 跳过；标记不存在且
      ``created_at`` 已超宽限 → 可缩。Redis 读取失败 → 本批全部 deferred
      （``QUANTITY_MARKER_UNAVAILABLE``），宁可晚缩也不误缩；读写失败只告警/限频
      风险事件，不阻断调用方；
    - OCO 组存在非 ARMED 腿 → 整组跳过；组内取候选最小值，所有被缩腿同值；
    - 零/负持仓：0 由 flat sweep 处理（本 helper 0 行写入），负数为非法 deferred；
    - 非终态换月计划 scope 或任何 ``roll_plan_id`` 行跳过，与
      ``cancel_flat_armed_protectives`` 同边界；``skip_all_roll_rows`` 仅供测试
      复现人工路径边界（生产 sweep 不传）；
    - 目标行 ``SELECT ... FOR UPDATE``，只写 ``quantity/updated_at``；
    - 快照缺 scope/实例持仓不可得/非法量 → deferred + 限频 ``RiskEvent``，不猜不缩；
    - 实际缩量逐行写 ``AuditLog(action="protective.quantity.sync")``。

    返回 ``{"updated": [...], "skipped": [...], "deferred": [...]}``；所有 detail
    都可供调用方汇总/测试断言，事务内已 flush。
    """
    account_id = int(account_id)
    normalized_scope_totals: dict[tuple[str, str], Decimal] = {
        (contract_key(contract), str(direction)): Decimal(str(quantity))
        for (contract, direction), quantity in scope_totals.items()
    }
    normalized_instance_totals: dict[tuple[str, str, str], Decimal] | None = None
    if instance_totals is not None:
        normalized_instance_totals = {
            (str(instance_id), contract_key(contract), str(direction)): Decimal(
                str(quantity)
            )
            for (instance_id, contract, direction), quantity in instance_totals.items()
        }
    stmt = select(ProtectiveOrder).where(
        ProtectiveOrder.account_id == account_id,
        ProtectiveOrder.status == "ARMED",
    )
    rows = list(
        (
            await session.execute(
                stmt.order_by(ProtectiveOrder.id).with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return {"updated": [], "skipped": [], "deferred": []}

    active_plan_ids, roll_scopes = await _roll_skip_index(session, account_id)
    cutoff = now - timedelta(seconds=PROTECTIVE_FLAT_SWEEP_MIN_AGE_SECONDS)
    # 批量读成交扩量标记；None = Redis 读取失败 → 整批 fail-closed 不缩。
    markers = await _read_quantity_expanded_markers(
        row.protective_id for row in rows
    )
    instance_cache: dict[tuple[str, str, str], object] = {}
    legs: list[_QuantitySyncLeg] = []
    for row in rows:
        scope = (contract_key(row.contract), str(row.position_direction))
        leg = _QuantitySyncLeg(row=row)
        if markers is None:
            leg.deferred = _quantity_sync_row_detail(
                row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                reason=QUANTITY_SYNC_DEFERRED_MARKER_UNAVAILABLE,
            )
            legs.append(leg)
            continue
        if markers.get(row.protective_id):
            # 成交刚扩大了保护量，旧持仓快照可能尚未反映新成交；等标记过期后再缩。
            leg.skip = _quantity_sync_row_detail(
                row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                reason=QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE,
            )
            legs.append(leg)
            continue
        if _protective_order_within_new_order_grace(row, cutoff):
            leg.skip = _quantity_sync_row_detail(
                row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                reason=QUANTITY_SYNC_SKIP_NEW_ORDER_GRACE,
            )
            legs.append(leg)
            continue
        if scope in roll_scopes:
            leg.skip = _quantity_sync_row_detail(
                row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                reason=AUTO_CANCEL_SKIP_ROLL_IN_PROGRESS,
                roll_plan_id=roll_scopes[scope],
            )
            legs.append(leg)
            continue
        if row.roll_plan_id is not None and (
            skip_all_roll_rows or str(row.roll_plan_id) in active_plan_ids
        ):
            leg.skip = _quantity_sync_row_detail(
                row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                reason=AUTO_CANCEL_SKIP_ROLL_ROW,
                roll_plan_id=str(row.roll_plan_id),
            )
            legs.append(leg)
            continue

        if row.instance_id:
            key = (
                str(row.instance_id),
                contract_key(row.contract),
                str(row.position_direction),
            )
            raw_total: object
            if normalized_instance_totals is not None:
                raw_total = normalized_instance_totals.get(key)
            elif resolve_instance_total is not None:
                if key not in instance_cache:
                    try:
                        resolved = await resolve_instance_total(
                            str(row.instance_id),
                            row.contract,
                            str(row.position_direction),
                        )
                    except Exception as exc:  # noqa: BLE001 - 实例口径不可得即 fail-closed
                        logger.warning(
                            "保护单数量收敛实例持仓读取失败（instance=%s contract=%s）：%s",
                            row.instance_id,
                            row.contract,
                            exc,
                        )
                        resolved = None
                    instance_cache[key] = resolved
                raw_total = instance_cache[key]
            else:
                raw_total = None
            if raw_total is None:
                leg.deferred = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_DEFERRED_INSTANCE_UNAVAILABLE,
                )
                legs.append(leg)
                continue
            quantity, state = _parse_authoritative_quantity(raw_total)
            if state == "invalid":
                leg.deferred = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_DEFERRED_INSTANCE_INVALID,
                    scope_quantity=raw_total,
                )
                legs.append(leg)
                continue
            if state == "flat":
                leg.skip = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_SKIP_FLAT,
                    scope_quantity=ZERO,
                )
                legs.append(leg)
                continue
            leg.scope_quantity = quantity
        else:
            raw_total = normalized_scope_totals.get(scope)
            if raw_total is None:
                leg.deferred = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_DEFERRED_SCOPE_UNAVAILABLE,
                )
                legs.append(leg)
                continue
            quantity, state = _parse_authoritative_quantity(raw_total)
            if state == "invalid":
                leg.deferred = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_DEFERRED_SCOPE_INVALID,
                    scope_quantity=raw_total,
                )
                legs.append(leg)
                continue
            if state == "flat":
                leg.skip = _quantity_sync_row_detail(
                    row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_SKIP_FLAT,
                    scope_quantity=ZERO,
                )
                legs.append(leg)
                continue
            leg.scope_quantity = quantity
        leg.candidate = min(Decimal(row.quantity), cast(Decimal, leg.scope_quantity))
        legs.append(leg)

    # OCO 组存在非 ARMED 腿时整组不缩，避免只缩一腿造成组内不一致。
    oco_groups = {
        str(leg.row.oco_group) for leg in legs if leg.row.oco_group
    }
    not_armed_groups: set[str] = set()
    if oco_groups:
        not_armed_rows = (
            (
                await session.execute(
                    select(ProtectiveOrder.oco_group)
                    .where(
                        ProtectiveOrder.account_id == account_id,
                        ProtectiveOrder.status != "ARMED",
                        ProtectiveOrder.oco_group.in_(oco_groups),
                    )
                    .distinct()
                )
            )
            .scalars()
            .all()
        )
        not_armed_groups = {str(group) for group in not_armed_rows if group}

    groups: dict[str, list[_QuantitySyncLeg]] = {}
    for leg in legs:
        group_name = leg.row.oco_group or f"row:{leg.row.id}"
        groups.setdefault(group_name, []).append(leg)

    updated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    risk_keys: set[tuple[str, str, str | None, str]] = set()
    for group_key, members in groups.items():
        blocking_skip = next((leg.skip for leg in members if leg.skip), None)
        if blocking_skip is not None:
            for leg in members:
                item = leg.skip or _quantity_sync_row_detail(
                    leg.row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_SKIP_GROUP_BLOCKED,
                    roll_plan_id=blocking_skip.get("roll_plan_id"),
                )
                skipped.append(item)
            continue
        if group_key in not_armed_groups:
            for leg in members:
                skipped.append(
                    _quantity_sync_row_detail(
                        leg.row,
                        account_id,
                        source=source,
                        snapshot_at=snapshot_at,
                        reason=QUANTITY_SYNC_SKIP_OCO_NOT_ARMED,
                    )
                )
            continue
        blocking_deferred = next(
            (leg.deferred for leg in members if leg.deferred), None
        )
        if blocking_deferred is not None:
            for leg in members:
                item = leg.deferred or _quantity_sync_row_detail(
                    leg.row,
                    account_id,
                    source=source,
                    snapshot_at=snapshot_at,
                    reason=QUANTITY_SYNC_DEFERRED_GROUP,
                )
                deferred.append(item)
                reason = str(item["reason"])
                risk_key = (
                    contract_key(item["contract"]),
                    str(item["position_direction"]),
                    item.get("instance_id"),
                    reason,
                )
                if risk_key in risk_keys:
                    continue
                risk_keys.add(risk_key)
                await _note_quantity_sync_deferred(
                    session,
                    account_id=account_id,
                    contract=str(item["contract"]),
                    position_direction=str(item["position_direction"]),
                    instance_id=item.get("instance_id"),
                    reason=reason,
                    source=source,
                    snapshot_at=snapshot_at,
                    protective_ids=[str(item["protective_id"])],
                )
            continue

        group_candidate = min(
            cast(Decimal, leg.candidate) for leg in members
        )
        for leg in members:
            before = Decimal(leg.row.quantity)
            if group_candidate >= before:
                continue
            leg.row.quantity = group_candidate
            leg.row.updated_at = now
            detail = _quantity_sync_row_detail(
                leg.row,
                account_id,
                source=source,
                snapshot_at=snapshot_at,
                scope_quantity=leg.scope_quantity,
                before_quantity=before,
                after_quantity=group_candidate,
            )
            session.add(
                AuditLog(
                    action=AUDIT_PROTECTIVE_QUANTITY_SYNC,
                    actor="trade_gateway",
                    detail=detail,
                )
            )
            updated.append(detail)
    if updated or skipped or deferred:
        await session.flush()
    return {"updated": updated, "skipped": skipped, "deferred": deferred}


def _quantity_sync_row_detail(
    row: ProtectiveOrder,
    account_id: int,
    *,
    source: str | None,
    snapshot_at: datetime | None,
    reason: str | None = None,
    roll_plan_id: str | None = None,
    scope_quantity: object | None = None,
    before_quantity: Decimal | None = None,
    after_quantity: Decimal | None = None,
) -> dict[str, Any]:
    """数量收敛 / 跳过 / deferred 的统一 detail 形状（审计与返回值共用）。"""
    detail: dict[str, Any] = {
        "protective_id": row.protective_id,
        "account_id": account_id,
        "contract": row.contract,
        "position_direction": row.position_direction,
        "instance_id": row.instance_id,
        "kind": row.kind,
        "oco_group": row.oco_group,
        "before_quantity": _quantity_text(before_quantity),
        "after_quantity": _quantity_text(after_quantity),
        "scope_quantity": (
            _quantity_text(
                Decimal(str(scope_quantity))
            )
            if scope_quantity is not None
            else None
        ),
        "source": source,
        "snapshot_at": snapshot_at.isoformat() if snapshot_at is not None else None,
        "deferred_reason": None,
    }
    if reason is not None:
        detail["reason"] = reason
        detail["deferred_reason"] = (
            reason
            if reason.startswith(
                ("SCOPE_QUANTITY_", "INSTANCE_QUANTITY_", "QUANTITY_", "GROUP_DEFERRED")
            )
            else None
        )
    if roll_plan_id is not None:
        detail["roll_plan_id"] = roll_plan_id
    return detail


# ---------------------------------------------------------------- 换月迁移（RC-G2）
#
# 以下三个入口是 ``roll_executor`` 的受控内部通道：不经过 API 归属校验，但也
# **不跳过** tick/数量有效性；它们只操作同一计划相关的保护单，且全部写审计。
# 手工/策略保护单的正常 CRUD 仍走上面的公开函数。

MIGRATED_REASON = "ROLL_PROTECTIVE_MIGRATED"


async def cancel_for_roll(
    protective_id: str, *, plan_id: str, reason: str = MIGRATED_REASON
) -> dict[str, Any]:
    """平旧前撤旧保护单（设计 §8）：只允许 ARMED → CANCELLED。

    返回最新视图；TRIGGERED/EXECUTING 原样返回，由执行器延后本轮移仓。
    """
    async with database.session() as session:
        row = (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.protective_id == protective_id
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise KeyError(f"保护单 {protective_id} 不存在")
        if row.status == "ARMED":
            row.status = "CANCELLED"
            row.error = reason
            row.updated_at = datetime.now(UTC)
            session.add(
                AuditLog(
                    action="protective.cancel",
                    actor="roll",
                    detail={
                        "protective_id": protective_id,
                        "account_id": row.account_id,
                        "roll_plan_id": plan_id,
                        "reason": reason,
                    },
                )
            )
            await session.flush()
        return _view(row)


async def restore_for_roll(
    protective_id: str,
    *,
    plan_id: str,
    max_quantity: Decimal | None = None,
) -> dict[str, Any]:
    """保护单重建失败/平旧未清时恢复旧单（CANCELLED → ARMED）。

    ``max_quantity`` 用于按剩余平旧量截断，避免恢复出超过实际持仓的数量。
    """
    async with database.session() as session:
        row = (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.protective_id == protective_id
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise KeyError(f"保护单 {protective_id} 不存在")
        if row.status == "CANCELLED" and str(row.error or "") == MIGRATED_REASON:
            row.status = "ARMED"
            row.error = None
            if max_quantity is not None and max_quantity > ZERO:
                row.quantity = min(Decimal(row.quantity), Decimal(max_quantity))
            row.updated_at = datetime.now(UTC)
            session.add(
                AuditLog(
                    action="protective.rearm",
                    actor="roll",
                    detail={
                        "protective_id": protective_id,
                        "account_id": row.account_id,
                        "roll_plan_id": plan_id,
                        "quantity": str(row.quantity),
                    },
                )
            )
            await session.flush()
        return _view(row)


async def create_roll_protectives(
    *,
    plan_id: str,
    items: list[dict[str, Any]],
    actor: str = "roll",
) -> list[ProtectiveOrder]:
    """按价差迁移结果批量创建新合约保护单（OCO 整组同事务）。

    调用方已用 ``RollPolicy.migrate_trigger_price`` 完成 tick 对齐与相对新均价
    的合法性校验；此处只做最后的最低限度校验（正数/tick 对齐），任一非法
    整批回滚，绝不提交半组 OCO。
    """
    if not items:
        return []
    async with database.session() as session:
        rows: list[ProtectiveOrder] = []
        for item in items:
            trigger_price = Decimal(item["trigger_price"])
            quantity = Decimal(item["quantity"])
            if trigger_price <= ZERO or quantity <= ZERO:
                raise ValidationError("换月保护单价格/数量必须为正")
            _check_tick_alignment(trigger_price, _tick_size(str(item["symbol"])))
            row = ProtectiveOrder(
                protective_id=f"po-{uuid4().hex[:12]}",
                owner_id=int(item["owner_id"]),
                account_id=int(item["account_id"]),
                instance_id=item.get("instance_id"),
                parent_order_id=None,
                contract=str(item["contract"]),
                symbol=str(item["symbol"]),
                position_direction=str(item["position_direction"]),
                kind=str(item["kind"]),
                trigger_price=trigger_price,
                trigger_when=str(item["trigger_when"]),
                quantity=quantity,
                trailing_mode="NONE",
                trail_distance=None,
                oco_group=item.get("oco_group"),
                status="ARMED",
                created_by="roll",
                roll_plan_id=plan_id,
                roll_source_protective_id=item.get("protective_id"),
            )
            session.add(row)
            rows.append(row)
        await session.flush()
        session.add(
            AuditLog(
                action="roll.protective_rebuilt",
                actor=actor,
                detail={
                    "plan_id": plan_id,
                    "account_id": rows[0].account_id if rows else None,
                    "protective_ids": [row.protective_id for row in rows],
                },
            )
        )
        return rows


async def list_roll_protectives(plan_id: str) -> list[ProtectiveOrder]:
    """该计划已创建且仍活动的保护单（重启防重复重建）。"""
    async with database.session() as session:
        rows = (
            await session.execute(
                select(ProtectiveOrder).where(
                    ProtectiveOrder.roll_plan_id == plan_id,
                    ProtectiveOrder.status.in_(ACTIVE_STATUSES),
                )
            )
        ).scalars()
        return list(rows)


__all__ = [
    "ACTIVE_STATUSES",
    "KINDS",
    "ProtectiveError",
    "STATUSES",
    "TRAILING_MODES",
    "cancel_for_roll",
    "cancel_flat_armed_protectives",
    "cancel_protective_order",
    "create_protective_order",
    "create_roll_protectives",
    "advance_trailing_stop",
    "list_roll_protectives",
    "restore_for_roll",
    "update_oco_group",
    "cancel_armed_protective_without_position",
    "claim_triggered",
    "list_armed_protective_orders",
    "list_protective_orders",
    "list_residual_protective_orders",
    "list_stuck_protective_orders",
    "mark_triggered_result",
    "protective_closed_quantity",
    "protective_order_statuses",
    "protective_parent_remaining",
    "rearm_protective",
    "record_strategy_protective_update_rejection",
    "sync_armed_protective_quantities",
    "update_protective_order",
    "update_strategy_protective_order",
    "upsert_bracket_from_fill",
]
