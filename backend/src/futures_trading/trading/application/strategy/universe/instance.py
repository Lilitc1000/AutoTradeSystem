"""auto 实例 universe 状态：A 批最小创建 + ``/universe`` 与 ``/history`` 只读接口。

A 批不实现调度/边界应用/释放（B/C 批），但必须保证：

- auto 实例创建时落一行 ``strategy_instance_universes`` 初始状态（空 active、
  ``entry_blocked=true / UNIVERSE_SNAPSHOT_MISSING``、``initial_seed_allowed=true``），
  后续 C 批在此状态上做初始化/预置/应用；
- ``/universe`` 只读 DB（不实时算名单）；status/pending/exit-only/released 语义
  与 C 批一致，不从 ``subscriptions`` 反推成员；
- static/LEGACY 实例（无 auto policy）明确 422 ``UNIVERSE_NOT_APPLICABLE``；
- 所有列表按 symbol 升序（active/exit_only/staged/entered/removed/released）。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ....domain.universe import (
    DECISION_EXCLUDED,
    DECISION_MEMBER,
    REASON_MEMBER,
    REASON_REMOVED,
    UniverseError,
    auto_universe_policy,
    instance_universe_mode,
    universe_policy_hash,
)
from ....infrastructure.persistence.database import database
from ....infrastructure.persistence.models import (
    StrategyInstance,
    StrategyInstanceUniverse,
    StrategyInstanceUniverseApplication,
    StrategyInstanceUniverseRelease,
    UniverseSnapshot,
    UniverseSnapshotItem,
)
from ..contract.schema import StrategyContractError
from ..instance.query import _ensure_access, _get_instance_row
from .snapshots import load_snapshot_items

UNIVERSE_SNAPSHOT_MISSING = "UNIVERSE_SNAPSHOT_MISSING"
STATUS_UNINITIALIZED = "UNINITIALIZED"
STATUS_BLOCKED = "BLOCKED"
STATUS_STAGED = "STAGED"
STATUS_ACTIVE = "ACTIVE"
STATUS_EMPTY = "EMPTY"
APPLICATION_STATUSES = (
    "PENDING",
    "APPLIED",
    "BLOCKED_GLOBAL",
    "MISSED",
    "CANCELLED",
    "SUPERSEDED",
)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            text = item.strip()
        elif isinstance(item, dict) and isinstance(item.get("symbol"), str):
            text = str(item["symbol"]).strip()
        else:
            continue
        if text and text not in result:
            result.append(text)
    return result


def sorted_symbols(value: object) -> list[str]:
    """成员/移除列表统一按 symbol 升序；去重、忽略非法项。"""
    return sorted(_str_list(value))


async def create_instance_universe_state(
    session: AsyncSession,
    *,
    instance_id: str,
    policy: dict[str, Any],
) -> StrategyInstanceUniverse:
    """在创建 auto 实例的同一事务内落最小初始状态行（C 批起点）。"""
    normalized = dict(policy)
    row = StrategyInstanceUniverse(
        instance_id=instance_id,
        policy_hash=universe_policy_hash(normalized),
        policy=normalized,
        current_application_id=None,
        staged_application_id=None,
        initialized_at=None,
        initial_seed_allowed=True,
        active_symbols=[],
        exit_only_symbols=[],
        staged_members=[],
        staged_removed=[],
        entry_blocked=True,
        entry_blocked_reason=UNIVERSE_SNAPSHOT_MISSING,
        revision=0,
        last_evaluated_for=None,
        updated_at=_now(),
    )
    session.add(row)
    await session.flush()
    return row


def instance_universe_status(
    mode: str | None,
    state: StrategyInstanceUniverse | None,
) -> str | None:
    """实例列表 ``universe_status`` 摘要；static/LEGACY 返回 None。"""
    if mode != "auto_turnover":
        return None
    if state is None:
        return STATUS_UNINITIALIZED
    if bool(state.entry_blocked):
        return STATUS_BLOCKED
    if state.staged_application_id is not None or bool(_str_list(state.staged_members)):
        return STATUS_STAGED
    if _str_list(state.active_symbols):
        return STATUS_ACTIVE
    return STATUS_EMPTY


async def load_instance_universe_states(
    session: AsyncSession,
    instance_ids: Iterable[str],
) -> dict[str, StrategyInstanceUniverse]:
    ids = [str(item) for item in instance_ids if str(item)]
    if not ids:
        return {}
    rows = (
        (await session.execute(select(StrategyInstanceUniverse).where(StrategyInstanceUniverse.instance_id.in_(ids))))
        .scalars()
        .all()
    )
    return {str(row.instance_id): row for row in rows}


def _state_policy_hash(
    instance: StrategyInstance,
    state: StrategyInstanceUniverse | None,
) -> tuple[dict[str, Any] | None, str | None]:
    if state is not None:
        return dict(state.policy or {}), state.policy_hash
    policy = auto_universe_policy(instance.plan_snapshot)
    if policy is not None:
        return policy, universe_policy_hash(policy)
    return None, None


def _snapshot_member_payload(snapshot: UniverseSnapshot | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if snapshot is None:
        return [], []
    members = [dict(item) for item in (snapshot.members or []) if isinstance(item, dict)]
    scores = [
        {
            "symbol": str(item.get("symbol")),
            "total_turnover_yuan": item.get("total_turnover_yuan"),
            "observed_days": item.get("observed_days"),
        }
        for item in members
    ]
    return members, scores


def _exit_only_reasons(symbols: Iterable[str], items: Sequence[UniverseSnapshotItem] = ()) -> dict[str, str]:
    """exit-only 原因：优先快照 item 的排除原因码；否则 UNIVERSE_REMOVED（默认）。

    不新增数据库列：由 application 的目标/应用结果与快照 items 确定性重建，
    保证 current/pending 都带前端/审计需要的 ``exit_only_reasons``。
    """
    by_symbol: dict[str, str] = {}
    for item in items:
        symbol = str(item.symbol)
        if item.decision == DECISION_EXCLUDED and item.reason_code:
            by_symbol[symbol] = str(item.reason_code)
        elif item.decision == DECISION_MEMBER and item.reason_code == REASON_MEMBER:
            by_symbol[symbol] = REASON_REMOVED
    return {symbol: by_symbol.get(str(symbol), REASON_REMOVED) for symbol in sorted(set(str(s) for s in symbols))}


def _application_payload(
    app: StrategyInstanceUniverseApplication,
    snapshot: UniverseSnapshot | None,
    *,
    baseline_active: list[str],
    applied_mode: bool,
    items: Sequence[UniverseSnapshotItem] = (),
) -> dict[str, Any]:
    target = sorted_symbols(app.target_members)
    applied_active = sorted_symbols(app.applied_active)
    applied_exit_only = sorted_symbols(app.applied_exit_only)
    if applied_mode and applied_active:
        base = set(baseline_active)
        entered = sorted(set(applied_active) - base)
        removed = sorted(base - set(applied_active))
    else:
        base = set(baseline_active)
        entered = sorted(set(target) - base)
        removed = sorted(base - set(target))
    members, scores = _snapshot_member_payload(snapshot)
    exit_reason_symbols = applied_exit_only if applied_mode else sorted(set(baseline_active) - set(target))
    exit_reasons = _exit_only_reasons(exit_reason_symbols, items)
    payload: dict[str, Any] = {
        "id": int(app.id),
        "status": str(app.status),
        "snapshot_id": int(app.snapshot_id) if app.snapshot_id is not None else None,
        "policy_hash": app.policy_hash,
        "as_of_trading_day": _iso(app.as_of_trading_day),
        "effective_trading_day": _iso(app.effective_trading_day),
        "target_members": target,
        "deferred_members": sorted_symbols(app.deferred_members),
        "applied_active": applied_active,
        "applied_exit_only": applied_exit_only,
        "reason": app.reason,
        "error": app.error,
        "staged_at": _iso(app.staged_at),
        "applied_at": _iso(app.applied_at),
        "created_at": _iso(app.created_at),
        "members": members,
        "scores": scores,
        "entered": entered,
        "removed": removed,
        "exit_only_reasons": exit_reasons,
    }
    if snapshot is not None:
        payload["snapshot_hash"] = snapshot.snapshot_hash
        payload["catalog_digest"] = snapshot.catalog_digest
        payload["input_digest"] = snapshot.input_digest
    return payload


def _release_payload(release: StrategyInstanceUniverseRelease) -> dict[str, Any]:
    return {
        "symbol": str(release.symbol),
        "removed_effective_day": _iso(release.removed_effective_day),
        "released_at": _iso(release.released_at),
        "reason": release.reason,
    }


async def _snapshot_cache(
    session: AsyncSession,
    applications: Iterable[StrategyInstanceUniverseApplication],
) -> dict[int, UniverseSnapshot]:
    ids = {int(app.snapshot_id) for app in applications if app.snapshot_id is not None}
    if not ids:
        return {}
    rows = (await session.execute(select(UniverseSnapshot).where(UniverseSnapshot.id.in_(sorted(ids))))).scalars().all()
    return {int(row.id): row for row in rows}


async def get_instance_universe(
    instance_id: str,
    *,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """``GET /api/strategies/instances/{id}/universe`` 只读 DB 状态。"""
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        _ensure_access(instance.owner_id, owner_id, is_admin)
        mode = instance_universe_mode(instance.plan_snapshot, instance.runtime_config)
        if mode != "auto_turnover":
            raise StrategyContractError(
                422,
                "UNIVERSE_NOT_APPLICABLE",
                "该实例不是自动跟踪品种范围（universe.mode 非 auto_turnover），不适用跟踪名单",
                instance_id=instance_id,
                universe_mode=mode,
            )
        state = await session.get(StrategyInstanceUniverse, instance_id)
        applications = list(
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
        releases = list(
            (
                await session.execute(
                    select(StrategyInstanceUniverseRelease)
                    .where(StrategyInstanceUniverseRelease.instance_id == instance_id)
                    .order_by(
                        StrategyInstanceUniverseRelease.symbol.asc(),
                        StrategyInstanceUniverseRelease.removed_effective_day.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        snapshots = await _snapshot_cache(session, applications)
        items_cache: dict[int, list[UniverseSnapshotItem]] = {}

        by_id = {int(app.id): app for app in applications}
        current_app: StrategyInstanceUniverseApplication | None = None
        if state is not None and state.current_application_id is not None:
            current_app = by_id.get(int(state.current_application_id))
        if current_app is None:
            applied = [app for app in applications if app.status == "APPLIED"]
            current_app = applied[-1] if applied else None
        pending_app: StrategyInstanceUniverseApplication | None = None
        if state is not None and state.staged_application_id is not None:
            pending_app = by_id.get(int(state.staged_application_id))
        if pending_app is None:
            pending = [app for app in applications if app.status == "PENDING"]
            pending_app = pending[-1] if pending else None

        if state is not None:
            active = sorted_symbols(state.active_symbols)
            exit_only = sorted_symbols(state.exit_only_symbols)
            staged = sorted_symbols(state.staged_members)
            entry_blocked = bool(state.entry_blocked)
            blocked_reason = state.entry_blocked_reason
            revision = int(state.revision)
            last_evaluated_for = state.last_evaluated_for
            initialized_at = state.initialized_at
            initial_seed_allowed = bool(state.initial_seed_allowed)
        else:
            active = sorted_symbols(current_app.applied_active) if current_app is not None else []
            exit_only = sorted_symbols(current_app.applied_exit_only) if current_app is not None else []
            staged = sorted_symbols(pending_app.target_members) if pending_app is not None else []
            entry_blocked = current_app is None
            blocked_reason = UNIVERSE_SNAPSHOT_MISSING if current_app is None else None
            revision = 0
            last_evaluated_for = None
            initialized_at = None
            initial_seed_allowed = True

        policy, policy_hash = _state_policy_hash(instance, state)
        current_payload: dict[str, Any] | None = None
        previous_active: list[str] = []
        if current_app is not None:
            previous = [
                app
                for app in applications
                if app.status == "APPLIED"
                and app.id != current_app.id
                and (
                    current_app.effective_trading_day is None
                    or app.effective_trading_day is None
                    or app.effective_trading_day < current_app.effective_trading_day
                )
            ]
            if previous:
                previous_active = sorted_symbols(previous[-1].applied_active)
            current_snapshot_id = int(current_app.snapshot_id) if current_app.snapshot_id is not None else None
            current_items: list[UniverseSnapshotItem] = []
            if current_snapshot_id is not None:
                if current_snapshot_id not in items_cache:
                    items_cache[current_snapshot_id] = await load_snapshot_items(session, current_snapshot_id)
                current_items = items_cache[current_snapshot_id]
            current_payload = _application_payload(
                current_app,
                snapshots.get(current_snapshot_id) if current_snapshot_id is not None else None,
                baseline_active=previous_active,
                applied_mode=True,
                items=current_items,
            )
        pending_payload: dict[str, Any] | None = None
        if pending_app is not None:
            pending_snapshot_id = int(pending_app.snapshot_id) if pending_app.snapshot_id is not None else None
            pending_items: list[UniverseSnapshotItem] = []
            if pending_snapshot_id is not None:
                if pending_snapshot_id not in items_cache:
                    items_cache[pending_snapshot_id] = await load_snapshot_items(session, pending_snapshot_id)
                pending_items = items_cache[pending_snapshot_id]
            pending_payload = _application_payload(
                pending_app,
                snapshots.get(pending_snapshot_id) if pending_snapshot_id is not None else None,
                baseline_active=active,
                applied_mode=False,
                items=pending_items,
            )
        return {
            "instance_id": instance_id,
            "universe_mode": "auto_turnover",
            "policy": policy,
            "policy_hash": policy_hash,
            "active": active,
            "exit_only": exit_only,
            "staged": staged,
            "entry_blocked": entry_blocked,
            "entry_blocked_reason": blocked_reason,
            "current": current_payload,
            "pending": pending_payload,
            "released": [_release_payload(row) for row in releases],
            "subscriptions": list(instance.subscriptions or []),
            "revision": revision,
            "last_evaluated_for": _iso(last_evaluated_for),
            "initialized_at": _iso(initialized_at),
            "initial_seed_allowed": initial_seed_allowed,
        }


async def get_instance_universe_history(
    instance_id: str,
    *,
    limit: int = 50,
    owner_id: int | None = None,
    is_admin: bool = True,
) -> dict[str, Any]:
    """``GET /api/strategies/instances/{id}/universe/history`` 状态流水。"""
    if limit < 1 or limit > 200:
        raise UniverseError("INVALID_LIMIT", "limit 必须在 1..200", status_code=422, path="/limit")
    async with database.session() as session:
        instance = await _get_instance_row(session, instance_id)
        _ensure_access(instance.owner_id, owner_id, is_admin)
        mode = instance_universe_mode(instance.plan_snapshot, instance.runtime_config)
        if mode != "auto_turnover":
            raise StrategyContractError(
                422,
                "UNIVERSE_NOT_APPLICABLE",
                "该实例不是自动跟踪品种范围（universe.mode 非 auto_turnover），无跟踪名单流水",
                instance_id=instance_id,
                universe_mode=mode,
            )
        applications = list(
            (
                await session.execute(
                    select(StrategyInstanceUniverseApplication)
                    .where(StrategyInstanceUniverseApplication.instance_id == instance_id)
                    .order_by(
                        StrategyInstanceUniverseApplication.effective_trading_day.desc(),
                        StrategyInstanceUniverseApplication.id.desc(),
                    )
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        releases = list(
            (
                await session.execute(
                    select(StrategyInstanceUniverseRelease)
                    .where(StrategyInstanceUniverseRelease.instance_id == instance_id)
                    .order_by(
                        StrategyInstanceUniverseRelease.released_at.desc(),
                        StrategyInstanceUniverseRelease.symbol.asc(),
                    )
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        app_rows: list[dict[str, Any]] = []
        for app in applications:
            app_rows.append(
                {
                    "id": int(app.id),
                    "status": str(app.status),
                    "snapshot_id": int(app.snapshot_id) if app.snapshot_id is not None else None,
                    "policy_hash": app.policy_hash,
                    "as_of_trading_day": _iso(app.as_of_trading_day),
                    "effective_trading_day": _iso(app.effective_trading_day),
                    "target_members": sorted_symbols(app.target_members),
                    "deferred_members": sorted_symbols(app.deferred_members),
                    "applied_active": sorted_symbols(app.applied_active),
                    "applied_exit_only": sorted_symbols(app.applied_exit_only),
                    "reason": app.reason,
                    "error": app.error,
                    "staged_at": _iso(app.staged_at),
                    "applied_at": _iso(app.applied_at),
                    "created_at": _iso(app.created_at),
                }
            )
        return {
            "instance_id": instance_id,
            "universe_mode": "auto_turnover",
            "applications": app_rows,
            "releases": [_release_payload(row) for row in releases],
            "limit": limit,
        }


__all__ = [
    "APPLICATION_STATUSES",
    "STATUS_ACTIVE",
    "STATUS_BLOCKED",
    "STATUS_EMPTY",
    "STATUS_STAGED",
    "STATUS_UNINITIALIZED",
    "UNIVERSE_SNAPSHOT_MISSING",
    "create_instance_universe_state",
    "get_instance_universe",
    "get_instance_universe_history",
    "instance_universe_status",
    "load_instance_universe_states",
    "sorted_symbols",
]
