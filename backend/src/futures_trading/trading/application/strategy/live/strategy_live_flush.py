"""IR/CODE 实盘 flush：事件/intent/ownership/outbox 同事务落库编排（E2-5）。

本模块承载 ``strategy_core`` 的落库事务编排，不发布交易命令：

- ``flush_live`` 在每实例锁内 drain 快照并落库；锁注册表与实例状态由
  调用方显式注入，本模块不持有进程级可变状态；
- ``outbox`` 非空时 ownership 预占、intent 落库、outbox 入队与状态/
  ownership/progress 落库在 **同一** ``database.session()`` 事务完成，
  任何异常整体回滚，绝不拆成多事务——禁止留下“ownership 已占、outbox
  未写”或“intent EXECUTING、outbox 缺失”；
- 事务提交后不 publish，由 outbox dispatcher 投递；
- Redis 运行态在 DB 提交后刷新，失败不阻断交易（DB 权威）。

``flush_live`` 返回因活动唯一索引冲突而未落库的 ``intent_key`` 集合；
调用方必须在发单前剔除这些 intent（DB 无行就发单会导致成交无法回写）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from futures_trading.common.risk_severity import RiskSeverity

from .....common.settings import settings
from ....infrastructure.persistence.database import database
from ....infrastructure.persistence.models import AuditLog, RiskEvent
from ...execution import cancel_outbox_for_terminal_intents
from ...execution import enqueue as enqueue_order_outbox
from .strategy_live_execution import order_id_for_payload
from .strategy_live_outbox_plan import LiveOutboxLeg, LiveOutboxPlan
from .strategy_live_runtime import CodeLiveRuntime, IrEvent, IrLiveRuntime, LiveIntent, LiveRuntimeSnapshot
from .strategy_live_service import LiveInstance
from .strategy_live_store import (
    OWNERSHIP_CONFLICT_REASON,
    OwnershipReservation,
    persist_events,
    persist_intents,
    persist_ownership,
    persist_runtime_progress,
    persist_symbol_states,
    reserve_open_ownership,
)
from .strategy_runtime_observation import heartbeat, record_audit
from .strategy_runtime_state import symbols_payload as runtime_symbols_payload
from .strategy_runtime_state import write_runtime_state

logger = logging.getLogger(__name__)

LiveRuntime = IrLiveRuntime | CodeLiveRuntime

# C2：intent 因活动唯一索引冲突未落库时必须取消并禁止发单，避免“DB 无行、
# 柜台有单”导致成交无法回写；风险事件由 persist_intents 同事务的
# INTENT_ACTIVE_CONFLICT 记录，这里只补运行期取消原因/审计。
ACTIVE_CLOSE_CONFLICT = "ACTIVE_CLOSE_CONFLICT"
ACTIVE_INTENT_CONFLICT = "ACTIVE_INTENT_CONFLICT"

# 策略单走 DB outbox 时的 source/证据口径（docs/agents/order-outbox-design.md
# §22）。outbox 行与 intent/ownership 必须同一事务提交；提交后不再 direct publish。
STRATEGY_OUTBOX_SOURCE = "STRATEGY"
# ownership 预检 DB 异常的 fail-closed 证据必须在业务事务内提交，
# 不能只靠提交后 suppress 的独立审计。
AUDIT_OWNERSHIP_PRECHECK_FAILED = "strategy.ownership_precheck_failed"
RISK_OWNERSHIP_PRECHECK_FAILED = "OWNERSHIP_PRECHECK_FAILED"
OWNERSHIP_PRECHECK_FAILED_REASON = "PRECHECK_FAILED"


async def record_live_intent_skipped(
    live: LiveInstance, intent_key: str, reason: str
) -> None:
    """活动索引冲突未发单的运行期审计（风险事件已在 persist_intents 写）。"""
    detail = {
        "instance_id": live.instance_id,
        "account_id": live.account_id,
        "intent_key": intent_key,
        "cancel_reason": reason,
        "published": False,
    }
    with contextlib.suppress(Exception):
        await record_audit(
            "strategy.live_intent_conflict_skipped", "system", detail
        )


async def flush_live(
    runtime: LiveRuntime,
    live: LiveInstance,
    *,
    outbox: LiveOutboxPlan | None = None,
    locks: dict[str, asyncio.Lock],
    status: str,
) -> set[str]:
    """先把事件/intent/状态/归属落库；报单由 order_outbox 承载。

    每实例一把锁串行化 drain+snapshot+写库：并发协程若在锁外采集快照，
    旧快照可能后写覆盖新状态或把已释放 ownership 复活。``locks`` 由进程
    注入（进程持有注册表），本模块只使用不创建。

    ``outbox`` 非空（策略报单）时，ownership 预占、intent 落库、outbox
    入队与状态/ownership/progress 落库在**同一 DB 事务**完成；提交后
    由 dispatcher 投递，调用方不得再 publish。任何失败由
    ``database.session`` 整体回滚，不留下“ownership 已占、outbox 未写”
    或“intent EXECUTING、outbox 缺失”。``outbox`` 为 None 时只做运行态
    落库（信号 bar/恢复完成），不产生报单。

    返回因活动唯一索引冲突而 **未落库** 的 ``intent_key`` 集合：调用方
    必须在发单前剔除这些 intent（DB 无行就发单会导致成交无法回写）。
    其余 ``IntegrityError``（非活动索引）由 ``persist_intents`` 抛出，
    不在这里吞掉。
    """
    lock = locks.setdefault(live.instance_id, asyncio.Lock())
    skipped: set[str] = set()
    snapshot: LiveRuntimeSnapshot
    async with lock:
        if outbox is None:
            events = runtime.drain_events()
            intents = runtime.drain_intents()
            snapshot = runtime.export_snapshot()
            async with database.session() as session:
                skipped = await persist_live_rows(
                    session,
                    live,
                    events=events,
                    intents=intents,
                    snapshot=snapshot,
                )
        else:
            skipped, snapshot = await flush_live_outbox(runtime, live, outbox)
        # DB 落库后再刷新 Redis 当前态；缓存失败不影响交易。
        await write_live_runtime_state(runtime, live, snapshot, status=status)
        with contextlib.suppress(Exception):
            await heartbeat(live.instance_id)
    return skipped


async def persist_live_rows(
    session: AsyncSession,
    live: LiveInstance,
    *,
    events: Sequence[IrEvent],
    intents: Sequence[LiveIntent],
    snapshot: LiveRuntimeSnapshot,
) -> set[str]:
    """落库事件/intent/状态/ownership/progress；返回活动冲突跳过键。"""
    skipped: set[str] = set()
    if events:
        await persist_events(
            session,
            instance_id=live.instance_id,
            events=events,
            account_id=live.account_id,
        )
    if intents:
        result = await persist_intents(session, intents)
        skipped = set(result["skipped_keys"])
    # INV-O2-6：运行期已取消的 intent（DRAINING/账号切换/跳过等）
    # 不得让其未投递策略 outbox 继续被 dispatcher 投递。
    await cancel_outbox_for_terminal_intents(
        session, instance_id=live.instance_id
    )
    if snapshot.states:
        await persist_symbol_states(
            session,
            instance_id=live.instance_id,
            states=snapshot.states,
            version=snapshot.last_event_seq,
        )
    await persist_ownership(
        session,
        instance_id=live.instance_id,
        account_id=live.account_id,
        active=snapshot.ownership,
        version=snapshot.last_event_seq,
    )
    await persist_runtime_progress(
        session,
        instance_id=live.instance_id,
        last_event_seq=snapshot.last_event_seq,
        watermark=snapshot.watermark,
    )
    return skipped


async def flush_live_outbox(
    runtime: LiveRuntime,
    live: LiveInstance,
    plan: LiveOutboxPlan,
) -> tuple[set[str], LiveRuntimeSnapshot]:
    """同一事务完成 ownership 预占 + intent + outbox + 状态落库。

    - ownership 冲突 / 活动唯一索引冲突的 intent 只取消（同事务落终态），
      **不写 outbox、不发布**；
    - 每条实际 payload 写一行 outbox（``source=STRATEGY``），使用
      ``enqueue`` 返回行（幂等冲突不覆盖终态）；
    - 事务提交后不调用 ``bus.publish_order_command``，由 dispatcher 投递。
    """
    # 一般项：TTL 必须 > 0；否则 expires_at 立即过期，dispatcher
    # 永远不投递，且 intent 会一直停在 EXECUTING。事务前 fail-closed。
    ttl_seconds = int(settings.outbox_strategy_ttl_seconds)
    if ttl_seconds <= 0:
        raise ValueError(
            "OUTBOX_STRATEGY_TTL_SECONDS 必须大于 0（当前 "
            f"{ttl_seconds}）；策略单拒绝入队"
        )
    now = datetime.now()
    clock = datetime.now(UTC)
    skipped: set[str] = set()
    blocked: set[str] = set()
    async with database.session() as session:
        blocked, _ = await reserve_ownership_in_session(
            session, plan.reservations, runtime, live, now
        )
        legs = [leg for leg in plan.legs if leg.intent_key not in blocked]
        for leg in legs:
            order_id = order_id_for_payload(leg.payload)
            if order_id:
                runtime.attach_order(leg.intent_key, order_id, ts=now)
        events = runtime.drain_events()
        intents = runtime.drain_intents()
        snapshot = runtime.export_snapshot()
        if events:
            await persist_events(
                session,
                instance_id=live.instance_id,
                events=events,
                account_id=live.account_id,
            )
        if intents:
            result = await persist_intents(session, intents)
            skipped = set(result["skipped_keys"])
        if skipped:
            # 并发竞态下另一活动 intent 已占唯一索引：取消并同事务落终态，
            # 这些 intent 不得写 outbox（INV-O2-2）。
            actions = {
                intent.intent_key: intent.action for intent in runtime.intents
            }
            for intent_key in sorted(skipped):
                reason = (
                    ACTIVE_CLOSE_CONFLICT
                    if actions.get(intent_key) == "CLOSE"
                    else ACTIVE_INTENT_CONFLICT
                )
                runtime.cancel_execution(intent_key, reason, ts=now)
            extra_events = runtime.drain_events()
            if extra_events:
                await persist_events(
                    session,
                    instance_id=live.instance_id,
                    events=extra_events,
                    account_id=live.account_id,
                )
            changed = runtime.drain_intents()
            if changed:
                await persist_intents(session, changed)
            legs = [leg for leg in legs if leg.intent_key not in skipped]
            snapshot = runtime.export_snapshot()
        await enqueue_live_outbox(
            session,
            live,
            legs,
            expires_at=clock + timedelta(seconds=ttl_seconds),
            now=clock,
        )
        # INV-O2-6：同事务收敛本实例“intent 已终态”的未投递 outbox。
        await cancel_outbox_for_terminal_intents(
            session, instance_id=live.instance_id
        )
        if snapshot.states:
            await persist_symbol_states(
                session,
                instance_id=live.instance_id,
                states=snapshot.states,
                version=snapshot.last_event_seq,
            )
        await persist_ownership(
            session,
            instance_id=live.instance_id,
            account_id=live.account_id,
            active=snapshot.ownership,
            version=snapshot.last_event_seq,
        )
        await persist_runtime_progress(
            session,
            instance_id=live.instance_id,
            last_event_seq=snapshot.last_event_seq,
            watermark=snapshot.watermark,
        )
    # 冲突/跳过命令的运行期证据在事务提交后补写；ownership 预检异常的
    # 证据已在业务事务内提交（不能只依赖 suppress 的独立审计）。
    for intent_key in sorted(blocked):
        with contextlib.suppress(Exception):
            await record_audit(
                "strategy.ownership_conflict_skipped",
                "system",
                {
                    "instance_id": live.instance_id,
                    "account_id": live.account_id,
                    "intent_key": intent_key,
                    "cancel_reason": OWNERSHIP_CONFLICT_REASON,
                    "published": False,
                },
            )
    if skipped:
        actions = {
            intent.intent_key: intent.action for intent in runtime.intents
        }
        for intent_key in sorted(skipped):
            reason = (
                ACTIVE_CLOSE_CONFLICT
                if actions.get(intent_key) == "CLOSE"
                else ACTIVE_INTENT_CONFLICT
            )
            await record_live_intent_skipped(live, intent_key, reason)
    return skipped, snapshot


async def reserve_ownership_in_session(
    session: AsyncSession,
    reservations: Sequence[OwnershipReservation],
    runtime: LiveRuntime,
    live: LiveInstance,
    now: datetime,
) -> tuple[set[str], str | None]:
    """同事务 ownership 预占；返回 (冲突 intent_key, 预检异常原因)。

    预检自身 DB 异常在 savepoint 内回滚后 fail-closed：本批 OPEN 全部
    取消（同事务落终态），并在**同一事务**写 audit + P1 risk 证据
    （S3，reason=``PRECHECK_FAILED``）。证据写失败只告警：后续 intent
    落库失败会让整个事务回滚，仍然不会发单（fail-closed）。
    """
    if not reservations:
        return set(), None
    precheck_error: str | None = None
    try:
        async with session.begin_nested():
            blocked = await reserve_open_ownership(session, reservations)
    except Exception as exc:  # noqa: BLE001 - 预检失败必须 fail-closed
        logger.error(
            "实例 %s ownership 发单前预检失败，本批 OPEN 不发单：%s",
            live.instance_id,
            exc,
        )
        blocked = {item.intent_key for item in reservations}
        precheck_error = str(exc)
        detail = {
            "instance_id": live.instance_id,
            "account_id": live.account_id,
            "intent_keys": sorted(blocked),
            "error": precheck_error[:500],
            "reason": OWNERSHIP_PRECHECK_FAILED_REASON,
            "published": False,
        }
        try:
            async with session.begin_nested():
                session.add(
                    AuditLog(
                        action=AUDIT_OWNERSHIP_PRECHECK_FAILED,
                        actor="system",
                        detail=detail,
                    )
                )
                session.add(
                    RiskEvent(
                        rule=RISK_OWNERSHIP_PRECHECK_FAILED,
                        severity=RiskSeverity.HIGH,
                        instance_id=live.instance_id,
                        detail=detail,
                    )
                )
        except Exception as evidence_exc:  # noqa: BLE001 - 证据失败仍 fail-closed
            logger.error(
                "实例 %s ownership 预检失败证据写入失败（事务仍取消本批 OPEN）：%s",
                live.instance_id,
                evidence_exc,
            )
    for intent_key in sorted(blocked):
        runtime.cancel_execution(intent_key, OWNERSHIP_CONFLICT_REASON, ts=now)
    return blocked, precheck_error


async def enqueue_live_outbox(
    session: AsyncSession,
    live: LiveInstance,
    legs: Sequence[LiveOutboxLeg],
    *,
    expires_at: datetime,
    now: datetime,
) -> None:
    """每条实际 payload 写一行 outbox；行字段与 payload 同源（INV-O7）。"""
    for leg in legs:
        payload = leg.payload
        signal_id = payload.get("signal_id")
        requested_id = str(uuid4())
        row = await enqueue_order_outbox(
            outbox_id=requested_id,
            source=STRATEGY_OUTBOX_SOURCE,
            account_id=live.account_id,
            instance_id=live.instance_id,
            idempotency_key=str(payload["idempotency_key"]),
            contract=str(payload["contract"]),
            symbol=str(payload["symbol"]),
            direction=str(payload["direction"]),
            offset=str(payload["offset"]),
            quantity=Decimal(str(payload["quantity"])),
            payload=dict(payload),  # type: ignore[arg-type]
            expires_at=expires_at,
            signal_id=str(signal_id) if signal_id else None,
            batch_id=leg.batch_id,
            leg_no=leg.leg_no,
            leg_count=leg.leg_count,
            now=now,
            session=session,
        )
        if row.outbox_id != requested_id:
            # 幂等命中既有行：以返回行为准（不覆盖其状态/过期时间）。
            logger.info(
                "策略单 outbox 幂等命中既有行 instance=%s key=%s outbox_id=%s status=%s",
                live.instance_id,
                row.idempotency_key,
                row.outbox_id,
                row.status,
            )


async def write_live_runtime_state(
    runtime: LiveRuntime,
    live: LiveInstance,
    snapshot: object,
    *,
    status: str,
) -> None:
    """Redis 当前态与 DB 权威状态一致（DRAINING/阻断原因/事件 seq）。

    ``snapshot`` 为 ``LiveRuntimeSnapshot``；监控心跳与 flush 共用，
    避免两套 payload 结构漂移（状态 API ``source=redis`` 直接消费）。
    """
    if not isinstance(snapshot, LiveRuntimeSnapshot):
        return
    symbols = sorted(
        set(live.symbols)
        | {item.symbol for item in snapshot.ownership}
        | {item.symbol for item in snapshot.states}
    )
    raw_plan_source = live.spec.plan.get("source")
    plan_source: str | None = (
        raw_plan_source if isinstance(raw_plan_source, str) else None
    )
    await write_runtime_state(
        instance_id=live.instance_id,
        status=status,
        runtime_kind=live.spec.kind,
        plan_source=plan_source,
        last_event_seq=snapshot.last_event_seq,
        account_id=live.account_id,
        last_error=getattr(runtime, "live_block_reason", None),
        symbols=runtime_symbols_payload(
            snapshot,
            symbols=symbols,
            rule_ids=getattr(runtime, "rule_ids", ()),
            account_id=live.account_id,
        ),
    )
