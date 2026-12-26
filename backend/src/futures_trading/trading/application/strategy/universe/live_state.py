"""C 批：auto 实例 universe 状态机（DB 权威）与 live 门禁/订阅/释放判据。

职责（设计 §4/§6/§9/§11C）：

- 从 ``strategy_instance_universes`` + applications 构造只读 ``LiveUniverse``
  （``UniverseGate`` 同时持有当前帧与已预置的待生效帧 E；不读时钟做交易决策）；
- 状态迁移（全部同事务更新 ``strategy_instance_universes`` 与
  ``strategy_instances.subscriptions``，revision 单调，CAS/行锁幂等）：
  预置确认、延迟新增、E 首根应用、cutoff 错过/全局失败阻断、初始种子应用；
- exit-only 释放判据：只按本实例 + 当前绑定 account 的 ownership / positions /
  intents / orders / outbox / 保护单判断（INV-RU-10）；不查账号级柜台持仓，
  其他策略/手工仓不阻塞。无法确认一律保留；
- 释放事务：写 release 行（唯一键幂等）、移出 exit_only、同步 subscriptions、
  revision+1。运行时随后原地丢弃该 symbol 输入/状态（不重启其他 active 品种）。

本模块不调度、不解析行情；协调器在 ``processes/strategy_core_universe.py``。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .....common import trading_calendar
from .....common.beijing_time import to_cst
from .....common.risk_severity import RiskSeverity
from .....common.trading_calendar import TradingCalendarError
from ....domain.universe import (
    REASON_REMOVED,
    GateState,
    LiveUniverse,
    UniverseGate,
)
from ....infrastructure.persistence.database import database
from ....infrastructure.persistence.models import (
    AuditLog,
    Order,
    OrderOutbox,
    Position,
    ProtectiveOrder,
    RiskEvent,
    StrategyInstance,
    StrategyInstanceUniverse,
    StrategyInstanceUniverseApplication,
    StrategyInstanceUniverseRelease,
    StrategyLog,
    StrategyOrderIntent,
    StrategyPositionOwnership,
)
from ..live.strategy_live_bar_payload import _symbol_from_contract
from .member_limit import auto_member_limit, limit_member_symbols
from .snapshots import get_snapshot_by_policy_as_of

logger = logging.getLogger("futures_trading.trading.application.strategy.universe.live_state")

# 参与 universe 应用/恢复的实例状态（DRAINING 也要维护名单/释放退出订阅）。
ACTIVE_UNIVERSE_STATUSES = ("STARTING", "RECOVERING", "RUNNING", "DRAINING")
# 与 CTP 订阅来源（strategy_contracts）一致：STOPPED 不再取 strategy demand。
SUBSCRIPTION_INSTANCE_STATUSES = ("STARTING", "RECOVERING", "RUNNING")

REASON_DATA_UNAVAILABLE = "UNIVERSE_DATA_UNAVAILABLE"
REASON_STAGING_MISSED = "UNIVERSE_STAGING_MISSED"
REASON_SYNC_REQUIRED = "UNIVERSE_SYNC_REQUIRED"
REASON_HISTORY_FAILED = "UNIVERSE_HISTORY_FAILED"
REASON_SEED_MODE = "INITIAL_SEED"

HOUR_SECONDS = 3600.0
ACTIVE_ORDER_STATUSES = ("PENDING", "SUBMITTED", "PARTIAL")
ACTIVE_INTENT_STATUSES = ("PENDING", "EXECUTING", "UNKNOWN")
ACTIVE_OUTBOX_STATUSES = ("PENDING", "CLAIMED", "PUBLISHED")
ACTIVE_PROTECTIVE_STATUSES = ("ARMED", "TRIGGERED", "EXECUTING")


# ------------------------------------------------------------------ 时间边界
def first_session_boundary(effective_day: date) -> datetime:
    """``first_session_boundary(E) = previous_trading_day(E) 21:00``（本地 naive）。

    节假日/周末由 ``trading_calendar.previous_trading_day`` 决定；夜盘/周五 21:00
    属于 E 的首个交易时段（设计 §6）。日历不可用抛 ``TradingCalendarError``。
    """
    previous = trading_calendar.previous_trading_day(effective_day)
    return datetime.combine(previous, time(21, 0))


def staging_cutoff(effective_day: date) -> datetime:
    """硬截止 = ``first_session_boundary(E) - 30min``（20:30，本地 naive）。"""
    return first_session_boundary(effective_day) - timedelta(minutes=30)


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now()


def to_utc(moment: datetime) -> datetime:
    """项目本地 naive 时间 → DB timestamptz 的 UTC aware；aware 原样转 UTC。"""
    if moment.tzinfo is None:
        return moment.astimezone().astimezone(UTC)
    return moment.astimezone(UTC)


def db_local(value: datetime | None) -> datetime | None:
    """DB timestamptz（aware）→ 本地 naive，用于与 20:30/21:00 本地边界比较。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return to_cst(value).replace(tzinfo=None)


# ------------------------------------------------------------------ 订阅派生
def instance_timeframes(instance: StrategyInstance) -> list[str]:
    """实例评估/执行周期（列表顺序 = evaluation 顺序 + execution，去重）。"""
    config: Mapping[str, Any] = instance.runtime_config if isinstance(instance.runtime_config, dict) else {}
    primary = config.get("evaluation_timeframes") or config.get("evaluation")
    execution = config.get("execution_timeframe") or config.get("execution")
    out: list[str] = []
    if isinstance(primary, list):
        out.extend(str(item) for item in primary if isinstance(item, str) and item)
    if isinstance(execution, str) and execution:
        out.append(execution)
    return list(dict.fromkeys(out))


