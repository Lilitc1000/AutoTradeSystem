"""IR/CODE replay/sandbox 的 intent 与状态事件持久化（B8-C1）。

只做 **落库投影**，不接生产 supervisor、不发布交易命令：

- ``persist_intents`` 把 ``LiveIntent`` 快照按 ``intent_key`` 幂等写入
  ``strategy_order_intents``；重复写不新增行，终态不会被活动态覆盖；
- ``persist_events`` 把 ``IrEvent`` 按 ``(instance_id, seq)`` 幂等写入
  ``strategy_state_events``，重复写不重复插行；
- payload 先转 JSON 安全（datetime → ISO、Decimal → str），避免 JSONB 序列化
  失败；不做截断/丢弃。

调用方负责事务提交（``database.session()`` 正常退出即 commit）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.persistence.models import (
    AuditLog,
    RiskEvent,
    StrategyInstance,
    StrategyOrderIntent,
    StrategyPositionOwnership,
    StrategyStateEvent,
    StrategySymbolState,
)
from .strategy_intent_service import INTENT_ACTIVE_STATUSES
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
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.intent_key == item.intent_key
                )
            )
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
                            stop_loss_price=item.stop_loss_price,
                            take_profit_price=item.take_profit_price,
                            signal_bar_close_ts=item.signal_bar_close_ts,
                            signal_bar_close=item.signal_bar_close,
                            signal_timeframe=item.signal_timeframe,
                            execution_timeframe=item.execution_timeframe,
                            execution_open_ts=item.execution_open_ts,
                            status=item.status,
                            cancel_reason=item.cancel_reason,
                            reason=item.reason,
                            error_code=item.error_code,
                            order_ids=item.order_ids,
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
            if item.status != existing.status or item.order_ids != existing.order_ids:
                existing.status = item.status
                existing.cancel_reason = item.cancel_reason
                existing.error_code = item.error_code
                existing.order_ids = item.order_ids
                existing.updated_at = datetime.now()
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


async def _active_intent_conflict(
    session: AsyncSession, item: LiveIntent
) -> StrategyOrderIntent | None:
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
            severity="P1",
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
                ts=event.ts,
                bar_close_ts=event.bar_close_ts,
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
        if (
            row is not None
            and version is not None
            and version < int(row.last_event_seq or 0)
        ):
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
        row.updated_at = datetime.now()
        updated += 1
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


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
    stamp = now or datetime.now()
    if version is not None:
        instance_seq = (
            await session.execute(
                select(StrategyInstance.last_event_seq).where(
                    StrategyInstance.instance_id == instance_id
                )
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
        if released_at is None:
            continue
        previous = last_released.get(str(symbol))
        if previous is None or released_at > previous:
            last_released[str(symbol)] = released_at
    by_symbol = {row.symbol: row for row in rows}
    active_symbols = {item.symbol for item in active}
    inserted = updated = released = skipped = 0
    for item in active:
        released_at = last_released.get(item.symbol)
        if released_at is not None and item.acquired_at < released_at:
            # 旧快照（建立时间早于释放时间）不得复活 FLAT 归属。
            skipped += 1
            continue
        row = by_symbol.get(item.symbol)
        if row is None:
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
                    acquired_at=item.acquired_at,
                    released_at=None,
                    release_reason=None,
                )
            )
            inserted += 1
            continue
        row.contract = item.contract
        row.direction = item.direction
        row.rule_id = item.rule_id
        row.opened_qty = item.opened_qty
        row.remaining_qty = item.remaining_qty
        row.acquired_at = item.acquired_at
        row.updated_at = stamp
        updated += 1
    for symbol, row in by_symbol.items():
        if symbol in active_symbols:
            continue
        row.remaining_qty = Decimal("0")
        row.released_at = stamp
        row.release_reason = "FLAT"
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
        await session.execute(
            select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
        )
    ).scalar_one_or_none()
    state_rows = list(
        (
            await session.execute(
                select(StrategySymbolState).where(
                    StrategySymbolState.instance_id == instance_id
                )
            )
        )
        .scalars()
        .all()
    )
    states: list[SymbolStateSnapshot] = []
    decided: list[DecidedBar] = []
    last_state_ts: datetime | None = None
    for row in state_rows:
        last_bars = {
            str(tf): parsed
            for tf, value in (
                row.last_bars.items() if isinstance(row.last_bars, Mapping) else ()
            )
            if (parsed := _parse_dt(value)) is not None
        }
        # 状态表没有独立的 last_evaluated_by_tf 列：last_bars 已是最后登记
        # 的闭合 bar，重启用同一水位恢复“已决策”，避免同一 bar 二次决策。
        last_evaluated = dict(last_bars)
        cooldown = (
            {str(key): int(value) for key, value in row.cooldown.items()}
            if isinstance(row.cooldown, Mapping)
            else {}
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
        if row.updated_at is not None and (
            last_state_ts is None or row.updated_at > last_state_ts
        ):
            last_state_ts = row.updated_at
    ownership_stmt = select(StrategyPositionOwnership).where(
        StrategyPositionOwnership.instance_id == instance_id,
        StrategyPositionOwnership.released_at.is_(None),
    )
    if account_id is not None:
        ownership_stmt = ownership_stmt.where(
            StrategyPositionOwnership.account_id == account_id
        )
    ownership = [
        OwnershipView(
            symbol=row.symbol,
            contract=row.contract,
            rule_id=row.rule_id,
            direction=row.direction,
            opened_qty=row.opened_qty,
            remaining_qty=row.remaining_qty,
            acquired_at=row.acquired_at,
        )
        for row in (await session.execute(ownership_stmt)).scalars().all()
    ]
    max_event_ts = (
        await session.execute(
            select(func.max(StrategyStateEvent.ts)).where(
                StrategyStateEvent.instance_id == instance_id
            )
        )
    ).scalar_one_or_none()
    max_seq = (
        await session.execute(
            select(func.max(StrategyStateEvent.seq)).where(
                StrategyStateEvent.instance_id == instance_id
            )
        )
    ).scalar_one_or_none()
    watermark = max_event_ts or last_state_ts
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
        await session.execute(
            select(StrategyInstance).where(StrategyInstance.instance_id == instance_id)
        )
    ).scalar_one_or_none()
    if instance is None:
        raise ValueError(f"实例不存在：{instance_id}")
    instance.last_event_seq = max(int(instance.last_event_seq or 0), int(last_event_seq))
    instance.updated_at = datetime.now()
    if watermark is not None:
        instance.last_bar_ts = (
            max(instance.last_bar_ts, watermark)
            if instance.last_bar_ts is not None
            else watermark
        )


def _parse_dt(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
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
    "AUDIT_INTENT_CONFLICT",
    "RISK_INTENT_CONFLICT",
    "load_runtime_snapshot",
    "persist_events",
    "persist_intents",
    "persist_ownership",
    "persist_runtime_progress",
    "persist_symbol_states",
]
