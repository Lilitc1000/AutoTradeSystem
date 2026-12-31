"""新 OrderIntent 维护路径：活动态常量与取消入口。

``strategy_order_intents`` 是唯一活动 intent 表（INV-MIG-04）；旧
``strategy_pending_signals`` 已由迁移归档重命名，账号/实例/用户
维护路径不得再查询或双写旧表。本模块只承担“停止/切换/删除时取消尚未生效的
intent”，运行时创建与执行归 ``strategy_ir_runtime``。

取消语义沿用 W-MA 裁决：
- 实例停止 / 用户禁用 / 账号删除：取消该范围全部活动 intent；
- 账号切换：只取消 OPEN intent，CLOSE 减仓意图留给 retained/DRAINING 执行；
- 已提交订单不撤单（D-16-7=A），取消只阻止重启后恢复旧意图。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.risk_severity import RiskSeverity

from ....common.account_ports import (
    CANCEL_ACCOUNT_INACTIVE,
    CANCEL_ACCOUNT_RETAINED_OPEN,
    CANCEL_INSTANCE_STOPPED,
    CANCEL_LIVE_DISABLED,
    CANCEL_USER_DISABLED,
    INTENT_ACTIVE_STATUSES,
)
from ...infrastructure.persistence.database import database
from ...infrastructure.persistence.models import (
    AuditLog,
    Order,
    OrderOutbox,
    RiskEvent,
    StrategyInstance,
    StrategyOrderIntent,
    StrategyPositionOwnership,
    TradeAccount,
)
from ..execution import (
    CANCELLED_ACCOUNT_INACTIVE,
    CANCELLED_INSTANCE_STOPPED,
    STRATEGY_SOURCE,
    cancel_active_strategy_outbox,
)

# 活动 intent 状态与取消原因下沉 kernel，供 account 生命周期端口共用。

AUDIT_INTENT_CANCELLED = "strategy.intent_cancelled"
RISK_INTENT_CANCELLED = "INTENT_CANCELLED"

# outbox 终态回灌 intent（INV-O2-8）。只有未投递/未执行的 outbox
# 终态才收敛 intent；``ACKED`` 只表示出口接管，不改变成交语义（§22.6）。
OUTBOX_TERMINAL_STATUSES = ("EXPIRED", "REJECTED", "DEAD")
# 单轮收敛上限：只处理仍有活动 intent 的行（join 过滤），避免每 10s 扫全表。
OUTBOX_CONVERGE_BATCH_SIZE = 200
CANCEL_OUTBOX_NOT_DELIVERED = "OUTBOX_NOT_DELIVERED"
AUDIT_OUTBOX_TERMINAL_CONVERGED = "strategy.outbox_terminal_converged"
RISK_OUTBOX_NOT_DELIVERED = "OUTBOX_NOT_DELIVERED"
# 停止路径释放“纯占位”（reserved>0、无真实持仓、无活动 OPEN intent），
# 避免实例永久停止/删除后 ownership 永久占位挡住其它实例。
RESERVATION_RELEASE_REASON = "RESERVATION_RELEASED"
AUDIT_RESERVATION_RELEASED = "strategy.ownership_reservation_released"
# 仍可能产生新成交/占用预留的活动订单状态（与 execution 同口径）；
# FILLED/CANCELLED/REJECTED 为终态历史行，不再阻塞纯占位释放。
_ACTIVE_ORDER_STATUSES = ("PENDING", "SUBMITTED", "PARTIAL")
_ACTIVE_OUTBOX_STATUSES = ("PENDING", "CLAIMED", "PUBLISHED")

_INTENT_COLUMNS = (
    StrategyOrderIntent.intent_id,
    StrategyOrderIntent.instance_id,
    StrategyOrderIntent.symbol,
    StrategyOrderIntent.action,
    StrategyOrderIntent.direction,
    StrategyOrderIntent.account_id,
)


async def _cancel_intent_rows(
    session: AsyncSession,
    rows: Sequence[Any],
    *,
    reason: str,
    actor: str,
    severity: RiskSeverity = RiskSeverity.MEDIUM,
) -> list[dict[str, Any]]:
    """逐条把仍为活动态的 intent 置 CANCELLED，并写审计/风险事件。

    更新带 ``status IN INTENT_ACTIVE_STATUSES`` 条件，已被执行/拒绝/替代的
    intent 不会覆盖终态（与旧 PENDING 取消语义一致）。
    """
    now = datetime.now()
    cancelled: list[dict[str, Any]] = []
    for row in rows:
        result = await session.execute(
            update(StrategyOrderIntent)
            .where(
                StrategyOrderIntent.intent_id == row.intent_id,
                StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
            )
            .values(
                status="CANCELLED",
                cancel_reason=reason,
                reason=reason,
                updated_at=now,
            )
        )
        if not getattr(result, "rowcount", 0):
            continue
        detail = {
            "intent_id": row.intent_id,
            "instance_id": row.instance_id,
            "symbol": row.symbol,
            "action": row.action,
            "direction": row.direction,
            "account_id": row.account_id,
            "reason": reason,
        }
        session.add(AuditLog(action=AUDIT_INTENT_CANCELLED, actor=actor, detail=detail))
        session.add(
            RiskEvent(
                rule=RISK_INTENT_CANCELLED,
                severity=severity,
                instance_id=row.instance_id,
                detail=detail,
            )
        )
        cancelled.append(
            {
                "intent_id": row.intent_id,
                "instance_id": row.instance_id,
                "action": row.action,
            }
        )
    return cancelled


async def cancel_intents_for_instance_in_session(
    session: AsyncSession,
    instance_id: str,
    *,
    reason: str = CANCEL_INSTANCE_STOPPED,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """同事务取消实例全部活动 intent（停止/删除账号需要与状态变更原子提交）。

    INV-O2-6：同一事务取消该实例 ``source=STRATEGY`` 的 PENDING/CLAIMED
    outbox；``PUBLISHED`` 不取消（由 gateway intent 门控/expiry 收敛）。
    """
    rows = (
        await session.execute(
            select(*_INTENT_COLUMNS).where(
                StrategyOrderIntent.instance_id == instance_id,
                StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
            )
        )
    ).all()
    cancelled = await _cancel_intent_rows(session, rows, reason=reason, actor=actor)
    await cancel_active_strategy_outbox(
        session,
        instance_id=instance_id,
        result_code=CANCELLED_INSTANCE_STOPPED,
        actor=actor,
        trigger="INSTANCE_CANCEL",
    )
    # intent 全部取消后，纯占位（无真实持仓）失去意义；不释放会让实例永久
    # 停止/删除后仍有 reserved_qty>0 行挡住其它实例（C5 后遗症）。
    await release_instance_reservations_in_session(session, instance_id=instance_id, actor=actor)
    return cancelled


async def cancel_intents_for_account_in_session(
    session: AsyncSession,
    account_id: int,
    *,
    reason: str = CANCEL_ACCOUNT_INACTIVE,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """同事务取消账号全部活动 intent（删除账号 / retained 不再成立使用）。

    INV-O2-6：同一事务取消该账号 ``source=STRATEGY`` 的 PENDING/CLAIMED
    outbox（账号停用后未投递策略单不得再发）。
    """
    rows = (
        await session.execute(
            select(*_INTENT_COLUMNS).where(
                StrategyOrderIntent.account_id == account_id,
                StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
            )
        )
    ).all()
    cancelled = await _cancel_intent_rows(session, rows, reason=reason, actor=actor)
    await cancel_active_strategy_outbox(
        session,
        account_id=int(account_id),
        result_code=CANCELLED_ACCOUNT_INACTIVE,
        actor=actor,
        trigger="ACCOUNT_CANCEL",
    )
    return cancelled


async def cancel_open_intents_for_account_in_session(
    session: AsyncSession,
    account_id: int,
    *,
    reason: str = CANCEL_ACCOUNT_RETAINED_OPEN,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """同事务取消旧账号未执行的 OPEN intent（CLOSE 减仓意图保留）。

    INV-O2-6：只取消被取消 OPEN intent 对应的未投递 outbox；CLOSE 意图
    仍保留，其 outbox 也必须保留（账号切换后仍需减仓）。
    """
    rows = (
        await session.execute(
            select(*_INTENT_COLUMNS).where(
                StrategyOrderIntent.account_id == account_id,
                StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                StrategyOrderIntent.action == "OPEN",
            )
        )
    ).all()
    cancelled = await _cancel_intent_rows(session, rows, reason=reason, actor=actor)
    signal_ids = [str(item["intent_id"]) for item in cancelled]
    await cancel_active_strategy_outbox(
        session,
        account_id=int(account_id),
        signal_ids=signal_ids,
        result_code=CANCELLED_ACCOUNT_INACTIVE,
        actor=actor,
        trigger="ACCOUNT_OPEN_CANCEL",
    )
    return cancelled


async def cancel_open_intents_for_account(
    account_id: int,
    *,
    reason: str = CANCEL_ACCOUNT_RETAINED_OPEN,
    actor: str = "system",
) -> list[dict[str, Any]]:
    """切换提交后取消旧账号未执行的 OPEN intent（独立事务，失败由巡检兜底）。"""
    async with database.session() as session:
        return await cancel_open_intents_for_account_in_session(session, account_id, reason=reason, actor=actor)


async def cancel_intents_for_owner(
    owner_id: int,
    *,
    reason: str,
    live_only: bool = False,
    actor: str = "system",
    session: AsyncSession | None = None,
) -> list[dict[str, Any]]:
    """用户禁用/实盘权限撤销/删除 → 取消其名下实例的活动 intent。

    ``live_only=True`` 只取消 LIVE 实例（D-87-2：SIM 实例不受实盘授权影响）。
    ``session`` 传入时复用调用方事务（删除用户时与停实例同事务，避免
    FK 父行锁与独立事务互等）。
    """
    if session is not None:
        return await _cancel_intents_for_owner_in_session(
            session, owner_id, reason=reason, live_only=live_only, actor=actor
        )
    async with database.session() as own_session:
        return await _cancel_intents_for_owner_in_session(
            own_session, owner_id, reason=reason, live_only=live_only, actor=actor
        )


async def _cancel_intents_for_owner_in_session(
    session: AsyncSession,
    owner_id: int,
    *,
    reason: str,
    live_only: bool,
    actor: str,
) -> list[dict[str, Any]]:
    instance_query = select(StrategyInstance.instance_id).where(StrategyInstance.owner_id == owner_id)
    if live_only:
        # B-016：按绑定账号 effective_environment 判定；无绑定/账号缺失按 LIVE
        # fail-closed（与 strategy_service.list_permission_revoked_owners 一致）。
        instance_query = instance_query.outerjoin(TradeAccount, TradeAccount.id == StrategyInstance.account_id).where(
            or_(
                StrategyInstance.account_id.is_(None),
                func.upper(func.trim(func.coalesce(TradeAccount.environment, ""))) != "SIM",
            )
        )
    rows = (
        await session.execute(
            select(*_INTENT_COLUMNS).where(
                StrategyOrderIntent.instance_id.in_(instance_query),
                StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
            )
        )
    ).all()
    cancelled = await _cancel_intent_rows(session, rows, reason=reason, actor=actor)
    # INV-O2-6：用户禁用/实盘权限撤销/删除同样要取消未投递策略 outbox。
    await cancel_active_strategy_outbox(
        session,
        signal_ids=[str(item["intent_id"]) for item in cancelled],
        result_code=CANCELLED_INSTANCE_STOPPED,
        actor=actor,
        trigger="OWNER_CANCEL",
    )
    return cancelled


async def release_instance_reservations_in_session(
    session: AsyncSession,
    *,
    instance_id: str,
    actor: str,
) -> int:
    """释放本实例“纯占位”ownership（reserved>0、无真实持仓、无活动订单/outbox）。

    停止/删除/恢复共用口径：``remaining_qty==0`` 且无活动 OPEN intent；
    仅当同 ``(instance, symbol)`` 仍有活动订单（PENDING/SUBMITTED/PARTIAL）
    或活动策略 outbox（PENDING/CLAIMED/PUBLISHED，含在途 PUBLISHED）时保留。
    已成交/已撤/已拒的**历史终态订单**不再阻塞释放——它们不可能再产生新成交，
    长期占位会把同账号同品种永久锁死。真实持仓（``remaining_qty>0``）与仍有
    活动 OPEN intent 的占位一律不动。
    """
    active_open = (
        select(StrategyOrderIntent.intent_id)
        .where(
            StrategyOrderIntent.instance_id == instance_id,
            StrategyOrderIntent.action == "OPEN",
            StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
        )
        .exists()
    )
    candidates = list(
        (
            await session.execute(
                select(StrategyPositionOwnership).where(
                    StrategyPositionOwnership.instance_id == instance_id,
                    StrategyPositionOwnership.released_at.is_(None),
                    StrategyPositionOwnership.reserved_qty > 0,
                    StrategyPositionOwnership.remaining_qty == 0,
                    ~active_open,
                )
            )
        )
        .scalars()
        .all()
    )
    # C5 口径：``released_at/updated_at`` 是 timestamptz，必须写 aware UTC；
    # 直接写 naive 会被 asyncpg 当 UTC，读回本地后漂移 8 小时（见
    # ``strategy_live_store._db_required``）。
    now = datetime.now(UTC)
    count = 0
    for row in candidates:
        has_active_order = await session.scalar(
            select(
                select(Order.id)
                .where(
                    Order.instance_id == instance_id,
                    Order.symbol == row.symbol,
                    Order.status.in_(_ACTIVE_ORDER_STATUSES),
                )
                .exists()
            )
        )
        if has_active_order:
            continue
        has_active_outbox = await session.scalar(
            select(
                select(OrderOutbox.id)
                .where(
                    OrderOutbox.instance_id == instance_id,
                    OrderOutbox.source == STRATEGY_SOURCE,
                    OrderOutbox.symbol == row.symbol,
                    OrderOutbox.status.in_(("PENDING", "CLAIMED", "PUBLISHED")),
                )
                .exists()
            )
        )
        if has_active_outbox:
            continue
        row.reserved_qty = Decimal("0")
        row.released_at = now
        row.release_reason = RESERVATION_RELEASE_REASON
        row.updated_at = now
        count += 1
    if count:
        session.add(
            AuditLog(
                action=AUDIT_RESERVATION_RELEASED,
                actor=actor,
                detail={
                    "instance_id": instance_id,
                    "released": count,
                    "release_reason": RESERVATION_RELEASE_REASON,
                },
            )
        )
    return count


async def instance_has_active_execution_in_session(
    session: AsyncSession,
    *,
    instance_id: str,
) -> bool:
    """实例是否仍有可能改变持仓/产生新单的执行（删除前必须为 False）。

    包含活动 OPEN intent、活动订单与活动策略 outbox（含在途 PUBLISHED）：
    删除实例后这些执行若继续，ownership 预留/成交将失去归属，形成孤儿。
    已成交/已撤/已拒历史订单不影响删除。
    """
    active_open = await session.scalar(
        select(
            select(StrategyOrderIntent.intent_id)
            .where(
                StrategyOrderIntent.instance_id == instance_id,
                StrategyOrderIntent.action == "OPEN",
                StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
            )
            .exists()
        )
    )
    if active_open:
        return True
    active_order = await session.scalar(
        select(
            select(Order.id)
            .where(
                Order.instance_id == instance_id,
                Order.status.in_(_ACTIVE_ORDER_STATUSES),
            )
            .exists()
        )
    )
    if active_order:
        return True
    active_outbox = await session.scalar(
        select(
            select(OrderOutbox.id)
            .where(
                OrderOutbox.instance_id == instance_id,
                OrderOutbox.source == STRATEGY_SOURCE,
                OrderOutbox.status.in_(_ACTIVE_OUTBOX_STATUSES),
            )
            .exists()
        )
    )
    return bool(active_outbox)


async def converge_intents_for_terminal_outbox_in_session(
    session: AsyncSession,
    *,
    instance_id: str,
    account_id: int | None,
) -> list[dict[str, Any]]:
    """outbox 终态回灌 intent（INV-O2-8）；调用方负责提交事务。

    只收敛“outbox 已 EXPIRED/REJECTED/DEAD、intent 仍活动、orders 表没有
    对应订单行”的 intent：置 ``CANCELLED/OUTBOX_NOT_DELIVERED``，
    ``error_code`` 保留 outbox 的 ``result_code``，写 audit + P1 RiskEvent。

    判据是 **orders 表**而不是 ``intent.order_ids``：写入时在事务内按占位公式
    attach 了 order_id，但订单只有在 gateway ``claim`` 后才有 orders 行；
    用 order_ids 判会永远不收敛（INV-O2-8 的窗口）。已有订单行（含占位）
    的 intent **不得**改成 CANCELLED——订单可能已到柜台，必须由订单投影收敛。

    “已有订单”是 **per-intent** 判据：只跳过本 intent 自己 ``order_ids``
    命中的情况，不能因同批其它 intent 有订单而连带跳过无订单 intent，否则
    多腿一成一败时其余 intent 会永久卡 ``EXECUTING``（INV-O2-8）。

    返回被收敛的条目（调用方用于清理运行时内存并触发 ownership 释放）。
    """
    statement = (
        select(OrderOutbox)
        .join(
            StrategyOrderIntent,
            (StrategyOrderIntent.intent_id == OrderOutbox.signal_id)
            & (StrategyOrderIntent.instance_id == OrderOutbox.instance_id)
            & (StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES)),
        )
        .where(
            OrderOutbox.source == STRATEGY_SOURCE,
            OrderOutbox.instance_id == instance_id,
            OrderOutbox.status.in_(OUTBOX_TERMINAL_STATUSES),
            OrderOutbox.signal_id.is_not(None),
        )
        .order_by(OrderOutbox.id)
        .limit(OUTBOX_CONVERGE_BATCH_SIZE)
    )
    if account_id is not None:
        statement = statement.where(OrderOutbox.account_id == account_id)
    outbox_rows = list((await session.execute(statement)).scalars().all())
    if not outbox_rows:
        return []
    by_signal: dict[str, list[OrderOutbox]] = {}
    for outbox_row in outbox_rows:
        by_signal.setdefault(str(outbox_row.signal_id), []).append(outbox_row)

    intents = list(
        (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.intent_id.in_(tuple(by_signal)),
                    StrategyOrderIntent.instance_id == instance_id,
                    StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
                )
            )
        )
        .scalars()
        .all()
    )
    if not intents:
        return []
    # “无订单”：orders 表存在该幂等键或 intent 记录的任一 order_id（含占位行）
    # 即不动，交给订单投影/恢复收敛。
    keys = {str(row.idempotency_key) for rows in by_signal.values() for row in rows}
    existing_keys = set(
        (await session.execute(select(Order.idempotency_key).where(Order.idempotency_key.in_(keys)))).scalars().all()
    )
    intent_order_ids_by_intent: dict[str, set[str]] = {}
    for intent in intents:
        raw = intent.order_ids
        ids: set[str] = set()
        if isinstance(raw, str):
            ids.update(part.strip() for part in raw.split(",") if part.strip())
        intent_order_ids_by_intent[intent.intent_id] = ids
    all_intent_order_ids = set().union(*intent_order_ids_by_intent.values()) if intent_order_ids_by_intent else set()
    existing_order_ids: set[str] = set()
    if all_intent_order_ids:
        existing_order_ids = set(
            (await session.execute(select(Order.order_id).where(Order.order_id.in_(all_intent_order_ids))))
            .scalars()
            .all()
        )

    # 同上：``updated_at`` 为 timestamptz，写 aware UTC，禁止 naive。
    now = datetime.now(UTC)
    converged: list[dict[str, Any]] = []
    for intent in intents:
        rows = by_signal.get(str(intent.intent_id))
        if not rows:
            continue
        if any(str(row.idempotency_key) in existing_keys for row in rows):
            continue
        # per-intent：只看本 intent 自己关联的订单行。
        if intent_order_ids_by_intent.get(intent.intent_id, set()) & existing_order_ids:
            continue
        result_code = str(rows[0].result_code or "")
        outbox_ids = [str(row.outbox_id) for row in rows]
        result = await session.execute(
            update(StrategyOrderIntent)
            .where(
                StrategyOrderIntent.intent_id == intent.intent_id,
                StrategyOrderIntent.status.in_(INTENT_ACTIVE_STATUSES),
            )
            .values(
                status="CANCELLED",
                cancel_reason=CANCEL_OUTBOX_NOT_DELIVERED,
                reason="outbox 未送达/被拒绝/过期，intent 不执行",
                error_code=result_code or CANCEL_OUTBOX_NOT_DELIVERED,
                updated_at=now,
            )
        )
        if not getattr(result, "rowcount", 0):
            continue
        detail = {
            "instance_id": instance_id,
            "account_id": account_id,
            "intent_id": intent.intent_id,
            "intent_key": intent.intent_key,
            "symbol": intent.symbol,
            "action": intent.action,
            "outbox_ids": outbox_ids,
            "result_codes": [str(row.result_code or "") for row in rows],
            "cancel_reason": CANCEL_OUTBOX_NOT_DELIVERED,
        }
        session.add(AuditLog(action=AUDIT_OUTBOX_TERMINAL_CONVERGED, actor="system", detail=detail))
        session.add(
            RiskEvent(
                rule=RISK_OUTBOX_NOT_DELIVERED,
                severity=RiskSeverity.HIGH,
                instance_id=instance_id,
                detail=detail,
            )
        )
        converged.append(
            {
                "intent_id": str(intent.intent_id),
                "intent_key": str(intent.intent_key),
                "instance_id": instance_id,
                "outbox_id": outbox_ids[0],
                "result_code": result_code,
            }
        )
    return converged


__all__ = [
    "AUDIT_INTENT_CANCELLED",
    "AUDIT_OUTBOX_TERMINAL_CONVERGED",
    "AUDIT_RESERVATION_RELEASED",
    "CANCEL_ACCOUNT_INACTIVE",
    "CANCEL_ACCOUNT_RETAINED_OPEN",
    "CANCEL_INSTANCE_STOPPED",
    "CANCEL_LIVE_DISABLED",
    "CANCEL_OUTBOX_NOT_DELIVERED",
    "CANCEL_USER_DISABLED",
    "INTENT_ACTIVE_STATUSES",
    "OUTBOX_TERMINAL_STATUSES",
    "RISK_INTENT_CANCELLED",
    "RESERVATION_RELEASE_REASON",
    "RISK_OUTBOX_NOT_DELIVERED",
    "cancel_intents_for_account_in_session",
    "cancel_intents_for_instance_in_session",
    "cancel_intents_for_owner",
    "cancel_open_intents_for_account",
    "cancel_open_intents_for_account_in_session",
    "converge_intents_for_terminal_outbox_in_session",
    "instance_has_active_execution_in_session",
    "release_instance_reservations_in_session",
]
