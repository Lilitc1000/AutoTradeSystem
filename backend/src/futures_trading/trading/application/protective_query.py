"""保护单只读查询（G-01-E3-C1）。

账号归属校验、柜台持仓快照 fail-closed、列表/详情/活动与卡死单查询、
订单状态批量回退都集中在此模块；不写库、不改变状态机。所有查询都带
账号维度，快照不可用一律拒绝，不复用更弱的数据源。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...common.errors import ValidationError
from ...common.settings import settings
from ...common.types import ZERO
from ..infrastructure.persistence.database import database
from ..infrastructure.persistence.models import (
    Order,
    ProtectiveOrder,
    RiskEvent,
    Trade,
    TradeAccount,
)
from .projections import project_account_trades
from .protective_models import (
    BROKER_SNAPSHOT_FUTURE_TOLERANCE_SECONDS,
    BROKER_SNAPSHOT_MAX_AGE_SECONDS,
    KINDS,
    PROTECTIVE_RISK_RULE_PREFIX,
    PROTECTIVE_RISK_SEVERITY,
    SNAPSHOT_MISSING,
    SNAPSHOT_OK,
    SNAPSHOT_STALE,
    SNAPSHOT_UNRELIABLE,
    ProtectiveError,
    _check_tick_alignment,
    _check_trigger_range,
    _normalize_contract,
    _tick_size,
    _view,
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
