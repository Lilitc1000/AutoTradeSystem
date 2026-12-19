"""IR/CODE replay/sandbox 的 intent 与状态事件持久化。

只做 **落库投影**，不接生产 supervisor、不发布交易命令：

- ``persist_intents`` 把 ``LiveIntent`` 快照按 ``intent_key`` 幂等写入
  ``strategy_order_intents``；重复写不新增行，终态不会被活动态覆盖；
- ``persist_events`` 把 ``IrEvent`` 按 ``(instance_id, seq)`` 幂等写入
  ``strategy_state_events``，重复写不重复插行；
- payload 先转 JSON 安全（datetime → ISO、Decimal → str），避免 JSONB 序列化
  失败；不做截断/丢弃。

时序口径（C5）：运行时用 naive 北京本地时间，DB 用 timestamptz。读出统一
``to_local_naive`` 后再返回；写入统一 ``_db_ts``/``_db_required``（naive 按本地
时区解释、aware 转 UTC），防止 asyncpg 把 naive 当 UTC 造成 8 小时漂移。

调用方负责事务提交（``database.session()`` 正常退出即 commit）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.risk_severity import RiskSeverity

from .....common.beijing_time import to_cst
from ....infrastructure.persistence.models import (
    AuditLog,
    RiskEvent,
    StrategyInstance,
    StrategyOrderIntent,
    StrategyPositionOwnership,
    StrategyStateEvent,
    StrategySymbolState,
)
from ..intent import INTENT_ACTIVE_STATUSES
from .strategy_live_runtime import (
    DecidedBar,
    IrEvent,
    LiveIntent,
    LiveRuntimeSnapshot,
    OwnershipView,
    SymbolStateSnapshot,
)

# 活动唯一索引冲突的受控跳过证据（audit + risk 同时写，便于人工定位）。
AUDIT_INTENT_CONFLICT = "strategy.intent_active_conflict"
RISK_INTENT_CONFLICT = "INTENT_ACTIVE_CONFLICT"
ACTIVE_INTENT_INDEX = "uq_strategy_intent_active"

# 发单前 ownership 预检/占位（C5 P0）：同账号+品种只允许一个活动归属。
AUDIT_OWNERSHIP_CONFLICT = "strategy.ownership_conflict"
RISK_OWNERSHIP_CONFLICT = "OWNERSHIP_CONFLICT"
ACTIVE_OWNERSHIP_INDEX = "uq_strategy_ownership_active"
OWNERSHIP_CONFLICT_REASON = "OWNERSHIP_CONFLICT"
RESERVATION_RELEASE_REASON = "RESERVATION_RELEASED"

# 时序口径（C5）：运行时 bar/watermark 一律是 naive 本地时间（AGENTS #1），
# DB 的 timestamptz 读出为 aware。读出必须换回本地 naive 才能参与比较；
# 写入必须把 naive 按本地时区解释后存 UTC——否则 asyncpg 会把 naive 当 UTC，
# 读回再转换会出现 8 小时漂移（2026-11-18 C5 事故）。禁止手写 +8。


def to_local_naive(value: datetime | None) -> datetime | None:
    """DB 读出/外部输入的 aware 时间 → 本地 naive；naive 原样返回。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return to_cst(value).replace(tzinfo=None)


def _db_ts(value: datetime | None) -> datetime | None:
    """运行时 naive 本地时间 → DB timestamptz 写入口径（UTC aware）。

    与 ``strategy_service._normalize_event_ts`` 同一口径：naive 按本地时区
    解释，aware 统一转 UTC；禁止直接写 naive 让驱动按 UTC 猜测。
    """
    if value is None:
        return None
    return to_cst(value).astimezone(UTC)


def _db_required(value: datetime) -> datetime:
    """非空时间列的写入口径（``_db_ts`` 的非空版本，供 SQLAlchemy 赋值）。"""
    return to_cst(value).astimezone(UTC)


