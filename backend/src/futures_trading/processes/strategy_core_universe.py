"""滚动名单 live 协调器 + supervisor universe 生命周期 mixin（C 批，无新 compose 服务）。

每日评估（设计 §6）：

1. 读 ``DATA_ROOT/universe/maintenance_finalized.json``（maintenance finalize/build
   成功后的原子水位）；仅当 ``marker.trading_day == trading_day_of(now)`` 且已收盘才评估；
   无 marker/旧 marker/周末绝不拿旧数据当今日；
2. 枚举 auto 实例/策略版本的不同 ``policy_hash``，对当日 ``as_of`` 调共享 strict
   resolver，幂等写 snapshot（同一 ``(policy_hash, as_of)`` 复用既有快照）；
3. 对每个 active auto 实例维护 ``effective = next_trading_day(as_of)`` 的 application：
   16:35 目标 / 20:30 硬截止 / 21:00 生效；cutoff 前 ``PENDING`` 并扩展订阅、预置；
   cutoff 后未确认预置 → ``MISSED``/``BLOCKED_GLOBAL``，保留旧成员并全局禁新开；
4. 初始种子：新实例（未应用过、未在边界失败）可用 E==today 的已存 READY 快照作为
   初始生效名单；blocked/missed 后不得再用捷径；
5. 写 audit / strategy_logs / risk_events（按 (instance,E,code) 去重到状态迁移）；
   supervisor 每 2s 检测 pending/block 签名变化 → 优雅重启实例任务完成预置/解除预置。

本模块不实现任何交易下单逻辑；门禁由 UniverseGate + live runtime 执行。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import replace as dataclass_replace
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from ..common.instrument_registry import get_instrument
from ..common.risk_severity import RiskSeverity
from ..common.trading_calendar import (
    TradingCalendarError,
    next_trading_day,
    previous_trading_day,
    trading_day_of,
)
from ..trading.application.strategy import log_message
from ..trading.application.strategy.live.strategy_live_service import LiveInstance
from ..trading.application.strategy.live.strategy_runtime import HISTORY_LIMIT
from ..trading.application.strategy.universe import marker as universe_marker
from ..trading.application.strategy.universe import resolver as universe_resolver
from ..trading.application.strategy.universe import snapshots as snapshot_store
from ..trading.application.strategy.universe.existing_failure import block_existing_member_failure
from ..trading.application.strategy.universe.live_state import (
    ACTIVE_UNIVERSE_STATUSES,
    REASON_DATA_UNAVAILABLE,
    REASON_STAGING_MISSED,
    _audit,
    _lock_instance,
    _lock_state,
    _log,
    _risk,
    _sorted_symbols,
    _sync_subscriptions,
    apply_due_universe,
    confirm_staged,
    db_local,
    defer_pending_symbols,
    first_session_boundary,
    load_applications,
    load_universe_signature,
    mark_application_blocked_locked,
    release_exit_only_symbols,
    restore_initial_seed,
    staging_cutoff,
    to_utc,
)
from ..trading.application.strategy.universe.member_limit import auto_member_limit, limit_member_symbols
from ..trading.domain.universe import (
    REASON_SNAPSHOT_MISSING,
    auto_universe_policy,
    universe_policy_hash,
)
from ..trading.infrastructure.market_data.parquet_store import load_bars
from ..trading.infrastructure.persistence.database import database
from ..trading.infrastructure.persistence.models import (
    AuditLog,
    StrategyInstance,
    StrategyInstanceUniverse,
    StrategyInstanceUniverseApplication,
    StrategyVersion,
    UniverseSnapshot,
)
from .strategy_core_types import LiveRuntime

logger = logging.getLogger("futures_trading.processes.strategy_core")

UNIVERSE_COORDINATOR_POLL_SECONDS = 5.0
UNIVERSE_EVALUATION_AFTER_CLOSE = time(15, 0)


async def collect_auto_policies(session: AsyncSession) -> dict[str, dict[str, Any]]:
    """枚举全部 auto 实例/auto 策略版本的 policy：``policy_hash -> normalized policy``。"""
    policies: dict[str, dict[str, Any]] = {}
    states = (await session.execute(select(StrategyInstanceUniverse))).scalars().all()
    for state in states:
        if isinstance(state.policy, dict) and state.policy_hash:
            policies[str(state.policy_hash)] = dict(state.policy)
    try:
        plans = (
            (
                await session.execute(
                    select(StrategyVersion.plan).where(
                        StrategyVersion.plan["universe"]["mode"].astext == "auto_turnover"
                    )
                )
            )
            .scalars()
            .all()
        )
    except SQLAlchemyError:
        plans = []
    for plan in plans:
        if not isinstance(plan, dict):
            continue
        try:
            policy = auto_universe_policy(plan)
            if policy is not None:
                policies[universe_policy_hash(policy)] = dict(policy)
        except (KeyError, TypeError, ValueError):
            continue
    return policies


class UniverseCoordinator:
    """每日 after-close 评估 + application 状态机协调器（每 5s tick，可注入时钟/路径）。"""

    def __init__(
        self,
        *,
        now_provider: Any | None = None,
        data_root: Path | str | None = None,
        marker_path: Path | str | None = None,
        resolver: Any | None = None,
        store_resolution: Any | None = None,
        poll_seconds: float = UNIVERSE_COORDINATOR_POLL_SECONDS,
    ) -> None:
        self._now_provider = now_provider or datetime.now
        self._data_root = Path(data_root) if data_root is not None else None
        self._marker_path = Path(marker_path) if marker_path is not None else None
        self._resolver = resolver if resolver is not None else universe_resolver.resolve_universe
        self._store_resolution = store_resolution if store_resolution is not None else snapshot_store.store_resolution
        self._poll_seconds = float(poll_seconds)
        self._audited: set[tuple[str, ...]] = set()

    def _now(self) -> datetime:
        return self._now_provider()

    def _read_marker(self) -> universe_marker.MaintenanceMarker | None:
        return universe_marker.read_maintenance_marker(path=self._marker_path, data_root=self._data_root)

    async def _audit_snapshot_once(
        self,
        session: AsyncSession,
        action: str,
        *,
        policy_hash: str,
        as_of: date,
        detail: dict[str, Any],
    ) -> None:
        """每 (action, policy_hash, as_of) 至多写一条 audit（进程内 + DB 双去重）。"""
        key = (action, policy_hash, as_of.isoformat())
        if key in self._audited:
            return
        try:
            exists = (
                await session.execute(
                    select(AuditLog.id)
                    .where(
                        AuditLog.action == action,
                        AuditLog.detail["policy_hash"].astext == policy_hash,
                        AuditLog.detail["as_of_trading_day"].astext == as_of.isoformat(),
                    )
                    .limit(1)
                )
            ).first()
        except SQLAlchemyError:
            exists = None
        if exists is not None:
            self._audited.add(key)
            return
        session.add(AuditLog(action=action, actor="system", detail=dict(detail)))
        self._audited.add(key)

    # ------------------------------------------------------------------ 评估入口
    async def tick(self, now: datetime | None = None) -> dict[str, Any]:
        """单轮协调：seed/apply → 评估 snapshot → 预置/阻断 application。可重复调用。"""
        moment = now if now is not None else self._now()
        summary: dict[str, Any] = {
            "now": moment.isoformat(),
            "marker": None,
            "as_of": None,
            "snapshots_created": 0,
            "snapshots_existing": 0,
            "snapshots_failed": 0,
            "applications_pending": 0,
            "applications_applied": 0,
            "applications_blocked": 0,
            "applications_seeded": 0,
        }
        marker = self._read_marker()
        summary["marker"] = marker.trading_day.isoformat() if marker is not None else None
        try:
            today = trading_day_of(moment)
            eval_effective = next_trading_day(today)
            eval_cutoff = staging_cutoff(eval_effective)
            eval_boundary = first_session_boundary(eval_effective)
        except TradingCalendarError as exc:
            await self._block_all_calendar(moment, exc)
            summary["calendar_error"] = str(exc)
            return summary

        async with database.session() as session:
            active_rows = list(
                (
                    await session.execute(
                        select(StrategyInstanceUniverse, StrategyInstance)
                        .join(StrategyInstance, StrategyInstance.instance_id == StrategyInstanceUniverse.instance_id)
                        .where(StrategyInstance.status.in_(ACTIVE_UNIVERSE_STATUSES))
                    )
                ).all()
            )
            policies = await collect_auto_policies(session)

        # 1) 初始种子 / 到期 PENDING 应用 / 过期未应用阻断（幂等）
        for _state_row, instance in active_rows:
            instance_id = str(instance.instance_id)
            try:
                if await restore_initial_seed(instance_id, now=moment, trading_day=today):
                    summary["applications_seeded"] += 1
                    summary["applications_applied"] += 0
                if await apply_due_universe(instance_id, now=moment, trading_day=today):
                    summary["applications_applied"] += 1
                if await self._ensure_current_for_today(instance_id, today=today, now=moment):
                    summary["applications_blocked"] += 1
            except TradingCalendarError as exc:
                await self._block_instance_calendar(instance_id, moment, exc)
            except Exception:
                logger.exception("universe 协调：实例 %s 应用/恢复阶段失败", instance_id)

        marker_today = marker is not None and marker.trading_day == today
        after_close = moment.time() >= UNIVERSE_EVALUATION_AFTER_CLOSE
        if marker_today and after_close and marker is not None:
            as_of = marker.trading_day
            summary["as_of"] = as_of.isoformat()
            snapshots, failures = await self._resolve_snapshots(policies, as_of=as_of, now=moment, summary=summary)
            for _state_row, instance in active_rows:
                instance_id = str(instance.instance_id)
                try:
                    outcome = await self._reconcile_evaluation(
                        instance_id,
                        snapshot=snapshots.get(str(_state_row.policy_hash)),
                        failure=failures.get(str(_state_row.policy_hash)),
                        as_of=as_of,
                        effective=eval_effective,
                        cutoff=eval_cutoff,
                        boundary=eval_boundary,
                        now=moment,
                    )
                    summary[f"applications_{outcome}"] = summary.get(f"applications_{outcome}", 0) + 1
                except TradingCalendarError as exc:
                    await self._block_instance_calendar(instance_id, moment, exc)
                except Exception:
                    logger.exception("universe 协调：实例 %s 评估/预置阶段失败", instance_id)
        else:
            # 无当日 marker（或尚未收盘）：到 cutoff 仍无确认预置 → 全局 blocked（保留旧成员）。
            if moment >= eval_cutoff:
                for _state_row, instance in active_rows:
                    instance_id = str(instance.instance_id)
                    try:
                        block_outcome = await self._block_missing_evaluation(
                            instance_id,
                            effective=eval_effective,
                            as_of=today,
                            now=moment,
                        )
                        if block_outcome:
                            summary[f"applications_{block_outcome}"] = (
                                summary.get(f"applications_{block_outcome}", 0) + 1
                            )
                    except Exception:
                        logger.exception("universe 协调：实例 %s 无 marker 阻断失败", instance_id)
        return summary

    async def run_forever(self) -> None:
        """supervisor 后台协程：每 poll_seconds tick 一次；异常不杀 supervisor。"""
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("universe 协调器 tick 异常：%s", exc)
            await asyncio.sleep(self._poll_seconds)

    # ------------------------------------------------------------------ 评估与快照
    async def _resolve_snapshots(
        self,
        policies: Mapping[str, dict[str, Any]],
        *,
        as_of: date,
        now: datetime,
        summary: dict[str, Any],
    ) -> tuple[dict[str, UniverseSnapshot | None], dict[str, tuple[str, str]]]:
        snapshots: dict[str, UniverseSnapshot | None] = {}
        failures: dict[str, tuple[str, str]] = {}
        if not policies:
            return snapshots, failures
        async with database.session() as session:
            for policy_hash, policy in policies.items():
                existing = await snapshot_store.get_snapshot_by_policy_as_of(session, policy_hash, as_of)
                if existing is not None:
                    snapshots[policy_hash] = existing
                    summary["snapshots_existing"] += 1
                    continue
                try:
                    async with session.begin_nested():
                        resolution = self._resolver(policy, as_of, data_root=self._data_root, now=now)
                        row, created = await self._store_resolution(session, resolution)
                    snapshots[policy_hash] = row
                    if created:
                        summary["snapshots_created"] += 1
                    await self._audit_snapshot_once(
                        session,
                        "universe.snapshot.created",
                        policy_hash=policy_hash,
                        as_of=as_of,
                        detail={
                            "policy_hash": policy_hash,
                            "as_of_trading_day": as_of.isoformat(),
                            "effective_trading_day": row.effective_trading_day.isoformat(),
                            "snapshot_id": int(row.id),
                            "snapshot_hash": row.snapshot_hash,
                            "member_count": int(row.member_count),
                            "created": created,
                        },
                    )
                except Exception as exc:
                    logger.exception("universe 协调：policy %s 评估失败", policy_hash)
                    code = str(getattr(exc, "code", "UNIVERSE_DATA_UNAVAILABLE"))
                    message = str(getattr(exc, "message", None) or exc)
                    failures[policy_hash] = (code, message)
                    snapshots[policy_hash] = None
                    summary["snapshots_failed"] += 1
                    try:
                        await self._audit_snapshot_once(
                            session,
                            "universe.snapshot.failed",
                            policy_hash=policy_hash,
                            as_of=as_of,
                            detail={
                                "policy_hash": policy_hash,
                                "as_of_trading_day": as_of.isoformat(),
                                "error_code": code,
                                "message": message[:500],
                            },
                        )
                    except SQLAlchemyError:
                        logger.warning("universe 协调：snapshot.failed 审计写入失败 policy=%s", policy_hash)
        return snapshots, failures

    # ------------------------------------------------------------------ 单实例 application 协调
    async def _reconcile_evaluation(
        self,
        instance_id: str,
        *,
        snapshot: UniverseSnapshot | None,
        failure: tuple[str, str] | None,
        as_of: date,
        effective: date,
        cutoff: datetime,
        boundary: datetime,
        now: datetime,
    ) -> str:
        """对当日评估结果维护 E 的 application；返回本次迁移类别（pending/applied/blocked）。"""
        async with database.session() as session:
            state = await _lock_state(session, instance_id)
            instance = await _lock_instance(session, instance_id)
            if state is None or instance is None:
                return "none"
            apps = await load_applications(session, instance_id)
            app = next((row for row in apps if row.effective_trading_day == effective), None)
            state.last_evaluated_for = as_of
            member_limit = await auto_member_limit(instance.owner_id)
            # 1) 已 APPLIED 的 E：无需重写（同一 E 只应用一次）
            if app is not None and app.status == "APPLIED":
                return "none"
            # 2) 已有在 cutoff 前确认预置的 PENDING：保持，等待 E 首根应用
            if (
                app is not None
                and app.status == "PENDING"
                and app.staged_at is not None
                and (db_local(app.staged_at) or cutoff) < cutoff
            ):
                return "none"
            if now < cutoff and now < boundary:
                if snapshot is not None:
                    ranked_members = [item for item in (snapshot.members or []) if isinstance(item, dict)]
                    members = _sorted_symbols(limit_member_symbols(ranked_members, member_limit))
                    if app is None:
                        app = StrategyInstanceUniverseApplication(
                            instance_id=instance_id,
                            snapshot_id=int(snapshot.id),
                            policy_hash=state.policy_hash,
                            as_of_trading_day=as_of,
                            effective_trading_day=effective,
                            status="PENDING",
                            target_members=members,
                            deferred_members=[],
                            applied_active=[],
                            applied_exit_only=[],
                            reason=None,
                            created_at=to_utc(now),
                        )
                        session.add(app)
                        await session.flush()
                    else:
                        app.snapshot_id = int(snapshot.id)
                        app.status = "PENDING"
                        app.reason = None
                        app.error = None
                        app.deferred_members = [s for s in _sorted_symbols(app.deferred_members) if s in set(members)]
                        app.target_members = [s for s in members if s not in set(app.deferred_members)]
                    active = set(_sorted_symbols(state.active_symbols))
                    exit_only = set(_sorted_symbols(state.exit_only_symbols))
                    target = set(_sorted_symbols(app.target_members))
                    staged_members = sorted((target - active) - exit_only)
                    staged_removed = sorted(active - target)
                    clear_initial_block = (
                        state.current_application_id is None
                        and state.initial_seed_allowed
                        and state.entry_blocked
                        and state.entry_blocked_reason == REASON_SNAPSHOT_MISSING
                    )
                    changed = (
                        state.staged_application_id != int(app.id)
                        or _sorted_symbols(state.staged_members) != staged_members
                        or _sorted_symbols(state.staged_removed) != staged_removed
                        or clear_initial_block
                    )
                    if clear_initial_block:
                        # 新实例首次预置成功：初始 SNAPSHOT_MISSING 阻断态转为“待生效”
                        # （E 前 gate 仍按无当前名单阻断开仓）；仅预置不授权开仓。
                        state.entry_blocked = False
                        state.entry_blocked_reason = None
                    state.staged_application_id = int(app.id)
                    state.staged_members = staged_members
                    state.staged_removed = staged_removed
                    state.last_evaluated_for = as_of
                    if changed:
                        state.revision = int(state.revision or 0) + 1
                    state.updated_at = to_utc(now)
                    _sync_subscriptions(session, instance, active | exit_only | set(staged_members))
                    if changed:
                        _audit(
                            session,
                            "universe.application.staged",
                            {
                                "instance_id": instance_id,
                                "account_id": instance.account_id,
                                "application_id": int(app.id),
                                "snapshot_id": int(snapshot.id),
                                "effective_trading_day": effective.isoformat(),
                                "target_members": _sorted_symbols(app.target_members),
                                "staged_members": staged_members,
                                "staged_removed": staged_removed,
                                "stage": "pending_created",
                            },
                        )
                    _log(
                        session,
                        instance_id,
                        f"下一交易日（{effective.isoformat()}）跟踪名单已生成："
                        f"新增 {len(staged_members)} 个、移出 {len(staged_removed)} 个，等待预置",
                        "INFO",
                    )
                    return "pending"
                # 数据失败但尚未到 cutoff：仅记录 BLOCKED_GLOBAL 候选，不阻断当前交易（可重试）。
                code, message = failure if failure is not None else (REASON_DATA_UNAVAILABLE, "评估失败")
                if app is None:
                    app = StrategyInstanceUniverseApplication(
                        instance_id=instance_id,
                        snapshot_id=None,
                        policy_hash=state.policy_hash,
                        as_of_trading_day=as_of,
                        effective_trading_day=effective,
                        status="BLOCKED_GLOBAL",
                        target_members=[],
                        deferred_members=[],
                        applied_active=[],
                        applied_exit_only=[],
                        reason=code,
                        error=message[:500],
                        created_at=to_utc(now),
                    )
                    session.add(app)
                    await session.flush()
                    state.staged_application_id = int(app.id)
                    state.revision = int(state.revision or 0) + 1
                    state.updated_at = to_utc(now)
                    _log(
                        session,
                        instance_id,
                        f"跟踪名单评估暂未成功（{code}），到 20:30 前持续重试：{message[:120]}",
                        "WARNING",
                    )
                return "none"
            # 3) cutoff 已到（或边界已过）：未确认预置的 PENDING 转 MISSED；无/失败 → BLOCKED_GLOBAL
            if (
                app is not None
                and app.status == "PENDING"
                and app.staged_at is not None
                and (db_local(app.staged_at) or cutoff) < cutoff
            ):
                return "none"
            if (
                app is not None
                and app.status in ("BLOCKED_GLOBAL", "MISSED")
                and state.entry_blocked
                and state.entry_blocked_reason == (app.reason or app.error)
            ):
                return "none"
            if snapshot is not None:
                status = "MISSED" if (app is not None and app.status == "PENDING") else "BLOCKED_GLOBAL"
                reason = REASON_STAGING_MISSED if status == "MISSED" else REASON_DATA_UNAVAILABLE
                await mark_application_blocked_locked(
                    session,
                    instance,
                    state,
                    app,
                    effective_day=effective,
                    status=status,
                    reason=reason,
                    now=now,
                    as_of_day=as_of,
                    snapshot_id=int(snapshot.id),
                )
            else:
                code, message = failure if failure is not None else (REASON_DATA_UNAVAILABLE, "评估失败")
                await mark_application_blocked_locked(
                    session,
                    instance,
                    state,
                    app,
                    effective_day=effective,
                    status="BLOCKED_GLOBAL",
                    reason=code if code.startswith("UNIVERSE_") else REASON_DATA_UNAVAILABLE,
                    error=message[:500],
                    now=now,
                    as_of_day=as_of,
                )
            return "blocked"

    async def _block_missing_evaluation(
        self,
        instance_id: str,
        *,
        effective: date,
        as_of: date,
        now: datetime,
    ) -> str | None:
        """当日无 marker 且已过 cutoff：确认预置的 PENDING 保留；否则 blocked/missed。"""
        async with database.session() as session:
            state = await _lock_state(session, instance_id)
            instance = await _lock_instance(session, instance_id)
            if state is None or instance is None:
                return None
            apps = await load_applications(session, instance_id)
            app = next((row for row in apps if row.effective_trading_day == effective), None)
            if app is not None and app.status in ("APPLIED",):
                return None
            if app is not None and app.status == "PENDING":
                try:
                    cutoff = staging_cutoff(effective)
                except TradingCalendarError:
                    cutoff = None
                if app.staged_at is not None and cutoff is not None and (db_local(app.staged_at) or cutoff) < cutoff:
                    return None
                await mark_application_blocked_locked(
                    session,
                    instance,
                    state,
                    app,
                    effective_day=effective,
                    status="MISSED",
                    reason=REASON_STAGING_MISSED,
                    now=now,
                    as_of_day=app.as_of_trading_day,
                )
                return "blocked"
            if app is not None and app.status in ("MISSED", "BLOCKED_GLOBAL") and state.entry_blocked:
                return None
            # 无今日 marker：无快照；保留旧成员并阻断 E 起全部新开。
            await mark_application_blocked_locked(
                session,
                instance,
                state,
                app,
                effective_day=effective,
                status="BLOCKED_GLOBAL",
                reason=REASON_SNAPSHOT_MISSING,
                now=now,
                as_of_day=as_of,
            )
            return "blocked"

    async def _ensure_current_for_today(self, instance_id: str, *, today: date, now: datetime) -> bool:
        """已初始化实例在当前交易日既无已应用名单也无待应用名单 → 全局 blocked（漏评估）。"""
        async with database.session() as session:
            state = await _lock_state(session, instance_id)
            instance = await _lock_instance(session, instance_id)
            if state is None or instance is None or state.current_application_id is None:
                return False
            if state.entry_blocked:
                return False
            apps = await load_applications(session, instance_id)
            current = next((row for row in apps if int(row.id) == int(state.current_application_id)), None)
            if current is None or current.effective_trading_day >= today:
                return False
            today_app = next((row for row in apps if row.effective_trading_day == today), None)
            if today_app is not None and today_app.status in ("APPLIED", "PENDING"):
                return False
            try:
                as_of = previous_trading_day(today)
            except TradingCalendarError:
                as_of = today
            await mark_application_blocked_locked(
                session,
                instance,
                state,
                today_app if today_app is not None and today_app.status not in ("APPLIED",) else None,
                effective_day=today,
                status="MISSED",
                reason=REASON_STAGING_MISSED,
                now=now,
                as_of_day=as_of,
            )
            return True

    # ------------------------------------------------------------------ 日历不可用：立即全局 blocked
    async def _block_all_calendar(self, now: datetime, exc: Exception) -> None:
        await self._block_instances_calendar(None, now, exc)

    async def _block_instance_calendar(self, instance_id: str, now: datetime, exc: Exception) -> None:
        await self._block_instances_calendar(instance_id, now, exc)

    async def _block_instances_calendar(self, only: str | None, now: datetime, exc: Exception) -> None:
        async with database.session() as session:
            stmt = (
                select(StrategyInstance, StrategyInstanceUniverse)
                .join(StrategyInstanceUniverse, StrategyInstanceUniverse.instance_id == StrategyInstance.instance_id)
                .where(StrategyInstance.status.in_(ACTIVE_UNIVERSE_STATUSES))
            )
            if only is not None:
                stmt = stmt.where(StrategyInstance.instance_id == only)
            rows = list((await session.execute(stmt)).all())
            for instance, state in rows:
                if state.entry_blocked and state.entry_blocked_reason == REASON_DATA_UNAVAILABLE:
                    continue
                state.entry_blocked = True
                state.entry_blocked_reason = REASON_DATA_UNAVAILABLE
                state.initial_seed_allowed = False
                state.staged_application_id = None
                state.staged_members = []
                state.staged_removed = []
                state.revision = int(state.revision or 0) + 1
                state.updated_at = to_utc(now)
                _sync_subscriptions(
                    session,
                    instance,
                    set(_sorted_symbols(state.active_symbols)) | set(_sorted_symbols(state.exit_only_symbols)),
                )
                detail = {
                    "instance_id": instance.instance_id,
                    "account_id": instance.account_id,
                    "application_id": None,
                    "effective_trading_day": None,
                    "status": "BLOCKED_GLOBAL",
                    "reason": REASON_DATA_UNAVAILABLE,
                    "message": str(exc)[:300],
                }
                _audit(session, "universe.application.blocked", detail)
                _log(
                    session, instance.instance_id, "交易日历不可用：立即暂停全部新开仓，保留旧名单与退出/保护", "ERROR"
                )
                _risk(session, REASON_DATA_UNAVAILABLE, RiskSeverity.HIGH, instance.instance_id, detail)


# ---------------------------------------------------------------------- supervisor mixin
class _StrategyUniverseBase:
    logger: logging.Logger
    stopped: bool
    _flush_live: Callable[..., Coroutine[Any, Any, set[str]]]


class StrategyUniverseMixin(_StrategyUniverseBase):
    """supervisor 侧 universe 生命周期：协调器任务、预置重启、E 应用/预置确认、释放。"""

    async def _run_universe_coordinator(self) -> None:
        await UniverseCoordinator().run_forever()

    async def _universe_signature(self, instance_id: str) -> tuple[object, ...] | None:
        try:
            return await load_universe_signature(instance_id)
        except Exception:
            self.logger.exception("实例 %s 跟踪名单签名读取失败（本轮不重启）", instance_id)
            return None

    def _universe_needs_restart(self, old: tuple[object, ...] | None, new: tuple[object, ...] | None) -> bool:
        """仅当需要重新预置/解除预置时重启：pending 出现/移除、staged 变更、阻断状态变化。

        正常 E 首根应用（PENDING→APPLIED、pending 清空）与 exit-only 释放不重启（原地生效）。
        """
        if new is None:
            return old is not None
        if old == new:
            return False
        old_pending = old is not None and old[0] is not None and old[1] == "PENDING"
        new_pending = new[0] is not None and new[1] == "PENDING"
        old_blocked = bool(old[3]) if old is not None else False
        new_blocked = bool(new[3])
        if old_pending and not new_pending and not (new_blocked and not old_blocked):
            # 已应用（pending 清空）或取消：运行中的 gate 已有对应帧，原地生效即可。
            return False
        if old is not None and old[0] == new[0] and old[1] == new[1] == "PENDING":
            # 同一 PENDING：仅 staged 目标变化或阻断解除时需要重新加载。
            return old[2] != new[2] or old_blocked != new_blocked
        return True

    async def _prepare_auto_live_start(
        self, live: LiveInstance
    ) -> tuple[LiveInstance, dict[tuple[str, str], list[Any]]]:
        """auto 启动预置分类：既有成员数据失败→blocked（只减仓）；staged 失败→仅 defer 该 symbol。

        freshness/stale、history 加载失败、instrument 缺失统一按 ``staged`` 与
        ``active ∪ exit-only`` 分类。既有成员任一失败即全局数据失败：保留订阅、退出/保护、
        取消既有 PENDING 预置、阻断全部新开并告警；新增 staged 失败只从本次 target 移除，
        不拖垮整个实例。
        """
        universe = live.universe
        if universe is None:
            return live, {}
        freshness = getattr(self, "_live_history_freshness", None)
        if callable(freshness):
            stale, unreadable = await freshness(live)
        else:
            stale, unreadable = set(), False
        history, failed = self._load_live_history_with_failures(live)
        staged = set(universe.staged)
        existing = set(live.symbols) - staged
        instrument_failed: set[str] = set()
        for symbol in live.symbols:
            try:
                get_instrument(symbol)
            except KeyError:
                instrument_failed.add(symbol)
        fresh_failed = set(live.symbols) if unreadable else set(stale)
        failed_all = fresh_failed | set(failed) | instrument_failed
        existing_failures = existing & failed_all
        if existing_failures:
            blocked = await block_existing_member_failure(
                live.instance_id, symbols=sorted(existing_failures), now=datetime.now()
            )
            if blocked is not None:
                live = dataclass_replace(live, universe=blocked, symbols=tuple(blocked.subscribed))
            kept = set(live.symbols)
            history = {key: value for key, value in history.items() if key[0] in kept}
            self.logger.error(
                "实例 %s 既有品种历史/新鲜度失败，已阻断全部新开仓（保留退出/保护）：%s",
                live.instance_id,
                ",".join(sorted(existing_failures)),
            )
            return live, history
        staged_failures = staged & failed_all
        return await self._prepare_live_universe(live, history, staged_failures)

    async def _prepare_live_universe(
        self,
        live: LiveInstance,
        history: dict[tuple[str, str], list[Any]],
        failed_symbols: set[str],
    ) -> tuple[LiveInstance, dict[tuple[str, str], list[Any]]]:
        """auto 预置：新增符号历史/元数据失败 → 该符号本次 deferred；成功则 cutoff 前确认 staged。

        返回可能更新后的 ``live``（按移除 deferred 后重算 symbols/universe）与 history。
        无法在 cutoff 前确认预置时抛 ``UniverseStagingError``（调用方不得进入 RUNNING）。
        """
        universe = live.universe
        if universe is None or universe.pending_status != "PENDING":
            return live, history
        staged = set(universe.staged)

        deferred = {symbol for symbol in staged if symbol in failed_symbols}
        for symbol in sorted(staged - deferred):
            try:
                get_instrument(symbol)
            except KeyError:
                deferred.add(symbol)
        if deferred:
            refreshed = await defer_pending_symbols(live.instance_id, deferred)
            if refreshed is not None:
                universe = refreshed
                live = dataclass_replace(
                    live,
                    universe=universe,
                    symbols=tuple(universe.subscribed),
                )
                history = {key: value for key, value in history.items() if key[0] not in deferred}
                self.logger.warning(
                    "实例 %s 新增品种预热/历史失败，本次不纳入：%s", live.instance_id, ",".join(sorted(deferred))
                )
        if universe.pending_status == "PENDING":
            ok, refreshed_universe = await confirm_staged(live.instance_id)
            if not ok:
                raise UniverseStagingError(
                    f"实例 {live.instance_id} 未能在 cutoff 前确认预置（下一交易日名单不应用，转全局阻断）"
                )
            if refreshed_universe is not None:
                universe = refreshed_universe
                live = dataclass_replace(live, universe=universe, symbols=tuple(universe.subscribed))
        return live, history

    async def _apply_live_universe_boundary(self, live: LiveInstance, bar: Any) -> bool:
        """bar 到达前的 E 边界应用（幂等 CAS）：返回 True 表示 DB 已追上（含无需应用）。"""
        universe = live.universe
        if universe is None:
            return True
        try:
            day = trading_day_of(bar.ts)
        except TradingCalendarError:
            return False
        pending_day = universe.pending_effective_day
        if pending_day is None or day < pending_day:
            return True
        try:
            await apply_due_universe(live.instance_id, now=datetime.now(), trading_day=day)
        except Exception:
            self.logger.exception("实例 %s 到期名单应用失败（下一根 bar/协调器重试）", live.instance_id)
            return False
        return True

    async def _ensure_universe_boundary(self, runtime: LiveRuntime, live: LiveInstance, bar: Any) -> bool:
        """E 边界到期且 DB apply 成功后才标记已应用；失败保留 due，下一根 bar 重试。"""
        due = getattr(runtime, "universe_boundary_due", None)
        if not callable(due) or not due(bar.ts):
            return True
        applied = await self._apply_live_universe_boundary(live, bar)
        if not applied:
            return False
        mark = getattr(runtime, "mark_universe_boundary_applied", None)
        if callable(mark):
            mark()
        return True

    def _load_live_history_with_failures(self, live: LiveInstance) -> tuple[dict[tuple[str, str], list[Any]], set[str]]:
        """加载历史并返回失败符号集合（仅 auto 预置判定用；static 行为不变）。"""
        loader = getattr(self, "_load_live_history", None)
        if loader is None or live.universe is None:
            return (loader(live) if loader is not None else {}), set()
        timeframes = sorted(set(live.evaluation_timeframes) | {live.execution_timeframe})
        history: dict[tuple[str, str], list[Any]] = {}
        failed: set[str] = set()

        for symbol in live.symbols:
            for timeframe in timeframes:
                try:
                    bars = load_bars(symbol, timeframe)
                except Exception:
                    logger.exception("加载历史失败 %s %s", symbol, timeframe)
                    failed.add(symbol)
                    break
                # 既有/待纳入成员所需 timeframe：文件缺失（load_bars→None）或文件存在
                # 但为空（→[]）都按历史失败分类（既有成员全局阻断、staged 仅 defer）；
                # 异常路径同上。static/非 auto 路径不经过本函数（合法空历史口径不变）。
                if bars is None:
                    logger.warning("历史数据文件缺失 %s %s", symbol, timeframe)
                    failed.add(symbol)
                    break
                if not bars:
                    logger.warning("历史数据为空 %s %s", symbol, timeframe)
                    failed.add(symbol)
                    break
                history[(symbol, timeframe)] = list(bars[-HISTORY_LIMIT:])
        return history, failed

    async def _release_exit_only(self, runtime: LiveRuntime, live: LiveInstance) -> None:
        """监控循环：按 INV-RU-10 释放已清仓 exit-only 的订阅并原地丢弃运行态。"""
        if live.universe is None:
            return
        try:
            released = await release_exit_only_symbols(live.instance_id, live.account_id, now=datetime.now())
        except Exception:
            self.logger.exception("实例 %s exit-only 释放检查失败（保留订阅，下轮重试）", live.instance_id)
            return
        if not released:
            return
        symbols = [str(item["symbol"]) for item in released]
        drop = getattr(runtime, "drop_universe_symbol", None)
        if callable(drop):
            for symbol in symbols:
                with contextlib.suppress(Exception):
                    drop(symbol)
        with contextlib.suppress(Exception):
            await self._flush_live(runtime, live)
        self.logger.info("实例 %s 已释放 exit-only 订阅：%s", live.instance_id, ",".join(symbols))
        with contextlib.suppress(Exception):
            await log_message(live.instance_id, f"已移出且清仓，释放行情订阅：{','.join(symbols)}", "INFO")


class UniverseStagingError(RuntimeError):
    """任务未能在 cutoff 前确认预置：不得进入 RUNNING/不得用旧名单在 E 开仓。"""


__all__ = [
    "StrategyUniverseMixin",
    "UNIVERSE_COORDINATOR_POLL_SECONDS",
    "UniverseCoordinator",
    "UniverseStagingError",
    "collect_auto_policies",
]
