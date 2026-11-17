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

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..infrastructure.persistence.models import StrategyOrderIntent, StrategyStateEvent
from .strategy_intent_service import INTENT_ACTIVE_STATUSES
from .strategy_live_runtime import IrEvent, LiveIntent


async def persist_intents(
    session: AsyncSession,
    intents: Sequence[LiveIntent],
) -> dict[str, int]:
    """按 ``intent_key`` 幂等落库；返回 ``{"inserted","updated","skipped"}``。

    活动态 → 终态允许更新（EXECUTED/CANCELLED/REJECTED/SUPERSEDED）；
    已是终态的 intent 不被后到的旧快照覆盖（乱序/重放安全）。
    """
    inserted = updated = skipped = 0
    for item in intents:
        existing = (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.intent_key == item.intent_key
                )
            )
        ).scalar_one_or_none()
        if existing is None:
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
            inserted += 1
            continue
        if existing.status in INTENT_ACTIVE_STATUSES and item.status not in INTENT_ACTIVE_STATUSES:
            existing.status = item.status
            existing.cancel_reason = item.cancel_reason
            existing.error_code = item.error_code
            existing.updated_at = datetime.now()
            updated += 1
            continue
        skipped += 1
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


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


__all__ = ["persist_events", "persist_intents"]