async def persist_intents(
    session: AsyncSession,
    intents: Sequence[LiveIntent],
) -> dict[str, Any]:
    """按 ``intent_key`` 幂等落库；返回 ``inserted/updated/skipped/skipped_keys``。

    活动态 → 终态允许更新（EXECUTED/CANCELLED/REJECTED/SUPERSEDED）；
    已是终态的 intent 不被后到的旧快照覆盖（乱序/重放安全）。

    ``skipped`` 是全部未写入条数（幂等重复/终态保护 + 活动冲突）；``skipped_keys``
    只列 **因 ``uq_strategy_intent_active`` 冲突被跳过** 的 ``intent_key``，供调用方
    在发单前剔除，避免“DB 无 intent 行但订单已发出”无法回写成交。

    活动唯一索引 ``(instance_id, symbol, action, COALESCE(account_id,-1))
    WHERE status IN ('PENDING','EXECUTING','UNKNOWN')`` 冲突时受控跳过：
    插入前先查活动行，并用 savepoint 捕获并发竞态产生的 ``IntegrityError``；
    **只对活动唯一索引生效**，其它 ``IntegrityError``（如 intent_id 冲突）照常
    抛出，不掩盖数据错误。冲突只回滚该条插入、写 ``AuditLog`` + ``RiskEvent``，
    不冒泡拖垮实例。调用方仍保持“先落库后发单”。
    """
    inserted = updated = skipped = 0
    skipped_keys: list[str] = []
    for item in intents:
        existing = (
            await session.execute(select(StrategyOrderIntent).where(StrategyOrderIntent.intent_key == item.intent_key))
        ).scalar_one_or_none()
        if existing is None:
            conflict = await _active_intent_conflict(session, item)
            if conflict is not None:
                _record_intent_conflict(session, item, conflict)
                skipped += 1
                skipped_keys.append(item.intent_key)
                continue
            try:
                async with session.begin_nested():
                    session.add(
                        StrategyOrderIntent(
                            intent_id=item.intent_id,
                            intent_key=item.intent_key,
                            instance_id=item.instance_id,
                            account_id=item.account_id,
                            rule_id=item.rule_id,
                            symbol=item.symbol,
                            contract=item.contract,
                            action=item.action,
                            direction=item.direction,
                            quantity_mode=item.quantity_mode,
                            requested_lots=item.requested_lots,
                            order_kind=item.order_kind,
                            limit_price=item.limit_price,
                            ttl_bars=item.ttl_bars,
                            ttl_remaining=item.ttl_remaining,
                            client_order_id=item.client_order_id,
                            cancel_requested_at=_db_ts(item.cancel_requested_at),
                            stop_loss_price=item.stop_loss_price,
                            take_profit_price=item.take_profit_price,
                            signal_bar_close_ts=_db_required(item.signal_bar_close_ts),
                            signal_bar_close=item.signal_bar_close,
                            signal_timeframe=item.signal_timeframe,
                            execution_timeframe=item.execution_timeframe,
                            execution_open_ts=_db_required(item.execution_open_ts),
                            status=item.status,
                            cancel_reason=item.cancel_reason,
                            reason=item.reason,
                            error_code=item.error_code,
                            order_ids=item.order_ids,
                            bar_source=item.bar_source,
                        )
                    )
            except IntegrityError as exc:
                if not _is_active_intent_conflict(exc):
                    # 非活动唯一索引（intent_id/uq 等）是数据错误，必须显式失败，
                    # 不能被“跳过”掩盖成静默丢单。
                    raise
                # 并发/乱序下另一会话已占活动键：savepoint 已回滚，外层事务
                # 仍可用；写证据后跳过本条，绝不把异常抛给 supervisor。
                _record_intent_conflict(session, item, None)
                skipped += 1
                skipped_keys.append(item.intent_key)
                continue
            inserted += 1
            continue
        if existing.status in INTENT_ACTIVE_STATUSES:
            changed = (
                item.status != existing.status
                or item.order_ids != existing.order_ids
                or item.cancel_reason != existing.cancel_reason
                or item.error_code != existing.error_code
                or item.order_kind != existing.order_kind
                or item.limit_price != existing.limit_price
                or item.ttl_bars != existing.ttl_bars
                or item.ttl_remaining != existing.ttl_remaining
                or item.client_order_id != existing.client_order_id
                or _db_ts(item.cancel_requested_at) != existing.cancel_requested_at
            )
            # CTP-C：migration 前的活动行可能没有来源；只允许 NULL → 首次
            # 补写，已有非空 bar_source 不得被迟到源/重复快照改写。
            if existing.bar_source is None and item.bar_source is not None:
                existing.bar_source = item.bar_source
                changed = True
            if changed:
                existing.status = item.status
                existing.cancel_reason = item.cancel_reason
                existing.error_code = item.error_code
                existing.order_ids = item.order_ids
                existing.order_kind = item.order_kind
                existing.limit_price = item.limit_price
                existing.ttl_bars = item.ttl_bars
                existing.ttl_remaining = item.ttl_remaining
                existing.client_order_id = item.client_order_id
                existing.cancel_requested_at = _db_ts(item.cancel_requested_at)
                existing.updated_at = _db_required(datetime.now())
                updated += 1
                continue
            skipped += 1
            continue
        skipped += 1
    return {
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "skipped_keys": skipped_keys,
    }


