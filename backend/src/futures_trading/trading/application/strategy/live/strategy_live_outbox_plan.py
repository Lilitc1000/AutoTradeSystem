"""策略实盘报单计划：payload 腿元数据与 OPEN ownership 预占请求（O2-A/O4-D）。

纯数据类与纯函数，不碰 DB/Redis/总线；由 ``strategy_core`` 在发单前构造后
交给 ``_flush_live`` 在同一事务落库。行为契约保持与原进程内实现逐字一致：
leg 顺序/``batch_id`` 派生/ownership 过滤规则均不变。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from .strategy_live_store import OwnershipReservation

if TYPE_CHECKING:
    from .strategy_live_runtime import LiveIntent
    from .strategy_live_service import LiveInstance


@dataclass(frozen=True)
class LiveOutboxLeg:
    """一条策略报单腿：payload 与 outbox 行字段同源（O2-A）。

    ``batch_id`` 仅在同一 intent 拆成多腿（SHFE 平今/平昨）时非空，由
    ``intent_key`` 派生；单腿与手动单一致为 None。
    """

    payload: dict[str, object]
    intent_key: str
    batch_id: str | None
    leg_no: int
    leg_count: int


@dataclass(frozen=True)
class LiveOutboxPlan:
    """策略单同事务写 outbox 的输入：报单腿 + OPEN ownership 预占请求。"""

    legs: tuple[LiveOutboxLeg, ...]
    reservations: tuple[OwnershipReservation, ...]


def _build_live_outbox_legs(
    payloads: Sequence[tuple[dict[str, object], str]],
) -> tuple[LiveOutboxLeg, ...]:
    """按 payload 顺序补 leg 元数据；同一 intent 多腿共享 ``batch_id``。

    不预写未来腿：只对本次实际构造出的 payload 生成行（与 §22.4 一致）。
    """
    counts = Counter(intent_key for _payload, intent_key in payloads)
    seen: Counter[str] = Counter()
    legs: list[LiveOutboxLeg] = []
    for payload, intent_key in payloads:
        leg_count = counts[intent_key]
        leg_no = seen[intent_key]
        seen[intent_key] += 1
        batch_id = (
            str(uuid5(NAMESPACE_URL, intent_key)) if leg_count > 1 else None
        )
        legs.append(
            LiveOutboxLeg(
                payload=payload,
                intent_key=intent_key,
                batch_id=batch_id,
                leg_no=leg_no,
                leg_count=leg_count,
            )
        )
    return tuple(legs)


def _ownership_reservations(
    payloads: Sequence[tuple[dict[str, object], str]],
    handed: tuple[LiveIntent, ...],
    live: LiveInstance,
) -> tuple[OwnershipReservation, ...]:
    """本次实际发单 OPEN 的 ownership 预占请求（O4-D 后唯一路径）。"""
    by_key = {intent_key for _payload, intent_key in payloads}
    return tuple(
        OwnershipReservation(
            intent_key=intent.intent_key,
            instance_id=live.instance_id,
            account_id=live.account_id,
            symbol=str(intent.symbol),
            contract=str(intent.contract),
            direction=str(intent.direction).upper(),
            rule_id=str(intent.rule_id),
            quantity=Decimal(intent.quantity),
        )
        for intent in handed
        if intent.action == "OPEN" and intent.intent_key in by_key
    )
