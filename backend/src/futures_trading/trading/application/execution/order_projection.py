"""订单全生命周期投影：PG orders 的唯一 upsert 入口。

背景（M2）：
- 旧实现只有 FillWriter 在**成交时**才写 orders——挂单/部分成交/撤单/拒单
  在本地完全不可见；
- trade_gateway 的报单提交、OnRtnOrder 过渡回报、撤单、拒单都通过本模块
  upsert（订单投影单一写点）；
- FillWriter 成交后只更新成交量/均价/状态，不覆盖订单描述字段。

双写安全：
- 以 order_id 唯一键 `INSERT ... ON CONFLICT DO UPDATE`，幂等；
- ``orders.quantity`` 是**委托量**：只在插入时使用传入值，更新时永不修改
  （成交/成交累计量不能撑大委托量，P0）；
- filled_quantity 只从 trades 聚合推进，且不超过委托量（DB 约束）；超过时
  记录 P0 风险事件并保持 PARTIAL，让对账能发现超量，不静默掩盖；
- status 按优先级合并（PENDING < SUBMITTED < PARTIAL < CANCELLED/REJECTED
  < FILLED），迟到的过渡回报不会把终态改回中间态；
- instance_id 允许从占位值 ``manual``/空纠正为真实实例（仅当传入的是真实
  实例），真实实例一旦落库不再被覆盖（P1）；
- order_ref/front_id/session_id 只在非空时补齐，重启恢复不丢三件套。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, func, literal, null, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.risk_severity import RiskSeverity

from ....common.order_dto import OrderCommand
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import AuditLog, Order, RiskEvent, Trade

logger = logging.getLogger(__name__)

# F-82：同一 idempotency_key 的第二笔指令必须在下发柜台前被抑制。
DUPLICATE_ORDER_RULE = "DUPLICATE_ORDER_SUPPRESSED"
DUPLICATE_ORDER_AUDIT_ACTION = "order.duplicate"
# F-82：出口占位行的内部标记。尚未下发柜台的占位行以该前缀写入
# reject_reason——对账跳过它们（无 OrderRef 也不得永久阻断账号）；
# 未下发柜台即失败时替换为 idempotency_reservation_failed:<原因> 并置 REJECTED。
RESERVATION_REASON = "idempotency_reservation"
RESERVATION_REJECTED_PREFIX = "idempotency_reservation_failed:"

# 订单创建时提交投影缺失的显式标记（P0）：成交仍落库，但委托量未知，
# 不能让 filled_quantity == quantity 看起来像正常 FILLED。
MISSING_SUBMIT_PROJECTION = "提交投影缺失：委托量未知（成交补记）"
# 柜台成交累计超过本地委托量时的风险事件规则名。
OVERFILL_RULE = "ORDER_OVERFILL"
# orders.signal_id 的数据库长度上限（models.Order.signal_id = String(32)）。
# 写入点统一防御：超长 signal_id 只截断，不允许整行投影 INSERT 失败。
SIGNAL_ID_MAX_LENGTH = 32

# 状态优先级：只允许向“更终态”的方向推进。CANCELLED/REJECTED 可以覆盖
# PARTIAL（部分成交后撤单），但 FILLED 优先级最高（迟到的撤单回报不覆盖全成）。
_STATUS_RANK: dict[str, int] = {
    "PENDING": 0,
    "SUBMITTED": 1,
    "PARTIAL": 2,
    "CANCELLED": 3,
    "REJECTED": 3,
    "FILLED": 4,
}


def _dec(value: object) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return Decimal("0")


def _int_or_none(value: object) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _signal_id(value: object) -> str | None:
    """signal_id 写入前统一限长（P0）。

    人工单曾生成 39 字符 ``manual-<32hex>``，超过 varchar(32)，导致整条
    提交投影 INSERT 失败（三件套/挂单状态全部丢失）。入口侧已修复；这里
    再加一道防御，任何入口传入超长值都不会让订单行丢失。
    """
    if value in (None, ""):
        return None
    text = str(value)
    if len(text) <= SIGNAL_ID_MAX_LENGTH:
        return text
    logger.warning(
        "signal_id 超长（%d > %d），已截断写入订单投影（订单行不丢失）: %s",
        len(text),
        SIGNAL_ID_MAX_LENGTH,
        text,
    )
    return text[:SIGNAL_ID_MAX_LENGTH]


def _status_rank(column: Any) -> Any:
    return case(_STATUS_RANK, value=column, else_=0)


def _broker_time(value: object, *, max_length: int) -> str | None:
    """柜台时间字段 → 原样字符串（P2）。

    ``InsertTime`` 只有 HH:MM:SS 且没有日期，``TradingDay`` 是 YYYYMMDD；
    两者都**不做日期拼接/时区转换**（7x24 交易日可能是虚拟交易日）。
    只去首尾空白并按列长截断，避免脏值让整条订单投影 INSERT 失败。
    """
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) <= max_length:
        return text
    logger.warning("柜台时间字段超长（%d > %d），已截断写入订单投影: %s", len(text), max_length, text)
    return text[:max_length]


def _order_values(record: dict[str, Any]) -> dict[str, Any]:
    """订单记录 → INSERT 值（缺失字段给安全默认值）。"""
    order_id = str(record.get("order_id") or "").strip()
    if not order_id:
        raise ValueError("订单投影缺少 order_id")
    contract = str(record.get("contract") or "")
    symbol = str(record.get("symbol") or "".join(ch for ch in contract if not ch.isdigit()))
    # 委托量只能来自提交投影/委托回报；成交通道不得用累计成交量冒充。
    quantity = _dec(record.get("quantity"))
    if quantity <= 0:
        raise ValueError(f"订单投影数量必须为正: order_id={order_id} quantity={quantity}")
    # DB 约束要求 filled <= quantity；超量由 refresh_order_fill 的 trades 聚合
    # 检测并写 P0 风险事件，插入值本身不得违反约束。
    filled = min(_dec(record.get("filled_quantity")), quantity)
    status = str(record.get("status") or "PENDING").upper()
    if status not in _STATUS_RANK:
        status = "PENDING"
    now = datetime.now(UTC)
    return {
        "order_id": order_id,
        "idempotency_key": str(record.get("idempotency_key") or f"ctp:{order_id}"),
        "account_id": _int_or_none(record.get("account_id")),
        "instance_id": str(record.get("instance_id") or "manual"),
        "signal_id": _signal_id(record.get("signal_id")),
        "contract": contract,
        "symbol": symbol,
        "direction": str(record.get("direction") or "LONG"),
        "offset": str(record.get("offset") or "OPEN"),
        "quantity": quantity,
        "price_type": str(record.get("price_type") or "LIMIT"),
        "limit_price": _dec(record["limit_price"]) if record.get("limit_price") not in (None, "") else None,
        "status": status,
        "filled_quantity": filled,
        "avg_fill_price": (_dec(record["avg_fill_price"]) if record.get("avg_fill_price") not in (None, "") else None),
        "reject_reason": (str(record["reject_reason"]) if record.get("reject_reason") else None),
        "order_ref": (str(record["order_ref"]) if record.get("order_ref") else None),
        "front_id": _int_or_none(record.get("front_id")),
        "session_id": _int_or_none(record.get("session_id")),
        # 保护单参数（P0）：提交时落库，重启/补拉后恢复 _protective。
        "stop_loss_price": (
            _dec(record["stop_loss_price"]) if record.get("stop_loss_price") not in (None, "") else None
        ),
        "take_profit_price": (
            _dec(record["take_profit_price"]) if record.get("take_profit_price") not in (None, "") else None
        ),
        "trailing_mode": (str(record["trailing_mode"]) if record.get("trailing_mode") not in (None, "") else None),
        "trail_distance": (_dec(record["trail_distance"]) if record.get("trail_distance") not in (None, "") else None),
        # 柜台时间原样落库；缺失保持 NULL，不做任何时区/日期推断。
        "broker_insert_time": _broker_time(record.get("broker_insert_time"), max_length=64),
        "broker_trading_day": _broker_time(record.get("broker_trading_day"), max_length=8),
        "created_at": now,
        "updated_at": now,
    }


async def upsert_order(session: AsyncSession, record: dict[str, Any]) -> int:
    """按 order_id 幂等 upsert 订单投影，返回主键。"""
    values = _order_values(record)
    # on_conflict_* 返回 ReturningInsert/Insert 的具体子类，覆盖初始 Insert
    # 类型会让 mypy 报 assignment；与 claim_order_idempotency 一致显式 Any。
    stmt: Any = pg_insert(Order).values(**values)
    excluded = stmt.excluded
    stmt = stmt.on_conflict_do_update(
        index_elements=[Order.order_id],
        set_={
            # 描述性字段只在本地缺失时补齐，不覆盖已落库值
            "account_id": func.coalesce(Order.account_id, excluded.account_id),
            # 区分“占位默认值”和“真实实例”。只允许 manual/空 → 真实
            # 实例的纠正；真实实例（含真实手动单）一旦落库不被覆盖。
            "instance_id": case(
                (
                    and_(
                        Order.instance_id.in_(("manual", "")),
                        excluded.instance_id.notin_(("manual", "")),
                    ),
                    excluded.instance_id,
                ),
                else_=Order.instance_id,
            ),
            "signal_id": func.coalesce(Order.signal_id, excluded.signal_id),
            "contract": func.coalesce(Order.contract, excluded.contract),
            "symbol": func.coalesce(Order.symbol, excluded.symbol),
            "direction": func.coalesce(Order.direction, excluded.direction),
            "offset": func.coalesce(Order.offset, excluded.offset),
            "price_type": func.coalesce(Order.price_type, excluded.price_type),
            "limit_price": func.coalesce(Order.limit_price, excluded.limit_price),
            # 更新已有订单时不得修改 orders.quantity（委托量只来自
            # 首次提交投影/委托回报；成交累计量不能撑大委托量）。成交量受
            # 既有委托量约束；超量由 refresh_order_fill 聚合 trades 后告警。
            "filled_quantity": func.least(
                func.greatest(Order.filled_quantity, excluded.filled_quantity),
                Order.quantity,
            ),
            "avg_fill_price": func.coalesce(excluded.avg_fill_price, Order.avg_fill_price),
            "status": case(
                (_status_rank(excluded.status) >= _status_rank(Order.status), excluded.status),
                else_=Order.status,
            ),
            # 占位标记只属于尚未下发且未进入终态的占位行：订单一旦推进到
            # SUBMITTED/PARTIAL/FILLED/CANCELLED 等非 REJECTED 状态，
            # 旧行或迟到投影里的占位标记都不得继续保留（否则成交/撤单记录
            # 长期携带“idempotency_reservation”噪声，人工误以为仍被预留阻塞）。
            # 真实拒单原因照旧保留：旧值为真实原因或无旧值时按非空优先合并。
            "reject_reason": func.coalesce(
                case(
                    (excluded.reject_reason == RESERVATION_REASON, null()),
                    else_=excluded.reject_reason,
                ),
                case(
                    (
                        and_(
                            excluded.status != "REJECTED",
                            Order.reject_reason == RESERVATION_REASON,
                        ),
                        null(),
                    ),
                    else_=Order.reject_reason,
                ),
            ),
            "order_ref": func.coalesce(excluded.order_ref, Order.order_ref),
            "front_id": func.coalesce(excluded.front_id, Order.front_id),
            "session_id": func.coalesce(excluded.session_id, Order.session_id),
            # 保护单参数只在本地缺失时补齐，不覆盖已落库值（同描述字段）。
            "stop_loss_price": func.coalesce(Order.stop_loss_price, excluded.stop_loss_price),
            "take_profit_price": func.coalesce(Order.take_profit_price, excluded.take_profit_price),
            "trailing_mode": func.coalesce(Order.trailing_mode, excluded.trailing_mode),
            "trail_distance": func.coalesce(Order.trail_distance, excluded.trail_distance),
            # 柜台报单时间/交易日只在本地缺失时补齐，不覆盖已落库原值
            # （成交回报没有 InsertTime，迟到回报也不能把柜台时间改成本地时间）。
            "broker_insert_time": func.coalesce(Order.broker_insert_time, excluded.broker_insert_time),
            "broker_trading_day": func.coalesce(Order.broker_trading_day, excluded.broker_trading_day),
            "updated_at": excluded.updated_at,
        },
    ).returning(Order.id)
    result = await session.execute(stmt)
    return int(result.scalar_one())


async def insert_trade_if_new(
    session: AsyncSession,
    *,
    order_pk: int,
    account_id: int,
    quantity: Decimal,
    price: Decimal,
    commission: Decimal,
    trade_id: str | None,
    trade_date: str | None,
    ts: datetime,
) -> bool:
    """插入成交（account_id + trade_id 幂等）；重复成交返回 False 且不新增行。

    CTP TradeID 只在账户会话内唯一；多账号下必须按 (account_id, trade_id)
    去重，不能再用全局 trade_id 唯一约束（会把 B 的合法成交误判为重复）。
    account_id 是当前契约必填，不再支持 NULL 账号历史行的部分索引去重。
    """
    stmt: Any = pg_insert(Trade).values(
        order_pk=order_pk,
        account_id=account_id,
        quantity=quantity,
        price=price,
        commission=commission,
        trade_id=trade_id,
        trade_date=trade_date,
        ts=ts,
    )
    stmt = stmt.on_conflict_do_nothing(index_elements=[Trade.account_id, Trade.trade_id])
    stmt = stmt.returning(Trade.id)
    inserted = (await session.execute(stmt)).scalar_one_or_none()
    return inserted is not None


async def _record_overfill(session: AsyncSession, order: Order, total: Decimal) -> None:
    """柜台成交累计超过本地委托量：写 P0 风险事件（append-only）。"""
    logger.error(
        "订单超量成交 order_id=%s account=%s 委托量=%s 成交累计=%s（orders.quantity 不修改）",
        order.order_id,
        order.account_id,
        order.quantity,
        total,
    )
    session.add(
        RiskEvent(
            rule=OVERFILL_RULE,
            severity=RiskSeverity.CRITICAL,
            instance_id=order.instance_id,
            detail={
                "order_id": order.order_id,
                "account_id": order.account_id,
                "quantity": str(order.quantity),
                "filled_total": str(total),
                "contract": order.contract,
            },
        )
    )
    await session.flush()


async def refresh_order_fill(session: AsyncSession, order_pk: int, status: str | None = None) -> Decimal:
    """按 trades 聚合重算订单成交量/均价，返回累计量。

    本函数**不修改** ``orders.quantity``（委托量）。成交累计超过
    委托量时写 P0 风险事件并把 filled_quantity 限制在委托量（DB 约束），
    订单保持/推进到 PARTIAL 而非 FILLED，让对账比较能暴露超量差异。
    """
    total, notional = (
        await session.execute(
            select(
                func.coalesce(func.sum(Trade.quantity), 0),
                func.coalesce(func.sum(Trade.quantity * Trade.price), 0),
            ).where(Trade.order_pk == order_pk)
        )
    ).one()
    total = Decimal(str(total))
    avg = (Decimal(str(notional)) / total) if total > 0 else None
    order = (await session.execute(select(Order).where(Order.id == order_pk))).scalar_one_or_none()
    if order is None:
        return total
    quantity = Decimal(str(order.quantity))
    current_filled = Decimal(str(order.filled_quantity))
    overfilled = total > quantity
    effective_filled = min(total, quantity) if overfilled else total
    values: dict[str, Any] = {
        "avg_fill_price": func.coalesce(literal(avg) if avg is not None else None, Order.avg_fill_price),
        "updated_at": datetime.now(UTC),
    }
    if effective_filled > current_filled:
        values["filled_quantity"] = effective_filled
    if overfilled:
        # 超量成交只在累计量增长时写事件，避免每次刷新重复落审计行。
        if total > current_filled:
            await _record_overfill(session, order, total)
        # 不把超量订单推进到 FILLED：保持 PARTIAL（或当前更终态），
        # compare_orders 会按成交量差异报出。
        values["status"] = case(
            (_status_rank(Order.status) < _STATUS_RANK["PARTIAL"], "PARTIAL"),
            else_=Order.status,
        )
    elif status:
        normalized = str(status).upper()
        if normalized in _STATUS_RANK:
            values["status"] = case(
                (literal(_STATUS_RANK[normalized]) >= _status_rank(Order.status), normalized),
                else_=Order.status,
            )
    await session.execute(update(Order).where(Order.id == order_pk).values(**values))
    return total


def command_reservation_record(command: OrderCommand) -> dict[str, Any]:
    """订单占位记录（F-82）：order_id 与 adapters.submit 的公式保持一致。

    供 trade.order 消费循环与 F-10 人工平仓任务执行器共用，避免两套
    占位/幂等公式漂移（任务执行器绕过总线直接执行，必须显式占位）。
    """
    return {
        "order_id": f"{command.instance_id}-{command.idempotency_key}",
        "idempotency_key": command.idempotency_key,
        "account_id": command.account_id,
        "instance_id": command.instance_id,
        "signal_id": command.signal_id,
        "contract": command.contract,
        "symbol": command.symbol,
        "direction": str(command.direction),
        "offset": str(command.offset),
        "quantity": str(command.quantity),
        "price_type": str(command.price_type),
        "limit_price": str(command.limit_price) if command.limit_price is not None else None,
        "status": "PENDING",
        # F-82：占位标记——对账据此跳过“尚未下发柜台、无 OrderRef”的内部行。
        "reject_reason": RESERVATION_REASON,
        "stop_loss_price": (str(command.stop_loss_price) if command.stop_loss_price is not None else None),
        "take_profit_price": (str(command.take_profit_price) if command.take_profit_price is not None else None),
        "trailing_mode": command.trailing_mode,
        "trail_distance": (str(command.trail_distance) if command.trail_distance is not None else None),
    }


async def claim_order_idempotency(record: dict[str, Any]) -> bool:
    """按 ``idempotency_key`` 原子占位订单行（F-82 出口幂等）。

    必须在向柜台下发前调用（INV-82-3/4）：

    - 首次插入成功 → True；后续提交/成交投影按同一 ``order_id`` upsert，
      占位行就是该笔订单的正式账本行；
    - 唯一键冲突（同 key 已有委托）→ False，并写
      ``DUPLICATE_ORDER_SUPPRESSED`` 风险事件 + ``order.duplicate`` 审计；
      不删除已有行，也不下发柜台；
    - DB 不可用/其它异常 → 向上抛，调用方 fail-closed 拒绝报单，绝不
      先下柜台再补记。

    ``record["order_id"]`` 必须与提交侧（``adapters.submit``）一致：
    ``f"{instance_id}-{idempotency_key}"``，否则占位行会被真实订单投影拆成
    两行。
    """
    values = _order_values(record)
    # SQLAlchemy 的 returning() 改写 stmt 类型；显式 Any 避免与既有
    # insert_trade_if_new 同款的 ReturningInsert/Insert 推断冲突。
    stmt: Any = (
        pg_insert(Order)
        .values(**values)
        .on_conflict_do_nothing(index_elements=[Order.idempotency_key])
        .returning(Order.id)
    )
    async with database.session() as session:
        inserted = (await session.execute(stmt)).scalar_one_or_none()
        if inserted is not None:
            return True
        detail = {
            key: str(values[key])
            for key in (
                "order_id",
                "idempotency_key",
                "account_id",
                "instance_id",
                "signal_id",
                "contract",
                "direction",
                "offset",
                "quantity",
            )
            if values.get(key) is not None
        }
        logger.warning(
            "重复报单已抑制：idempotency_key=%s order_id=%s contract=%s",
            values["idempotency_key"],
            values["order_id"],
            values["contract"],
        )
        session.add(
            RiskEvent(
                rule=DUPLICATE_ORDER_RULE,
                severity=RiskSeverity.HIGH,
                instance_id=str(values["instance_id"]) or None,
                detail=detail,
            )
        )
        session.add(
            AuditLog(
                action=DUPLICATE_ORDER_AUDIT_ACTION,
                actor="trade_gateway",
                detail=detail,
            )
        )
        return False


async def reject_order_reservation(order_id: str, reason: str) -> bool:
    """把尚未下发柜台的占位行置 REJECTED（保留行与 idempotency_key）。

    F-82 严重级修复：占位行 status=PENDING 且 order_ref=NULL 会被
    ``compare_orders`` 当成“缺 OrderRef 的活动委托”，导致账号对账永久失败。
    因此只要确认订单未提交到柜台就置终态：

    - 只更新 ``status=PENDING AND order_ref IS NULL AND reject_reason=占位标记``
      的行；已提交（投影已补 order_ref）或状态已推进时返回 False，
      **绝不**把已交柜台的订单误置终态；
    - 不删除行、不释放 ``idempotency_key`` 唯一约束（同 key 重试仍被抑制，
      符合 D-82-4）。
    """
    detail = f"{RESERVATION_REJECTED_PREFIX}{reason}"[:512]
    async with database.session() as session:
        result = await session.execute(
            update(Order)
            .where(
                Order.order_id == order_id,
                Order.status == "PENDING",
                Order.order_ref.is_(None),
                Order.reject_reason == RESERVATION_REASON,
            )
            .values(
                status="REJECTED",
                reject_reason=detail,
                updated_at=datetime.now(UTC),
            )
            .returning(Order.id)
        )
        return result.scalar_one_or_none() is not None


async def persist_order_record(record: dict[str, Any]) -> int:
    """独立事务写入一条订单生命周期记录（trade_gateway 消费者调用）。

    并发/重复投影可能触发唯一键冲突；这里兜底记录并返回 0，
    不让单条冲突打断订单消费者（账本行已存在即视为幂等成功语义）。
    """
    try:
        async with database.session() as session:
            return await upsert_order(session, record)
    except IntegrityError as exc:
        logger.warning(
            "订单投影唯一键冲突，已忽略重复记录: order_id=%s err=%s",
            record.get("order_id"),
            exc,
        )
        return 0


__all__ = [
    "DUPLICATE_ORDER_AUDIT_ACTION",
    "DUPLICATE_ORDER_RULE",
    "MISSING_SUBMIT_PROJECTION",
    "OVERFILL_RULE",
    "RESERVATION_REASON",
    "RESERVATION_REJECTED_PREFIX",
    "claim_order_idempotency",
    "command_reservation_record",
    "insert_trade_if_new",
    "persist_order_record",
    "refresh_order_fill",
    "reject_order_reservation",
    "upsert_order",
]