def _is_active_intent_conflict(error: IntegrityError) -> bool:
    """``IntegrityError`` 是否来自活动唯一索引（其余约束错误不得吞掉）。"""
    orig = getattr(error, "orig", None)
    diag = getattr(orig, "diag", None)
    constraint = getattr(diag, "constraint_name", None)
    if constraint:
        return str(constraint) == ACTIVE_INTENT_INDEX
    # 驱动未暴露 diag 时退回消息文本匹配（psycopg/asyncpg 均含索引名）。
    return ACTIVE_INTENT_INDEX in str(orig or error)


async def _active_intent_conflict(session: AsyncSession, item: LiveIntent) -> StrategyOrderIntent | None:
    """同 (instance,symbol,action,account) 的其它活动 intent（不同 key）。"""
    account_key = item.account_id if item.account_id is not None else -1
    return (
        await session.execute(
            select(StrategyOrderIntent)
            .where(
                StrategyOrderIntent.instance_id == item.instance_id,
                StrategyOrderIntent.symbol == item.symbol,
                StrategyOrderIntent.action == item.action,
                StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                StrategyOrderIntent.intent_key != item.intent_key,
                func.coalesce(StrategyOrderIntent.account_id, -1) == account_key,
            )
            .limit(1)
        )
    ).scalar_one_or_none()


def _record_intent_conflict(
    session: AsyncSession,
    item: LiveIntent,
    conflict: StrategyOrderIntent | None,
) -> None:
    """活动唯一索引冲突的审计/风险证据（与意图同事务提交）。"""
    detail = {
        "intent_key": item.intent_key,
        "intent_id": item.intent_id,
        "instance_id": item.instance_id,
        "symbol": item.symbol,
        "action": item.action,
        "account_id": item.account_id,
        "conflict_intent_key": conflict.intent_key if conflict is not None else None,
        "conflict_status": conflict.status if conflict is not None else None,
        "reason": "ACTIVE_INTENT_CONFLICT_SKIPPED",
    }
    session.add(AuditLog(action=AUDIT_INTENT_CONFLICT, actor="system", detail=detail))
    session.add(
        RiskEvent(
            rule=RISK_INTENT_CONFLICT,
            severity=RiskSeverity.HIGH,
            instance_id=item.instance_id,
            detail=detail,
        )
    )


async def persist_events(
    session: AsyncSession,
    *,
    instance_id: str,
    events: Sequence[IrEvent],
    account_id: int | None = None,
) -> int:
    """按 ``(instance_id, seq)`` 幂等写状态事件；返回新增行数。"""
    if not events:
        return 0
    if not instance_id:
        raise ValueError("persist_events 需要显式 instance_id")
    seqs = [int(event.seq) for event in events]
    existing = set(
        (
            await session.execute(
                select(StrategyStateEvent.seq).where(
                    StrategyStateEvent.instance_id == instance_id,
                    StrategyStateEvent.seq.in_(seqs),
                )
            )
        )
        .scalars()
        .all()
    )
    inserted = 0
    for event in events:
        if int(event.seq) in existing:
            continue
        session.add(
            StrategyStateEvent(
                instance_id=instance_id,
                seq=int(event.seq),
                event_type=event.event_type,
                severity=event.severity,
                ts=_db_required(event.ts),
                bar_close_ts=_db_ts(event.bar_close_ts),
                symbol=event.symbol,
                rule_id=event.rule_id,
                timeframe=event.timeframe,
                account_id=account_id,
                schema_version=1,
                payload=_json_safe(event.payload),
                reason=event.reason,
            )
        )
        inserted += 1
    return inserted


