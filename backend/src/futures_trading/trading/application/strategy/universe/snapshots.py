"""滚动名单快照持久化/读取：幂等写入、摘要/明细/预览序列化。

- ``store_resolution`` 用 ``ON CONFLICT (policy_hash, as_of_trading_day) DO NOTHING``
  保证同一 policy/as_of 至多一份 snapshot+items；重复评估返回既有快照，不回写；
- 快照一旦写入不可变：后续数据/补数/目录变化不会更新既有行；
- snapshot 永不因实例删除级联（application 对 snapshot 的 FK 为 RESTRICT）；
- 本模块只做持久化/序列化，不评估、不调度、不写 strategy_state_events。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .....common import trading_calendar
from .....common.trading_calendar import TradingCalendarError
from ....domain.universe import (
    DECISION_EXCLUDED,
    DECISION_MEMBER,
    DECISION_NOT_CANDIDATE,
    REASON_MEMBER,
    REASON_THRESHOLD_NOT_MET,
    UniverseResolution,
    build_trading_day_window,
    decimal_str,
)
from ....infrastructure.persistence.database import database
from ....infrastructure.persistence.models import (
    UniverseSnapshot,
    UniverseSnapshotItem,
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _item_row(snapshot_id: int, item: Any) -> UniverseSnapshotItem:
    return UniverseSnapshotItem(
        snapshot_id=snapshot_id,
        symbol=item.symbol,
        name=item.name,
        eligibility_group=item.eligibility_group,
        decision=item.decision,
        reason_code=item.reason_code,
        reason_detail=item.reason_detail,
        multiplier=item.multiplier,
        observed_days=int(item.observed_days),
        total_turnover_yuan=decimal_str(item.total_turnover_yuan) if item.total_turnover_yuan is not None else None,
        avg_turnover_yuan=decimal_str(item.avg_turnover_yuan) if item.avg_turnover_yuan is not None else None,
        threshold_yuan=int(item.threshold_yuan),
        window_start=item.window_start,
        window_end=item.window_end,
        window_bars=[dict(row) for row in item.window_bars],
        input_digest=item.input_digest,
    )


async def store_resolution(
    session: AsyncSession,
    resolution: UniverseResolution,
) -> tuple[UniverseSnapshot, bool]:
    """幂等写入快照 + items；返回 ``(row, created)``（并发/重复时 created=False）。

    写入与 items 同一事务；冲突时不写 items、不更新既有行。调用方负责提交。
    """
    now = _utc_now()
    stmt = (
        pg_insert(UniverseSnapshot)
        .values(
            policy_hash=resolution.policy_hash,
            as_of_trading_day=resolution.as_of_trading_day,
            effective_trading_day=resolution.effective_trading_day,
            policy=dict(resolution.policy),
            members=[dict(item) for item in resolution.members],
            member_count=len(resolution.members),
            candidate_count=int(resolution.counts["in_selected_groups"]),
            catalog_digest=resolution.catalog_digest,
            input_digest=resolution.input_digest,
            snapshot_hash=resolution.snapshot_hash,
            evaluated_at=resolution.evaluated_at,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=["policy_hash", "as_of_trading_day"])
        .returning(UniverseSnapshot.id)
    )
    inserted_id = (await session.execute(stmt)).scalar_one_or_none()
    if inserted_id is None:
        existing = await get_snapshot_by_policy_as_of(session, resolution.policy_hash, resolution.as_of_trading_day)
        if existing is None:
            raise RuntimeError("快照冲突后未回读到既有行（并发事务未提交？）")
        return existing, False
    snapshot_id = int(inserted_id)
    session.add_all([_item_row(snapshot_id, item) for item in resolution.items])
    await session.flush()
    row = await session.get(UniverseSnapshot, snapshot_id)
    if row is None:  # 理论上不可能：同事务刚插入
        raise RuntimeError("快照写入后无法回读")
    return row, True


async def get_snapshot_by_policy_as_of(
    session: AsyncSession,
    policy_hash: str,
    as_of: date,
) -> UniverseSnapshot | None:
    row = (
        await session.execute(
            select(UniverseSnapshot).where(
                UniverseSnapshot.policy_hash == policy_hash,
                UniverseSnapshot.as_of_trading_day == as_of,
            )
        )
    ).scalar_one_or_none()
    return row


async def get_snapshot_row(session: AsyncSession, snapshot_id: int) -> UniverseSnapshot | None:
    return await session.get(UniverseSnapshot, snapshot_id)


async def load_snapshot_items(session: AsyncSession, snapshot_id: int) -> list[UniverseSnapshotItem]:
    rows = (
        (
            await session.execute(
                select(UniverseSnapshotItem)
                .where(UniverseSnapshotItem.snapshot_id == snapshot_id)
                .order_by(UniverseSnapshotItem.symbol)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def latest_snapshot_as_of(session: AsyncSession) -> date | None:
    stmt = select(UniverseSnapshot.as_of_trading_day).order_by(UniverseSnapshot.as_of_trading_day.desc()).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


async def list_snapshot_rows(
    session: AsyncSession,
    *,
    policy_hash: str | None = None,
    as_of: date | None = None,
    limit: int = 50,
) -> list[UniverseSnapshot]:
    stmt = select(UniverseSnapshot)
    if policy_hash:
        stmt = stmt.where(UniverseSnapshot.policy_hash == policy_hash)
    if as_of is not None:
        stmt = stmt.where(UniverseSnapshot.as_of_trading_day == as_of)
    stmt = stmt.order_by(UniverseSnapshot.as_of_trading_day.desc(), UniverseSnapshot.id.desc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


def snapshot_summary(row: UniverseSnapshot) -> dict[str, Any]:
    """``GET /api/universe/snapshots`` 列表项（无 items/大字段）。"""
    return {
        "id": int(row.id),
        "policy_hash": row.policy_hash,
        "as_of_trading_day": row.as_of_trading_day.isoformat(),
        "effective_trading_day": row.effective_trading_day.isoformat(),
        "member_count": int(row.member_count),
        "candidate_count": int(row.candidate_count),
        "catalog_digest": row.catalog_digest,
        "input_digest": row.input_digest,
        "snapshot_hash": row.snapshot_hash,
        "evaluated_at": _iso(row.evaluated_at),
        "created_at": _iso(row.created_at),
    }


def _window_days_for_snapshot(snapshot: Any) -> list[date] | None:
    try:
        policy = snapshot.policy if isinstance(snapshot.policy, dict) else {}
        count = int(policy.get("window_trading_days") or 0)
        if count <= 0:
            return None
        return build_trading_day_window(snapshot.as_of_trading_day, count, trading_calendar.previous_trading_day)
    except (TradingCalendarError, TypeError, ValueError):
        return None


def _missing_days_map(snapshot: Any, items: Sequence[UniverseSnapshotItem]) -> dict[str, list[str]]:
    window_days = _window_days_for_snapshot(snapshot)
    if not window_days:
        return {}
    result: dict[str, list[str]] = {}
    for item in items:
        observed = {
            str(row.get("trading_day"))
            for row in (item.window_bars or [])
            if isinstance(row, dict) and row.get("trading_day")
        }
        result[str(item.symbol)] = [day.isoformat() for day in window_days if day.isoformat() not in observed]
    return result


def _members_by_symbol(snapshot: Any) -> dict[str, dict[str, Any]]:
    return {
        str(item["symbol"]): dict(item)
        for item in (snapshot.members or [])
        if isinstance(item, dict) and item.get("symbol")
    }


def _counts_from_items(items: Sequence[UniverseSnapshotItem]) -> dict[str, int]:
    return {
        "registered": len(items),
        "in_selected_groups": sum(1 for item in items if item.decision != DECISION_NOT_CANDIDATE),
        "evaluated": sum(1 for item in items if item.reason_code in (REASON_MEMBER, REASON_THRESHOLD_NOT_MET)),
        "members": sum(1 for item in items if item.decision == DECISION_MEMBER),
        "excluded": sum(1 for item in items if item.decision == DECISION_EXCLUDED),
    }


def exclusions_from_items(
    snapshot: Any,
    items: Sequence[UniverseSnapshotItem],
    *,
    missing_days: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """从 items 重建 exclusions（按 symbol 升序；只含候选被排除者）。"""
    names = _members_by_symbol(snapshot)
    missing = missing_days if missing_days is not None else _missing_days_map(snapshot, items)
    result: list[dict[str, Any]] = []
    for item in sorted(items, key=lambda row: str(row.symbol)):
        if item.decision != DECISION_EXCLUDED:
            continue
        name = item.name or names.get(str(item.symbol), {}).get("name") or str(item.symbol)
        result.append(
            {
                "symbol": str(item.symbol),
                "name": str(name),
                "reason_code": str(item.reason_code),
                "reason_text": str(item.reason_detail or ""),
                "missing_days": list(missing.get(str(item.symbol), [])),
            }
        )
    return result


def scores_from_items(items: Sequence[UniverseSnapshotItem]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for item in sorted(items, key=lambda row: str(row.symbol)):
        if item.reason_code not in (REASON_MEMBER, REASON_THRESHOLD_NOT_MET):
            continue
        if item.total_turnover_yuan is None:
            continue
        result.append(
            {
                "symbol": str(item.symbol),
                "total_turnover_yuan": str(item.total_turnover_yuan),
                "observed_days": int(item.observed_days),
            }
        )
    return result


def preview_from_snapshot(snapshot: UniverseSnapshot, items: Sequence[UniverseSnapshotItem]) -> dict[str, Any]:
    """既有快照 → preview 同构响应（source=stored，保证预览=实际应用）。"""
    members = [dict(item) for item in (snapshot.members or []) if isinstance(item, dict)]
    counts = _counts_from_items(items)
    return {
        "policy": dict(snapshot.policy or {}),
        "policy_hash": snapshot.policy_hash,
        "as_of_trading_day": snapshot.as_of_trading_day.isoformat(),
        "effective_trading_day": snapshot.effective_trading_day.isoformat(),
        "evaluated_at": _iso(snapshot.evaluated_at),
        "catalog_digest": snapshot.catalog_digest,
        "input_digest": snapshot.input_digest,
        "snapshot_hash": snapshot.snapshot_hash,
        "source": "stored",
        "members": members,
        "exclusions": exclusions_from_items(snapshot, items),
        "counts": counts,
    }


def snapshot_detail(snapshot: UniverseSnapshot, items: Sequence[UniverseSnapshotItem]) -> dict[str, Any]:
    """``GET /api/universe/snapshots/{id}`` 明细：items/bars/scores/exclusions/members。"""
    names = _members_by_symbol(snapshot)
    missing = _missing_days_map(snapshot, items)
    item_rows: list[dict[str, Any]] = []
    bars: dict[str, list[dict[str, str]]] = {}
    for item in sorted(items, key=lambda row: str(row.symbol)):
        symbol = str(item.symbol)
        name = item.name or names.get(symbol, {}).get("name") or symbol
        window_bars = [dict(row) for row in (item.window_bars or []) if isinstance(row, dict)]
        bars[symbol] = window_bars
        item_rows.append(
            {
                "symbol": symbol,
                "name": str(name),
                "eligibility_group": item.eligibility_group,
                "decision": item.decision,
                "reason_code": item.reason_code,
                "reason_text": item.reason_detail,
                "reason_detail": item.reason_detail,
                "multiplier": decimal_str(item.multiplier) if item.multiplier is not None else None,
                "observed_days": int(item.observed_days),
                "total_turnover_yuan": item.total_turnover_yuan,
                "avg_turnover_yuan": item.avg_turnover_yuan,
                "threshold_yuan": str(item.threshold_yuan),
                "window_start_day": item.window_start.isoformat(),
                "window_end_day": item.window_end.isoformat(),
                "window_bars": window_bars,
                "input_digest": item.input_digest,
                "missing_days": list(missing.get(symbol, [])),
            }
        )
    summary = snapshot_summary(snapshot)
    summary.update(
        {
            "policy": dict(snapshot.policy or {}),
            "members": [dict(item) for item in (snapshot.members or []) if isinstance(item, dict)],
            "items": item_rows,
            "bars": bars,
            "scores": scores_from_items(items),
            "exclusions": exclusions_from_items(snapshot, items, missing_days=missing),
            "counts": _counts_from_items(items),
        }
    )
    return summary


async def list_snapshots(
    *,
    policy_hash: str | None = None,
    as_of: date | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """``GET /api/universe/snapshots``：只读历史列表（任意登录用户）。"""
    async with database.session() as session:
        rows = await list_snapshot_rows(session, policy_hash=policy_hash, as_of=as_of, limit=limit)
        return {
            "snapshots": [snapshot_summary(row) for row in rows],
            "limit": limit,
            "policy_hash": policy_hash,
            "as_of": as_of.isoformat() if as_of is not None else None,
        }


async def get_snapshot_detail(snapshot_id: int) -> dict[str, Any] | None:
    """``GET /api/universe/snapshots/{id}``：明细（items/bars/scores/exclusions）。"""
    async with database.session() as session:
        row = await get_snapshot_row(session, snapshot_id)
        if row is None:
            return None
        items = await load_snapshot_items(session, int(row.id))
        return snapshot_detail(row, items)


__all__ = [
    "exclusions_from_items",
    "get_snapshot_by_policy_as_of",
    "get_snapshot_detail",
    "get_snapshot_row",
    "latest_snapshot_as_of",
    "list_snapshot_rows",
    "list_snapshots",
    "load_snapshot_items",
    "preview_from_snapshot",
    "scores_from_items",
    "snapshot_detail",
    "snapshot_summary",
    "store_resolution",
]
