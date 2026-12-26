"""既有成员数据失败 → 全局 blocked 状态迁移（滚动名单 live）。

从 ``live_state`` 拆出以控制单文件体量；状态机/CAS/审计写入仍复用同包私有 helper。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from . import live_state as _ls
from .live_state import (
    REASON_DATA_UNAVAILABLE,
    REASON_HISTORY_FAILED,
    LiveUniverse,
    RiskSeverity,
    _audit,
    _lock_instance,
    _lock_state,
    _log,
    _now,
    _pending_application,
    _risk,
    _sorted_symbols,
    _sync_subscriptions,
    build_live_universe,
    load_applications,
    mark_application_blocked_locked,
    to_utc,
)


async def block_existing_member_failure(
    instance_id: str,
    *,
    symbols: Iterable[str],
    now: datetime | None = None,
) -> LiveUniverse | None:
    """既有 active/exit-only 成员历史数据失败：保留订阅/退出/保护，阻断全部新开仓。

    全局失败语义（INV-RU-11）：取消既有 PENDING 预置（转 BLOCKED_GLOBAL）并保留旧成员，
    ``entry_blocked_reason=UNIVERSE_DATA_UNAVAILABLE``；下一次成功应用生效日前不解除。
    重复调用幂等（已 blocked 且无 PENDING 预置时不重复 audit/risk/revision）。
    """
    moment = _now(now)
    symbol_list = sorted({str(item) for item in symbols if str(item)})
    async with _ls.database.session() as session:
        state = await _lock_state(session, instance_id)
        if state is None:
            return None
        instance = await _lock_instance(session, instance_id)
        if instance is None:
            return None
        applications = await load_applications(session, instance_id)
        pending = _pending_application(state, applications)
        was_blocked = bool(state.entry_blocked) and state.entry_blocked_reason == REASON_DATA_UNAVAILABLE
        if pending is not None and pending.status == "PENDING":
            await mark_application_blocked_locked(
                session,
                instance,
                state,
                pending,
                effective_day=pending.effective_trading_day,
                status="BLOCKED_GLOBAL",
                reason=REASON_DATA_UNAVAILABLE,
                now=moment,
                as_of_day=pending.as_of_trading_day,
            )
        elif not was_blocked:
            state.staged_application_id = None
            state.staged_members = []
            state.staged_removed = []
            state.entry_blocked = True
            state.entry_blocked_reason = REASON_DATA_UNAVAILABLE
            state.initial_seed_allowed = False
            state.revision = int(state.revision or 0) + 1
            state.updated_at = to_utc(moment)
            _sync_subscriptions(
                session,
                instance,
                set(_sorted_symbols(state.active_symbols)) | set(_sorted_symbols(state.exit_only_symbols)),
            )
        if not was_blocked:
            detail = {
                "instance_id": instance_id,
                "account_id": instance.account_id,
                "symbols": symbol_list,
                "reason": REASON_DATA_UNAVAILABLE,
                "cause": "EXISTING_MEMBER_HISTORY_FAILED",
            }
            _audit(session, "universe.existing_history_failed", detail)
            _audit(session, "universe.application.blocked", detail)
            _log(
                session,
                instance_id,
                f"既有持仓/仅平仓品种历史数据失败，暂停全部新开仓（保留退出/保护与订阅）：{','.join(symbol_list)}",
                "ERROR",
            )
            _risk(session, REASON_HISTORY_FAILED, RiskSeverity.HIGH, instance_id, detail)
        refreshed = await load_applications(session, instance_id)
        return build_live_universe(state, refreshed, now=moment)


__all__ = ["block_existing_member_failure"]