async def persist_symbol_states(
    session: AsyncSession,
    *,
    instance_id: str,
    states: Sequence[SymbolStateSnapshot],
    version: int | None = None,
) -> dict[str, int]:
    """按 ``(instance_id, symbol, rule_id)`` upsert 每规则状态。

    ``last_bars``/``cooldown``/``state`` 都是运行时快照；重启恢复只读这些
    行，不恢复 intent/指标缓存（INV-MIG-03 / INV-EX-02）。

    ``version``（实例事件 seq）是单调版本：DB 行的 ``last_event_seq`` 更高时
    直接跳过（``skipped``），并发/乱序落库的旧快照不得回退新状态。
    """
    inserted = updated = skipped = 0
    for item in states:
        state_payload = dict(item.user_state)
        if item.last_condition is not None:
            state_payload["last_condition"] = item.last_condition
        row = (
            await session.execute(
                select(StrategySymbolState).where(
                    StrategySymbolState.instance_id == instance_id,
                    StrategySymbolState.symbol == item.symbol,
                    StrategySymbolState.rule_id == item.rule_id,
                )
            )
        ).scalar_one_or_none()
        if row is not None and version is not None and version < int(row.last_event_seq or 0):
            skipped += 1
            continue
        if row is None:
            session.add(
                StrategySymbolState(
                    instance_id=instance_id,
                    symbol=item.symbol,
                    rule_id=item.rule_id,
                    machine_state=item.machine_state,
                    phase=item.phase,
                    reason=item.reason,
                    state=_json_safe(state_payload),
                    last_bars=_json_safe(item.last_bars),
                    cooldown=_json_safe(item.cooldown),
                    data_gap=item.data_gap,
                    error_state=item.error_state or "NORMAL",
                    last_event_seq=version or 0,
                )
            )
            inserted += 1
            continue
        row.machine_state = item.machine_state
        row.phase = item.phase
        row.reason = item.reason
        row.state = _json_safe(state_payload)
        row.last_bars = _json_safe(item.last_bars)
        row.cooldown = _json_safe(item.cooldown)
        row.data_gap = item.data_gap
        row.error_state = item.error_state or "NORMAL"
        if version is not None:
            row.last_event_seq = version
        row.updated_at = _db_required(datetime.now())
        updated += 1
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


@dataclass(frozen=True)
class OwnershipReservation:
    """发单前 ownership 占位请求（一个 OPEN intent 一条）。

    ``quantity`` 必须是本次报单数量（与 ``build_order_payload`` 同口径），
    用于占位与后续成交归属对账。
    """

    intent_key: str
    instance_id: str
    account_id: int | None
    symbol: str
    contract: str
    direction: str
    rule_id: str
    quantity: Decimal


async def reserve_open_ownership(
    session: AsyncSession,
    reservations: Sequence[OwnershipReservation],
    *,
    now: datetime | None = None,
) -> set[str]:
    """发单前按 ``(account_id, symbol)`` 原子占位；返回必须阻断的 ``intent_key``。

    C5 P0（2026-11-18 事故）：多实例同账号同品种并发开仓时，订单在 ownership
    落库前已发到柜台，两个成交争用 ``uq_strategy_ownership_active``，后到者
    成交但无归属。修复是**发单前**在 ownership 表占位：

    - 无绑定账号：fail-closed 阻断（无法跨账号隔离）；
    - 已有其它实例的活动 ownership/占位：阻断并写 audit + risk，后到 intent
      不报单；
    - 已有本实例占位：幂等，数量只增不减；
    - 无活动行：插入占位行（``remaining_qty=0`` 对柜台不可见、
      ``reserved_qty=数量``），并发下由活动唯一索引保证只有一个事务成功。

    调用方负责提交事务；顺序必须是“占位 → intent 落库 → 发布 trade.order”。
    """
    stamp = _db_required(now or datetime.now())
    blocked: set[str] = set()
    for item in reservations:
        if item.account_id is None:
            blocked.add(item.intent_key)
            _record_ownership_conflict(session, item, None, "ACCOUNT_MISSING")
            continue
        existing = (
            (
                await session.execute(
                    select(StrategyPositionOwnership).where(
                        StrategyPositionOwnership.account_id == item.account_id,
                        StrategyPositionOwnership.symbol == item.symbol,
                        StrategyPositionOwnership.released_at.is_(None),
                    )
                )
            )
            .scalars()
            .first()
        )
        if existing is not None:
            if existing.instance_id == item.instance_id:
                if Decimal(existing.reserved_qty or 0) <= 0:
                    # 同实例已有真实持仓还来 OPEN：运行时不变量应已阻止，
                    # 这里按冲突阻断，不扩仓。
                    blocked.add(item.intent_key)
                    _record_ownership_conflict(session, item, existing, "OWN_HOLDING")
                    continue
                if Decimal(existing.reserved_qty or 0) < item.quantity:
                    existing.reserved_qty = item.quantity
                    existing.opened_qty = max(Decimal(existing.opened_qty or 0), item.quantity)
                    existing.updated_at = stamp
                continue
            blocked.add(item.intent_key)
            _record_ownership_conflict(session, item, existing, "OTHER_INSTANCE")
            continue
        try:
            async with session.begin_nested():
                session.add(
                    StrategyPositionOwnership(
                        instance_id=item.instance_id,
                        account_id=item.account_id,
                        symbol=item.symbol,
                        contract=item.contract,
                        direction=item.direction,
                        rule_id=item.rule_id,
                        opened_qty=item.quantity,
                        remaining_qty=Decimal("0"),
                        reserved_qty=item.quantity,
                        acquired_at=stamp,
                    )
                )
        except IntegrityError as exc:
            if not _is_active_ownership_conflict(exc):
                raise
            # 并发事务已占位：savepoint 回滚后本次不报单。
            blocked.add(item.intent_key)
            _record_ownership_conflict(session, item, None, "CONCURRENT")
    return blocked