def subscriptions_for_symbols(instance: StrategyInstance, symbols: Iterable[str]) -> list[dict[str, str]]:
    """auto 实例订阅 = (active ∪ exit_only ∪ pending additions) × (evaluation ∪ execution)。"""
    timeframes = instance_timeframes(instance)
    return [
        {"symbol": symbol, "interval": interval}
        for symbol in sorted({str(item) for item in symbols if str(item)})
        for interval in timeframes
    ]


def _sync_subscriptions(_session: AsyncSession, instance: StrategyInstance, symbols: Iterable[str]) -> bool:
    desired = subscriptions_for_symbols(instance, symbols)
    current = instance.subscriptions if isinstance(instance.subscriptions, list) else []
    if current == desired:
        return False
    instance.subscriptions = desired
    return True


# ------------------------------------------------------------------ 读取/纯构造
async def load_applications(session: AsyncSession, instance_id: str) -> list[StrategyInstanceUniverseApplication]:
    rows = (
        (
            await session.execute(
                select(StrategyInstanceUniverseApplication)
                .where(StrategyInstanceUniverseApplication.instance_id == instance_id)
                .order_by(
                    StrategyInstanceUniverseApplication.effective_trading_day.asc(),
                    StrategyInstanceUniverseApplication.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


def _sorted_symbols(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = str(item).strip() if isinstance(item, str) else ""
        if text and text not in out:
            out.append(text)
    return sorted(out)


def _current_application(
    state: StrategyInstanceUniverse, apps: Sequence[StrategyInstanceUniverseApplication]
) -> StrategyInstanceUniverseApplication | None:
    by_id = {int(app.id): app for app in apps}
    current = by_id.get(int(state.current_application_id)) if state.current_application_id is not None else None
    if current is None:
        applied = [app for app in apps if app.status == "APPLIED"]
        current = applied[-1] if applied else None
    return current


def _pending_application(
    state: StrategyInstanceUniverse, apps: Sequence[StrategyInstanceUniverseApplication]
) -> StrategyInstanceUniverseApplication | None:
    by_id = {int(app.id): app for app in apps}
    pending = by_id.get(int(state.staged_application_id)) if state.staged_application_id is not None else None
    if pending is None:
        rows = [app for app in apps if app.status == "PENDING"]
        pending = rows[-1] if rows else None
    return pending


def build_live_universe(
    state: StrategyInstanceUniverse,
    applications: Sequence[StrategyInstanceUniverseApplication],
    *,
    now: datetime | None = None,
) -> LiveUniverse:
    """从 DB 行构造只读门禁上下文（纯函数；不读写 DB）。"""
    moment = _now(now)
    current = _current_application(state, applications)
    pending = _pending_application(state, applications)

    active = _sorted_symbols(state.active_symbols)
    exit_only = _sorted_symbols(state.exit_only_symbols)
    active_set = set(active)
    exit_set = set(exit_only)

    current_day = current.effective_trading_day if current is not None else None
    frames: dict[date, GateState] = {}
    reasons = {symbol: REASON_REMOVED for symbol in exit_only}
    blocked_now = bool(state.entry_blocked)
    block_reason = state.entry_blocked_reason

    if current is not None and current_day is not None:
        frames[current_day] = GateState(
            active=frozenset(active),
            exit_only=frozenset(exit_only),
            entry_blocked=blocked_now,
            effective_trading_day=current_day,
            degraded=blocked_now,
            reason=block_reason if blocked_now else None,
            exit_only_reasons=reasons,
        )

    pending_day: date | None = None
    pending_status: str | None = None
    pending_removed: list[str] = []
    staged: set[str] = set()
    if pending is not None:
        pending_day = pending.effective_trading_day
        pending_status = str(pending.status)
        target = _sorted_symbols(pending.target_members)
        target_set = set(target)
        pending_removed = sorted(active_set - target_set)
        if pending.status == "PENDING":
            try:
                cutoff = staging_cutoff(pending.effective_trading_day)
            except TradingCalendarError:
                cutoff = None
            staging_allowed = pending.staged_at is not None or (cutoff is not None and moment < cutoff)
            if staging_allowed:
                staged = (target_set - active_set) - exit_set
                if current is None or current_day is None or pending.effective_trading_day > current_day:
                    new_exit = (active_set | exit_set) - target_set
                    frames[pending.effective_trading_day] = GateState(
                        active=frozenset(target),
                        exit_only=frozenset(new_exit),
                        entry_blocked=False,
                        effective_trading_day=pending.effective_trading_day,
                        degraded=False,
                        reason=None,
                        exit_only_reasons={symbol: REASON_REMOVED for symbol in new_exit},
                    )
            else:
                # cutoff 后仍未确认预置：E 起按全局失败处理（保留旧名单，禁全部新开）。
                blocked_now = True
                block_reason = block_reason or REASON_STAGING_MISSED
                if current is None or current_day is None or pending.effective_trading_day > current_day:
                    frames[pending.effective_trading_day] = GateState.blocked_from(
                        GateState(
                            active=frozenset(active),
                            exit_only=frozenset(exit_only),
                            effective_trading_day=current_day,
                            exit_only_reasons=reasons,
                        ),
                        pending.effective_trading_day,
                        REASON_STAGING_MISSED,
                    )
        elif pending.status in ("BLOCKED_GLOBAL", "MISSED"):
            pending_reason = str(pending.reason or pending.error or block_reason or REASON_STAGING_MISSED)
            if not blocked_now:
                blocked_now = True
                block_reason = block_reason or pending_reason
            if current is None or current_day is None or pending.effective_trading_day > current_day:
                frames[pending.effective_trading_day] = GateState.blocked_from(
                    GateState(
                        active=frozenset(active),
                        exit_only=frozenset(exit_only),
                        effective_trading_day=current_day,
                        exit_only_reasons=reasons,
                    ),
                    pending.effective_trading_day,
                    pending_reason,
                )

    staged_list = sorted(staged)
    if current is not None and current_day is not None and staged_list:
        # 当前帧（E 前）携带待生效 staged：SDK membership().staged / instruments 可见；
        # 已生效的 E 帧 staged 为空（staged 已成为 active），边界语义不变。
        frames[current_day] = replace(frames[current_day], staged=frozenset(staged_list))
    elif current is None and staged_list and pending_day is not None:
        # 新实例尚无当前生效帧（current is None）：E 前另建预置帧承载 staged，
        # SDK 初始 membership/instruments 可见待纳入成员，active 不提前变成未来 target；
        # effective_trading_day=None 表示尚无生效名单（E 首根起按 E 帧生效）。
        try:
            pre_pending_day = trading_calendar.previous_trading_day(pending_day)
        except TradingCalendarError:
            pre_pending_day = pending_day - timedelta(days=1)
        frames[pre_pending_day] = GateState(
            active=frozenset(active),
            exit_only=frozenset(exit_only),
            entry_blocked=blocked_now,
            effective_trading_day=None,
            degraded=blocked_now,
            reason=block_reason if blocked_now else None,
            staged=frozenset(staged_list),
            exit_only_reasons=reasons,
        )
    subscribed = sorted(active_set | exit_set | staged)
    gate = UniverseGate(frames) if frames else UniverseGate({})
    return LiveUniverse(
        gate=gate,
        subscribed=tuple(subscribed),
        current_effective_day=current_day,
        pending_effective_day=pending_day,
        pending_removed=tuple(pending_removed),
        pending_status=pending_status,
        block_now=blocked_now,
        block_reason=block_reason,
        revision=int(state.revision or 0),
        active=frozenset(active),
        exit_only=frozenset(exit_only),
        staged=frozenset(staged_list),
    )


def pending_addition_symbols(
    state: StrategyInstanceUniverse,
    applications: Sequence[StrategyInstanceUniverseApplication],
) -> set[str]:
    """PENDING 目标里尚未在 active/exit-only 的成员（提前订阅/当前帧 staged 集合）。"""
    pending = _pending_application(state, applications)
    if pending is None or pending.status != "PENDING":
        return set()
    active = set(_sorted_symbols(state.active_symbols))
    exit_only = set(_sorted_symbols(state.exit_only_symbols))
    return set(_sorted_symbols(pending.target_members)) - active - exit_only


def current_exit_only_start_day(
    applications: Sequence[StrategyInstanceUniverseApplication],
    symbol: str,
    fallback_day: date,
) -> date:
    """该 symbol 当前 exit-only 状态的最初移出生效日（供 release 幂等键/审计）。"""
    ordered = sorted(
        [app for app in applications if app.status == "APPLIED"],
        key=lambda app: (app.effective_trading_day, int(app.id)),
    )
    start: date | None = None
    for app in ordered:
        active = symbol in set(_sorted_symbols(app.applied_active))
        exit_only = symbol in set(_sorted_symbols(app.applied_exit_only))
        if active:
            start = None
        elif exit_only and start is None:
            start = app.effective_trading_day
    return start or fallback_day


async def load_live_universe(instance_id: str, *, now: datetime | None = None) -> LiveUniverse | None:
    """读 DB 构造 ``LiveUniverse``；无状态行返回 None（调用方 fail-closed）。"""
    async with database.session() as session:
        state = await session.get(StrategyInstanceUniverse, instance_id)
        if state is None:
            return None
        applications = await load_applications(session, instance_id)
        return build_live_universe(state, applications, now=now)


async def load_universe_signature(instance_id: str) -> tuple[object, ...] | None:
    """supervisor 判定“需要重启预置”的轻量签名（不读行情/不构造 gate）。

    仅 pending 状态、待生效目标成员、阻断标志变化才需要重启；E 应用/释放等
    运行中原地生效的状态变化不会触发重启。
    """
    async with database.session() as session:
        state = await session.get(StrategyInstanceUniverse, instance_id)
        if state is None:
            return None
        applications = await load_applications(session, instance_id)
        pending = _pending_application(state, applications)
        target = tuple(_sorted_symbols(pending.target_members)) if pending is not None else ()
        return (
            int(pending.id) if pending is not None else None,
            str(pending.status) if pending is not None else None,
            target,
            bool(state.entry_blocked),
            str(state.entry_blocked_reason or ""),
        )


# ------------------------------------------------------------------ 审计/日志（同事务）
def _audit(session: AsyncSession, action: str, detail: dict[str, Any], *, actor: str = "system") -> None:
    session.add(AuditLog(action=action, actor=actor, detail=dict(detail)))


def _log(session: AsyncSession, instance_id: str, message: str, level: str = "INFO") -> None:
    session.add(StrategyLog(instance_id=instance_id, level=level, message=message, ts=datetime.now(UTC)))


def _risk(session: AsyncSession, rule: str, severity: RiskSeverity, instance_id: str, detail: dict[str, Any]) -> None:
    session.add(RiskEvent(rule=rule, severity=severity, instance_id=instance_id, detail=dict(detail)))


# ------------------------------------------------------------------ 状态迁移（行锁 / CAS）
async def _lock_state(session: AsyncSession, instance_id: str) -> StrategyInstanceUniverse | None:
    return await session.get(StrategyInstanceUniverse, instance_id, with_for_update=True)


async def _lock_instance(session: AsyncSession, instance_id: str) -> StrategyInstance | None:
    return (
        await session.execute(
            select(StrategyInstance).where(StrategyInstance.instance_id == instance_id).with_for_update()
        )
    ).scalar_one_or_none()


def _mark_staged_fields(
    _state: StrategyInstanceUniverse,
    *,
    app: StrategyInstanceUniverseApplication,
    active: set[str],
    exit_only: set[str],
) -> tuple[list[str], list[str]]:
    target = set(_sorted_symbols(app.target_members))
    staged_members = sorted((target - active) - exit_only)
    staged_removed = sorted(active - target)
    return staged_members, staged_removed


async def apply_application_locked(
    session: AsyncSession,
    instance: StrategyInstance,
    state: StrategyInstanceUniverse,
    app: StrategyInstanceUniverseApplication,
    *,
    now: datetime,
    mode: str = "boundary",
) -> bool:
    """PENDING → APPLIED（原子替换 active/exit_only 并同步订阅）。调用方已持有行锁。"""
    if app.status != "PENDING":
        return False
    target = _sorted_symbols(app.target_members)
    previous_active = set(_sorted_symbols(state.active_symbols))
    previous_exit = set(_sorted_symbols(state.exit_only_symbols))
    new_exit = sorted((previous_active | previous_exit) - set(target))
    app.status = "APPLIED"
    app.applied_at = to_utc(now)
    app.applied_active = target
    app.applied_exit_only = new_exit
    app.reason = mode if mode != "boundary" else app.reason
    app.error = None
    state.active_symbols = target
    state.exit_only_symbols = new_exit
    state.current_application_id = int(app.id)
    state.staged_application_id = None
    state.staged_members = []
    state.staged_removed = []
    state.initialized_at = state.initialized_at or to_utc(now)
    state.initial_seed_allowed = False
    state.entry_blocked = False
    state.entry_blocked_reason = None
    state.last_evaluated_for = app.as_of_trading_day
    state.revision = int(state.revision or 0) + 1
    state.updated_at = to_utc(now)
    _sync_subscriptions(session, instance, set(target) | set(new_exit))
    detail = {
        "instance_id": instance.instance_id,
        "account_id": instance.account_id,
        "application_id": int(app.id),
        "snapshot_id": int(app.snapshot_id) if app.snapshot_id is not None else None,
        "effective_trading_day": app.effective_trading_day.isoformat(),
        "active": target,
        "exit_only": new_exit,
        "entered": sorted(set(target) - previous_active),
        "removed": sorted(previous_active - set(target)),
        "mode": mode,
    }
    _audit(session, "universe.application.applied", detail)
    _log(
        session,
        instance.instance_id,
        f"跟踪名单已生效（{app.effective_trading_day.isoformat()}）："
        f"生效 {len(target)} 个，仅平仓 {len(new_exit)} 个" + ("（初始名单）" if mode == "initial_seed" else ""),
        "INFO",
    )
    return True


async def mark_application_blocked_locked(
    session: AsyncSession,
    instance: StrategyInstance,
    state: StrategyInstanceUniverse,
    app: StrategyInstanceUniverseApplication | None,
    *,
    effective_day: date,
    status: str,
    reason: str,
    now: datetime,
    as_of_day: date | None = None,
    snapshot_id: int | None = None,
    error: str | None = None,
    severity: RiskSeverity = RiskSeverity.HIGH,
) -> StrategyInstanceUniverseApplication:
    """进入全局 blocked/missed：保留旧成员/旧订阅，否定全部新开仓；清预置。

    ``app`` 为空时新建应用行（同一 E 唯一）；已有 ``PENDING`` 则 CAS 迁移；
    已是 BLOCKED_GLOBAL/MISSED 且原因相同则不重复写审计/风险。
    """
    previous_status = str(app.status) if app is not None else None
    previous_reason = (app.reason or app.error) if app is not None else None
    previous_blocked = bool(state.entry_blocked)
    previous_reason_state = state.entry_blocked_reason
    changed = False
    if app is None:
        app = StrategyInstanceUniverseApplication(
            instance_id=instance.instance_id,
            snapshot_id=snapshot_id,
            policy_hash=state.policy_hash,
            as_of_trading_day=as_of_day or effective_day,
            effective_trading_day=effective_day,
            status=status,
            target_members=[],
            deferred_members=[],
            applied_active=[],
            applied_exit_only=[],
            reason=reason,
            error=error,
            created_at=to_utc(now),
        )
        session.add(app)
        await session.flush()
        changed = True
    else:
        if app.status == "APPLIED":
            # 已应用的行不回写为 blocked；保留历史（新 E 另建 blocked 行）。
            return app
        if (
            app.status != status
            or (app.reason or app.error) != reason
            or (app.snapshot_id is not None and snapshot_id is None)
        ):
            app.status = status
            app.reason = reason
            app.error = error
            if snapshot_id is not None:
                app.snapshot_id = snapshot_id
            changed = True
    if (
        state.staged_application_id is not None
        or state.staged_members
        or state.staged_removed
        or not state.entry_blocked
    ):
        # blocked/missed 不是待生效预置：清空 staged_application_id（应用行保留在 history）。
        state.staged_application_id = None
        state.staged_members = []
        state.staged_removed = []
        state.entry_blocked = True
        state.entry_blocked_reason = reason
        state.initial_seed_allowed = False
        state.last_evaluated_for = as_of_day or state.last_evaluated_for
        state.revision = int(state.revision or 0) + 1
        state.updated_at = to_utc(now)
        changed = True
    # 保持旧成员/旧订阅（不释放任何持仓符号，不取消订阅）。
    _sync_subscriptions(
        session, instance, set(_sorted_symbols(state.active_symbols)) | set(_sorted_symbols(state.exit_only_symbols))
    )
    if changed and (previous_status != status or previous_reason != reason or not previous_blocked):
        detail = {
            "instance_id": instance.instance_id,
            "account_id": instance.account_id,
            "application_id": int(app.id),
            "effective_trading_day": effective_day.isoformat(),
            "status": status,
            "reason": reason,
            "previous_reason": previous_reason_state if previous_blocked else None,
        }
        action = "universe.application.missed" if status == "MISSED" else "universe.application.blocked"
        _audit(session, action, detail)
        _log(
            session,
            instance.instance_id,
            f"跟踪名单本次评估未生效（{effective_day.isoformat()}）：保留旧名单并暂停全部新开仓（{reason}）",
            "WARNING",
        )
        _risk(session, reason, severity, instance.instance_id, detail)
    return app


async def confirm_staged(instance_id: str, *, now: datetime | None = None) -> tuple[bool, LiveUniverse | None]:
    """任务预置完成后确认 ``staged_at``（只允许 cutoff 前；cutoff 后不确认）。

    返回 ``(ok, universe)``：ok=False 表示存在未确认的 PENDING 且已过 cutoff
    （调用方不得进入 RUNNING，由协调器转 MISSED/blocked）。
    """
    moment = _now(now)
    async with database.session() as session:
        state = await _lock_state(session, instance_id)
        if state is None:
            return False, None
        instance = await _lock_instance(session, instance_id)
        apps = await load_applications(session, instance_id)
        pending = _pending_application(state, apps)
        if pending is None or pending.status != "PENDING":
            if instance is None:
                return False, None
            return True, build_live_universe(state, apps, now=moment)
        try:
            cutoff = staging_cutoff(pending.effective_trading_day)
        except TradingCalendarError:
            return False, (build_live_universe(state, apps, now=moment) if instance is not None else None)
        if pending.staged_at is None:
            if moment >= cutoff:
                return False, (build_live_universe(state, apps, now=moment) if instance is not None else None)
            pending.staged_at = to_utc(moment)
            state.revision = int(state.revision or 0) + 1
            state.updated_at = to_utc(moment)
            _audit(
                session,
                "universe.application.staged",
                {
                    "instance_id": instance_id,
                    "application_id": int(pending.id),
                    "effective_trading_day": pending.effective_trading_day.isoformat(),
                    "staged_at": moment.isoformat(),
                    "target_members": _sorted_symbols(pending.target_members),
                    "deferred_members": _sorted_symbols(pending.deferred_members),
                },
            )
            if instance is not None:
                _log(
                    session,
                    instance_id,
                    f"下一交易日（{pending.effective_trading_day.isoformat()}）名单已预置完成，等待生效",
                    "INFO",
                )
        if instance is None:
            return False, None
        return True, build_live_universe(state, apps, now=moment)


async def defer_pending_symbols(
    instance_id: str,
    symbols: Iterable[str],
    *,
    now: datetime | None = None,
) -> LiveUniverse | None:
    """新增符号预热/历史失败：仅取消该符号本次纳入（ADD_DEFERRED），重算 staged/订阅。

    幂等：已 deferred 或已不在 target_members 的符号不重复写审计/revision。
    """
    moment = _now(now)
    wanted = {str(item) for item in symbols if str(item)}
    if not wanted:
        return await load_live_universe(instance_id, now=moment)
    async with database.session() as session:
        state = await _lock_state(session, instance_id)
        if state is None:
            return None
        instance = await _lock_instance(session, instance_id)
        apps = await load_applications(session, instance_id)
        pending = _pending_application(state, apps)
        if pending is None or pending.status != "PENDING":
            return build_live_universe(state, apps, now=moment)
        target = _sorted_symbols(pending.target_members)
        deferred = _sorted_symbols(pending.deferred_members)
        removed = [symbol for symbol in sorted(wanted) if symbol in target]
        newly_deferred = [symbol for symbol in sorted(wanted) if symbol not in deferred]
        if not removed and not newly_deferred:
            return build_live_universe(state, apps, now=moment)
        pending.target_members = [symbol for symbol in target if symbol not in wanted]
        pending.deferred_members = sorted(set(deferred) | set(newly_deferred))
        if instance is not None:
            active = set(_sorted_symbols(state.active_symbols))
            exit_only = set(_sorted_symbols(state.exit_only_symbols))
            staged_members, staged_removed = _mark_staged_fields(state, app=pending, active=active, exit_only=exit_only)
            state.staged_members = staged_members
            state.staged_removed = staged_removed
            state.staged_application_id = int(pending.id)
            state.revision = int(state.revision or 0) + 1
            state.updated_at = to_utc(moment)
            _sync_subscriptions(session, instance, active | exit_only | set(staged_members))
            _audit(
                session,
                "universe.application.deferred",
                {
                    "instance_id": instance_id,
                    "application_id": int(pending.id),
                    "effective_trading_day": pending.effective_trading_day.isoformat(),
                    "symbols": newly_deferred,
                    "deferred_members": _sorted_symbols(pending.deferred_members),
                    "target_members": _sorted_symbols(pending.target_members),
                },
            )
            _log(
                session,
                instance_id,
                f"新增品种预热/历史失败，本次不纳入：{','.join(newly_deferred)}",
                "WARNING",
            )
        return build_live_universe(state, apps, now=moment)


async def apply_due_universe(
    instance_id: str,
    *,
    now: datetime | None = None,
    trading_day: date | None = None,
) -> bool:
    """把 E <= 当前交易日 的 PENDING 应用（staged_at<cutoff）或转 MISSED+blocked。

    幂等/CAS：行锁 + status 复核；重复调用无副作用。E > today 的 PENDING 保留。
    """
    moment = _now(now)
    day = trading_day if trading_day is not None else trading_calendar.trading_day_of(moment)
    changed = False
    async with database.session() as session:
        state = await _lock_state(session, instance_id)
        if state is None:
            return False
        instance = await _lock_instance(session, instance_id)
        if instance is None:
            return False
        apps = await load_applications(session, instance_id)
        due = sorted(
            [app for app in apps if app.status == "PENDING" and app.effective_trading_day <= day],
            key=lambda app: (app.effective_trading_day, int(app.id)),
        )
        for app in due:
            try:
                cutoff = staging_cutoff(app.effective_trading_day)
            except TradingCalendarError:
                cutoff = None
            if app.staged_at is not None and cutoff is not None and (db_local(app.staged_at) or cutoff) < cutoff:
                if await apply_application_locked(session, instance, state, app, now=moment):
                    changed = True
            else:
                await mark_application_blocked_locked(
                    session,
                    instance,
                    state,
                    app,
                    effective_day=app.effective_trading_day,
                    status="MISSED",
                    reason=REASON_STAGING_MISSED,
                    now=moment,
                    as_of_day=app.as_of_trading_day,
                    snapshot_id=int(app.snapshot_id) if app.snapshot_id is not None else None,
                )
                changed = True
    return changed


async def restore_initial_seed(
    instance_id: str,
    *,
    now: datetime | None = None,
    trading_day: date | None = None,
) -> bool:
    """新实例初始化捷径：仅 ``current_application_id IS NULL AND initial_seed_allowed``。

    存在 E==今天 且 as_of==previous_trading_day(E) 的已存快照时：把该 E 的 PENDING
    （如有）推进为 APPLIED，否则新建 APPLICATION 并作为初始生效名单。首次应用后
    ``initial_seed_allowed=false``；已有 BLOCKED_GLOBAL/MISSED 行不得走捷径。
    """
    moment = _now(now)
    day = trading_day if trading_day is not None else trading_calendar.trading_day_of(moment)
    async with database.session() as session:
        state = await _lock_state(session, instance_id)
        if state is None:
            return False
        instance = await _lock_instance(session, instance_id)
        if instance is None:
            return False
        if state.current_application_id is not None or not bool(state.initial_seed_allowed):
            return False
        member_limit = await auto_member_limit(instance.owner_id)
        apps = await load_applications(session, instance_id)
        today_apps = [app for app in apps if app.effective_trading_day == day]
        for existing in today_apps:
            if existing.status in ("BLOCKED_GLOBAL", "MISSED", "CANCELLED", "SUPERSEDED"):
                return False
            if existing.status == "APPLIED":
                # 崩溃窗口恢复：application 已 APPLIED 但 state 未指向（同事务应避免）。
                target = _sorted_symbols(existing.applied_active) or _sorted_symbols(existing.target_members)
                state.active_symbols = target
                state.exit_only_symbols = _sorted_symbols(existing.applied_exit_only)
                state.current_application_id = int(existing.id)
                state.staged_application_id = None
                state.staged_members = []
                state.staged_removed = []
                state.initialized_at = state.initialized_at or (existing.applied_at or to_utc(moment))
                state.initial_seed_allowed = False
                state.entry_blocked = False
                state.entry_blocked_reason = None
                state.last_evaluated_for = existing.as_of_trading_day
                state.revision = int(state.revision or 0) + 1
                state.updated_at = to_utc(moment)
                _sync_subscriptions(session, instance, set(target) | set(state.exit_only_symbols))
                return True
        try:
            previous = trading_calendar.previous_trading_day(day)
        except TradingCalendarError:
            return False
        snapshot = (
            await session.execute(
                select(StrategyInstanceUniverseApplication).where(
                    StrategyInstanceUniverseApplication.instance_id == instance_id,
                    StrategyInstanceUniverseApplication.effective_trading_day == day,
                    StrategyInstanceUniverseApplication.status == "PENDING",
                )
            )
        ).scalar_one_or_none()
        if snapshot is not None:
            # E==今天 的 PENDING（若存在）直接推进为 APPLIED（初始化例外，不要求 staged_at）。
            members = _sorted_symbols(snapshot.target_members)
            snapshot.applied_active = members
            snapshot.applied_exit_only = []
            snapshot.applied_at = to_utc(moment)
            snapshot.reason = REASON_SEED_MODE
            snapshot.error = None
            state.active_symbols = members
            state.exit_only_symbols = []
            state.current_application_id = int(snapshot.id)
            state.staged_application_id = None
            state.staged_members = []
            state.staged_removed = []
            state.initialized_at = to_utc(moment)
            state.initial_seed_allowed = False
            state.entry_blocked = False
            state.entry_blocked_reason = None
            state.last_evaluated_for = snapshot.as_of_trading_day
            state.revision = int(state.revision or 0) + 1
            state.updated_at = to_utc(moment)
            snapshot.status = "APPLIED"
            _sync_subscriptions(session, instance, set(members))
            _audit(
                session,
                "universe.application.applied",
                {
                    "instance_id": instance_id,
                    "account_id": instance.account_id,
                    "application_id": int(snapshot.id),
                    "effective_trading_day": day.isoformat(),
                    "active": members,
                    "mode": REASON_SEED_MODE,
                },
            )
            _log(session, instance_id, f"初始跟踪名单已生效（{day.isoformat()}）：{len(members)} 个品种", "INFO")
            return True
        # 无同 E 的 PENDING：按 (policy_hash, as_of=prev) 找已存快照新建初始 APPLICATION。
        row = await get_snapshot_by_policy_as_of(session, state.policy_hash, previous)
        if row is None or row.effective_trading_day != day:
            return False
        ranked_members = [item for item in (row.members or []) if isinstance(item, dict)]
        members = _sorted_symbols(limit_member_symbols(ranked_members, member_limit))
        app = StrategyInstanceUniverseApplication(
            instance_id=instance_id,
            snapshot_id=int(row.id),
            policy_hash=state.policy_hash,
            as_of_trading_day=previous,
            effective_trading_day=day,
            status="PENDING",
            target_members=members,
            deferred_members=[],
            applied_active=[],
            applied_exit_only=[],
            reason=REASON_SEED_MODE,
            created_at=to_utc(moment),
        )
        session.add(app)
        await session.flush()
        state.staged_application_id = int(app.id)
        state.staged_members = sorted(set(members) - set(_sorted_symbols(state.exit_only_symbols)))
        state.staged_removed = []
        await apply_application_locked(session, instance, state, app, now=moment, mode=REASON_SEED_MODE)
        return True


# ------------------------------------------------------------------ exit-only 释放（INV-RU-10）
async def exit_only_release_blockers(
    session: AsyncSession,
    *,
    instance_id: str,
    account_id: int | None,
    symbol: str,
) -> list[str]:
    """本实例 + 当前绑定 account 的该 symbol 释放阻塞项；任一未知抛异常由调用方保留。"""
    reasons: list[str] = []
    # 待生效目标重新纳入该 symbol：不得释放/丢弃运行态，否则 E 首根起缺 bar/指标预热。
    state = await session.get(StrategyInstanceUniverse, instance_id)
    if state is not None:
        applications = await load_applications(session, instance_id)
        pending = _pending_application(state, applications)
        if (
            pending is not None
            and pending.status == "PENDING"
            and symbol in set(_sorted_symbols(pending.target_members))
        ):
            reasons.append("PENDING_REENTRY")
    account_clause = (
        or_(StrategyPositionOwnership.account_id == int(account_id), StrategyPositionOwnership.account_id.is_(None))
        if account_id is not None
        else StrategyPositionOwnership.account_id.is_(None)
    )
    ownership_rows = (
        (
            await session.execute(
                select(StrategyPositionOwnership.id).where(
                    StrategyPositionOwnership.instance_id == instance_id,
                    StrategyPositionOwnership.symbol == symbol,
                    StrategyPositionOwnership.released_at.is_(None),
                    account_clause,
                )
            )
        )
        .scalars()
        .all()
    )
    if ownership_rows:
        reasons.append("OWNERSHIP_ACTIVE")

    # 本实例持仓投影（positions 只按合约存；无法归属到具体 symbol 的正仓一律 fail-closed）。
    position_rows = (
        await session.execute(
            select(Position.contract, Position.quantity).where(
                Position.instance_id == instance_id,
                Position.quantity > 0,
            )
        )
    ).all()
    for contract, _quantity in position_rows:
        mapped = _symbol_from_contract(contract)
        if mapped == symbol:
            reasons.append("POSITION_OPEN")
        elif not mapped:
            reasons.append("POSITION_UNMAPPED")

    intent_stmt = select(StrategyOrderIntent.id).where(
        StrategyOrderIntent.instance_id == instance_id,
        StrategyOrderIntent.symbol == symbol,
        StrategyOrderIntent.status.in_(ACTIVE_INTENT_STATUSES),
    )
    if account_id is not None:
        intent_stmt = intent_stmt.where(
            or_(StrategyOrderIntent.account_id == int(account_id), StrategyOrderIntent.account_id.is_(None))
        )
    if (await session.execute(intent_stmt.limit(1))).first() is not None:
        reasons.append("INTENT_ACTIVE")

    order_stmt = select(Order.id).where(
        Order.instance_id == instance_id,
        Order.symbol == symbol,
        Order.status.in_(ACTIVE_ORDER_STATUSES),
    )
    if account_id is not None:
        order_stmt = order_stmt.where(or_(Order.account_id == int(account_id), Order.account_id.is_(None)))
    if (await session.execute(order_stmt.limit(1))).first() is not None:
        reasons.append("ORDER_ACTIVE")

    outbox_stmt = select(OrderOutbox.id).where(
        OrderOutbox.instance_id == instance_id,
        OrderOutbox.symbol == symbol,
        OrderOutbox.status.in_(ACTIVE_OUTBOX_STATUSES),
    )
    if account_id is not None:
        outbox_stmt = outbox_stmt.where(
            or_(OrderOutbox.account_id == int(account_id), OrderOutbox.account_id.is_(None))
        )
    if (await session.execute(outbox_stmt.limit(1))).first() is not None:
        reasons.append("OUTBOX_ACTIVE")

    protective_stmt = select(ProtectiveOrder.id).where(
        ProtectiveOrder.instance_id == instance_id,
        ProtectiveOrder.symbol == symbol,
        ProtectiveOrder.status.in_(ACTIVE_PROTECTIVE_STATUSES),
    )
    if account_id is not None:
        protective_stmt = protective_stmt.where(ProtectiveOrder.account_id == int(account_id))
    if (await session.execute(protective_stmt.limit(1))).first() is not None:
        reasons.append("PROTECTIVE_ACTIVE")
    return reasons


async def release_exit_only_symbols(
    instance_id: str,
    account_id: int | None,
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """检查并释放可释放的 exit-only 符号（单事务、幂等）；返回本次释放明细。

    任一检查异常/未知 → 保留该符号（下轮重试）；不要求账号级柜台持仓为零，
    也不把其他策略/手工仓当成本实例已清仓证据。
    """
    moment = _now(now)
    released: list[dict[str, Any]] = []
    async with database.session() as session:
        state = await _lock_state(session, instance_id)
        if state is None:
            return []
        instance = await _lock_instance(session, instance_id)
        if instance is None:
            return []
        exit_only = _sorted_symbols(state.exit_only_symbols)
        if not exit_only:
            return []
        apps = await load_applications(session, instance_id)
        current = _current_application(state, apps)
        try:
            fallback_day = trading_calendar.trading_day_of(moment)
        except TradingCalendarError:
            fallback_day = moment.date()
        current_day = current.effective_trading_day if current is not None else fallback_day
        pending_additions = pending_addition_symbols(state, apps)
        remaining = list(exit_only)
        for symbol in exit_only:
            try:
                blockers = await exit_only_release_blockers(
                    session, instance_id=instance_id, account_id=account_id, symbol=symbol
                )
            except Exception:
                logger.exception("exit-only 释放检查不可确认：instance=%s symbol=%s（保留订阅）", instance_id, symbol)
                continue
            if blockers:
                continue
            removed_day = current_exit_only_start_day(apps, symbol, current_day)
            stmt = (
                pg_insert(StrategyInstanceUniverseRelease)
                .values(
                    instance_id=instance_id,
                    symbol=symbol,
                    removed_effective_day=removed_day,
                    released_at=to_utc(moment),
                    reason=REASON_REMOVED,
                )
                .on_conflict_do_nothing(index_elements=["instance_id", "symbol", "removed_effective_day"])
            )
            await session.execute(stmt)
            remaining.remove(symbol)
            released.append(
                {
                    "symbol": symbol,
                    "removed_effective_day": removed_day.isoformat(),
                    "released_at": moment.isoformat(),
                    "reason": REASON_REMOVED,
                }
            )
        if released:
            state.exit_only_symbols = remaining
            state.revision = int(state.revision or 0) + 1
            state.updated_at = to_utc(moment)
            _sync_subscriptions(
                session,
                instance,
                set(_sorted_symbols(state.active_symbols)) | set(remaining) | pending_additions,
            )
            symbols = [row["symbol"] for row in released]
            detail = {
                "instance_id": instance_id,
                "account_id": account_id,
                "application_id": int(state.current_application_id)
                if state.current_application_id is not None
                else None,
                "effective_trading_day": str(released[0]["removed_effective_day"]),
                "removed_effective_days": {str(row["symbol"]): str(row["removed_effective_day"]) for row in released},
                "symbols": symbols,
                "revision": int(state.revision),
            }
            _audit(session, "universe.application.released", detail)
            _audit(session, "strategy.universe.released", detail)
            _log(
                session,
                instance_id,
                f"仅平仓品种已清仓且无活动订单/保护单，释放行情订阅：{','.join(symbols)}",
                "INFO",
            )
    return released


__all__ = [
    "ACTIVE_UNIVERSE_STATUSES",
    "REASON_DATA_UNAVAILABLE",
    "REASON_HISTORY_FAILED",
    "REASON_SEED_MODE",
    "REASON_STAGING_MISSED",
    "REASON_SYNC_REQUIRED",
    "SUBSCRIPTION_INSTANCE_STATUSES",
    "apply_application_locked",
    "apply_due_universe",
    "build_live_universe",
    "current_exit_only_start_day",
    "db_local",
    "confirm_staged",
    "defer_pending_symbols",
    "exit_only_release_blockers",
    "first_session_boundary",
    "instance_timeframes",
    "load_applications",
    "load_live_universe",
    "load_universe_signature",
    "mark_application_blocked_locked",
    "pending_addition_symbols",
    "release_exit_only_symbols",
    "restore_initial_seed",
    "staging_cutoff",
    "subscriptions_for_symbols",
    "to_utc",
]