def _is_active_ownership_conflict(error: IntegrityError) -> bool:
    """``IntegrityError`` 是否来自 ownership 活动唯一索引。"""
    orig = getattr(error, "orig", None)
    diag = getattr(orig, "diag", None)
    constraint = getattr(diag, "constraint_name", None)
    if constraint:
        return str(constraint) == ACTIVE_OWNERSHIP_INDEX
    return ACTIVE_OWNERSHIP_INDEX in str(orig or error)


def _record_ownership_conflict(
    session: AsyncSession,
    item: OwnershipReservation,
    conflict: StrategyPositionOwnership | None,
    reason: str,
) -> None:
    """ownership 占位冲突证据（与占位同事务提交，阻塞后仍可人工定位）。"""
    detail = {
        "intent_key": item.intent_key,
        "instance_id": item.instance_id,
        "account_id": item.account_id,
        "symbol": item.symbol,
        "contract": item.contract,
        "direction": item.direction,
        "quantity": str(item.quantity),
        "conflict_instance_id": conflict.instance_id if conflict is not None else None,
        "conflict_rule_id": conflict.rule_id if conflict is not None else None,
        "conflict_remaining_qty": (str(conflict.remaining_qty) if conflict is not None else None),
        "conflict_reserved_qty": (str(conflict.reserved_qty) if conflict is not None else None),
        "reason": reason,
    }
    session.add(AuditLog(action=AUDIT_OWNERSHIP_CONFLICT, actor="system", detail=detail))
    session.add(
        RiskEvent(
            rule=RISK_OWNERSHIP_CONFLICT,
            severity=RiskSeverity.HIGH,
            instance_id=item.instance_id,
            detail=detail,
        )
    )


async def _reserved_symbols_with_active_open(
    session: AsyncSession,
    *,
    instance_id: str,
    account_id: int | None,
    symbols: set[str],
) -> set[str]:
    """仍有活动 OPEN intent 的占位 symbol（成交前不得被 FLAT 释放）。"""
    if not symbols:
        return set()
    account_filter = (
        StrategyOrderIntent.account_id.is_(None) if account_id is None else StrategyOrderIntent.account_id == account_id
    )
    rows = (
        (
            await session.execute(
                select(StrategyOrderIntent.symbol)
                .where(
                    StrategyOrderIntent.instance_id == instance_id,
                    StrategyOrderIntent.action == "OPEN",
                    StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                    StrategyOrderIntent.symbol.in_(symbols),
                    account_filter,
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    return {str(symbol) for symbol in rows}


async def rolling_symbols(session: AsyncSession, instance_id: str, account_id: int | None) -> frozenset[str]:
    """该实例/账号正在换月（``rolling_plan_id`` 非空）的品种集合。

    只读：供 ``strategy_core`` 每根 bar 刷新 runtime 门控；DB 异常必须向上抛，
    调用方保持上一次门控值（fail-closed），不得当成"无换月"放行。
    """
    account_filter = (
        StrategyPositionOwnership.account_id.is_(None)
        if account_id is None
        else StrategyPositionOwnership.account_id == account_id
    )
    rows = (
        await session.execute(
            select(StrategyPositionOwnership.symbol).where(
                StrategyPositionOwnership.instance_id == instance_id,
                account_filter,
                StrategyPositionOwnership.released_at.is_(None),
                StrategyPositionOwnership.rolling_plan_id.is_not(None),
            )
        )
    ).scalars()
    return frozenset(str(symbol) for symbol in rows)


async def persist_ownership(
    session: AsyncSession,
    *,
    instance_id: str,
    account_id: int | None,
    active: Sequence[OwnershipView],
    now: datetime | None = None,
    version: int | None = None,
) -> dict[str, int]:
    """把活动 ownership 快照落库；DB 中已有但快照缺失的活动行置 released。

    唯一键是 ``(COALESCE(account_id,-1), symbol) WHERE released_at IS NULL``；
    运行时保证每 symbol 最多一条活动归属。``released_at`` 用本次推进时间，
    ``release_reason=FLAT``（平到 0 的唯一正常释放原因）。

    单调性（并发/乱序防御）：
    - ``version`` 低于实例 ``last_event_seq`` 的旧快照整体 ``skipped``；
    - 已释放的 symbol 不接受 ``acquired_at`` 早于释放时间的活动快照，
      防止旧快照把已 FLAT 的归属“复活”。
    """
    stamp = _db_required(now or datetime.now())
    if version is not None:
        instance_seq = (
            await session.execute(
                select(StrategyInstance.last_event_seq).where(StrategyInstance.instance_id == instance_id)
            )
        ).scalar_one_or_none()
        if instance_seq is not None and version < int(instance_seq or 0):
            return {"inserted": 0, "updated": 0, "released": 0, "skipped": 1}
    rows = list(
        (
            await session.execute(
                select(StrategyPositionOwnership).where(
                    StrategyPositionOwnership.instance_id == instance_id,
                    StrategyPositionOwnership.account_id.is_(None)
                    if account_id is None
                    else StrategyPositionOwnership.account_id == account_id,
                    StrategyPositionOwnership.released_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    released_rows = list(
        (
            await session.execute(
                select(StrategyPositionOwnership.symbol, StrategyPositionOwnership.released_at).where(
                    StrategyPositionOwnership.instance_id == instance_id,
                    StrategyPositionOwnership.account_id.is_(None)
                    if account_id is None
                    else StrategyPositionOwnership.account_id == account_id,
                    StrategyPositionOwnership.released_at.is_not(None),
                )
            )
        ).all()
    )
    last_released: dict[str, datetime] = {}
    for symbol, released_at in released_rows:
        local_released = to_local_naive(released_at)
        if local_released is None:
            continue
        previous = last_released.get(str(symbol))
        if previous is None or local_released > previous:
            last_released[str(symbol)] = local_released
    by_symbol = {row.symbol: row for row in rows}
    active_symbols = {item.symbol for item in active}
    # C5 P0：占位行在成交前也必须保留。runtime 只认成交归属，若一有 flush
    # 就把“快照里还没有该 symbol”当成 FLAT，会把发单前的占位提前释放，
    # 让第二个实例又能占位/报单。只要本实例同 symbol 仍有活动 OPEN intent，
    # 占位继续有效；intent 终态（拒单/取消）后才释放。
    keep_reserved = await _reserved_symbols_with_active_open(
        session,
        instance_id=instance_id,
        account_id=account_id,
        symbols={
            str(row.symbol)
            for row in rows
            if Decimal(row.reserved_qty or 0) > 0 and str(row.symbol) not in active_symbols
        },
    )
    inserted = updated = released = skipped = 0
    for item in active:
        released_at = last_released.get(item.symbol)
        acquired_at = to_local_naive(item.acquired_at)
        if released_at is not None and acquired_at is not None and acquired_at < released_at:
            # 旧快照（建立时间早于释放时间）不得复活 FLAT 归属。
            skipped += 1
            continue
        row = by_symbol.get(item.symbol)
        if row is None:
            try:
                async with session.begin_nested():
                    session.add(
                        StrategyPositionOwnership(
                            instance_id=instance_id,
                            account_id=account_id,
                            symbol=item.symbol,
                            contract=item.contract,
                            direction=item.direction,
                            rule_id=item.rule_id,
                            opened_qty=item.opened_qty,
                            remaining_qty=item.remaining_qty,
                            reserved_qty=Decimal("0"),
                            acquired_at=_db_required(item.acquired_at),
                            released_at=None,
                            release_reason=None,
                        )
                    )
            except IntegrityError as exc:
                if not _is_active_ownership_conflict(exc):
                    # 非活动唯一索引冲突是数据错误，必须显式失败。
                    raise
                # 防御性兜底：并发实例已占/已建归属。不要冒泡拖垮 flush；
                # 写 audit + risk（P1）后跳过本 symbol，由对账/人工确认。
                _record_ownership_conflict(
                    session,
                    OwnershipReservation(
                        intent_key=f"persist-{item.symbol}",
                        instance_id=instance_id,
                        account_id=account_id,
                        symbol=item.symbol,
                        contract=item.contract,
                        direction=item.direction,
                        rule_id=item.rule_id,
                        quantity=item.opened_qty,
                    ),
                    None,
                    "PERSIST_CONCURRENT",
                )
                skipped += 1
                continue
            inserted += 1
            continue
        row.contract = item.contract
        row.direction = item.direction
        row.rule_id = item.rule_id
        row.opened_qty = item.opened_qty
        row.remaining_qty = item.remaining_qty
        # 成交归属已建立：占位完成使命，清 0（与真实持仓同口径）。
        row.reserved_qty = Decimal("0")
        row.acquired_at = _db_required(item.acquired_at)
        row.updated_at = stamp
        updated += 1
    for symbol, row in by_symbol.items():
        if symbol in active_symbols or symbol in keep_reserved:
            continue
        was_reserved = Decimal(row.reserved_qty or 0) > 0
        row.remaining_qty = Decimal("0")
        row.reserved_qty = Decimal("0")
        row.released_at = stamp
        row.release_reason = RESERVATION_RELEASE_REASON if was_reserved else "FLAT"
        row.updated_at = stamp
        released += 1
    return {
        "inserted": inserted,
        "updated": updated,
        "released": released,
        "skipped": skipped,
    }


async def load_runtime_snapshot(
    session: AsyncSession,
    *,
    instance_id: str,
    kind: str,
    account_id: int | None = None,
    recovering: bool = True,
) -> LiveRuntimeSnapshot:
    """从 DB 恢复状态/ownership/去重水位；**不恢复 PENDING intent**。

    ``decided`` 由 ``strategy_symbol_states.last_evaluated_by_tf`` 重建；
    ``watermark`` 取状态事件最大 ``ts``（含动作/成交回执），没有事件时退回
    最后一条状态的 ``updated_at``。``last_event_seq`` 优先读实例列，缺失时
    取事件表最大值，保证重启后 seq 单调（INV-OBS-01）。
    """
    instance = (
        await session.execute(select(StrategyInstance).where(StrategyInstance.instance_id == instance_id))
    ).scalar_one_or_none()
    state_rows = list(
        (await session.execute(select(StrategySymbolState).where(StrategySymbolState.instance_id == instance_id)))
        .scalars()
        .all()
    )
    states: list[SymbolStateSnapshot] = []
    decided: list[DecidedBar] = []
    last_state_ts: datetime | None = None
    for row in state_rows:
        last_bars = {
            str(tf): parsed
            for tf, value in (row.last_bars.items() if isinstance(row.last_bars, Mapping) else ())
            if (parsed := _parse_dt(value)) is not None
        }
        # 状态表没有独立的 last_evaluated_by_tf 列：last_bars 已是最后登记
        # 的闭合 bar，重启用同一水位恢复“已决策”，避免同一 bar 二次决策。
        last_evaluated = dict(last_bars)
        cooldown = (
            {str(key): int(value) for key, value in row.cooldown.items()} if isinstance(row.cooldown, Mapping) else {}
        )
        user_state = row.state if isinstance(row.state, Mapping) else {}
        states.append(
            SymbolStateSnapshot(
                symbol=row.symbol,
                rule_id=row.rule_id,
                machine_state=row.machine_state,
                phase=row.phase,
                reason=row.reason,
                last_bars=last_bars,
                cooldown=cooldown,
                data_gap=bool(row.data_gap),
                error_state=str(row.error_state or "NORMAL"),
                last_condition=user_state.get("last_condition")
                if isinstance(user_state.get("last_condition"), str)
                else None,
                last_evaluated_by_tf=last_evaluated,
                user_state=dict(user_state),
            )
        )
        for tf, bar_ts in last_evaluated.items():
            decided.append(DecidedBar(row.symbol, tf, row.rule_id, bar_ts))
        row_updated = to_local_naive(row.updated_at)
        if row_updated is not None and (last_state_ts is None or row_updated > last_state_ts):
            last_state_ts = row_updated
    ownership_stmt = select(StrategyPositionOwnership).where(
        StrategyPositionOwnership.instance_id == instance_id,
        StrategyPositionOwnership.released_at.is_(None),
        # C5 P0：占位行（未成交，remaining=0）不得恢复为“已有持仓”，否则
        # 重启后会把本实例当成持仓中而永久阻止开仓。占位由 persist_ownership
        # 按活动 OPEN intent 保留/释放。
        or_(
            StrategyPositionOwnership.reserved_qty == 0,
            StrategyPositionOwnership.remaining_qty > 0,
        ),
    )
    if account_id is not None:
        ownership_stmt = ownership_stmt.where(StrategyPositionOwnership.account_id == account_id)
    ownership = [
        OwnershipView(
            symbol=row.symbol,
            contract=row.contract,
            rule_id=row.rule_id,
            direction=row.direction,
            opened_qty=row.opened_qty,
            remaining_qty=row.remaining_qty,
            acquired_at=to_local_naive(row.acquired_at) or row.acquired_at,
        )
        for row in (await session.execute(ownership_stmt)).scalars().all()
    ]
    max_event_ts = (
        await session.execute(
            select(func.max(StrategyStateEvent.ts)).where(StrategyStateEvent.instance_id == instance_id)
        )
    ).scalar_one_or_none()
    max_seq = (
        await session.execute(
            select(func.max(StrategyStateEvent.seq)).where(StrategyStateEvent.instance_id == instance_id)
        )
    ).scalar_one_or_none()
    watermark = to_local_naive(max_event_ts) or last_state_ts
    last_event_seq = int(getattr(instance, "last_event_seq", 0) or 0)
    if max_seq is not None:
        last_event_seq = max(last_event_seq, int(max_seq))
    return LiveRuntimeSnapshot(
        instance_id=instance_id,
        kind=kind,
        last_event_seq=last_event_seq,
        watermark=watermark,
        states=tuple(states),
        decided=tuple(decided),
        ownership=tuple(ownership),
        recovering=recovering,
    )


async def persist_runtime_progress(
    session: AsyncSession,
    *,
    instance_id: str,
    last_event_seq: int,
    watermark: datetime | None = None,
) -> None:
    """更新实例级事件水位（``strategy_instances.last_event_seq``）。"""
    instance = (
        await session.execute(select(StrategyInstance).where(StrategyInstance.instance_id == instance_id))
    ).scalar_one_or_none()
    if instance is None:
        raise ValueError(f"实例不存在：{instance_id}")
    instance.last_event_seq = max(int(instance.last_event_seq or 0), int(last_event_seq))
    instance.updated_at = _db_required(datetime.now())
    if watermark is not None:
        # C5：实例 last_bar_ts 读出是 aware，运行时水位是 naive 本地时间；
        # 必须先统一到本地 naive 再比较，写回时转回 DB 的 UTC aware。
        current = to_local_naive(instance.last_bar_ts)
        candidate = to_local_naive(watermark)
        if candidate is not None and (current is None or candidate > current):
            instance.last_bar_ts = _db_required(candidate)


def _parse_dt(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return to_local_naive(value)
    if isinstance(value, str):
        try:
            return to_local_naive(datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


def _json_safe(value: object) -> Any:
    """JSONB 安全转换：datetime/Decimal 不再由驱动猜测。"""
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


__all__ = [
    "ACTIVE_OWNERSHIP_INDEX",
    "AUDIT_INTENT_CONFLICT",
    "AUDIT_OWNERSHIP_CONFLICT",
    "OWNERSHIP_CONFLICT_REASON",
    "OwnershipReservation",
    "RESERVATION_RELEASE_REASON",
    "RISK_INTENT_CONFLICT",
    "RISK_OWNERSHIP_CONFLICT",
    "load_runtime_snapshot",
    "persist_events",
    "persist_intents",
    "persist_ownership",
    "persist_runtime_progress",
    "persist_symbol_states",
    "reserve_open_ownership",
    "rolling_symbols",
    "to_local_naive",
]
