"""strategy_core 进程级启动/恢复接线：gate 原因传给 recover_instance_intents。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.processes import strategy_core
from futures_trading.processes import strategy_core_bars as core_bars
from futures_trading.processes import strategy_core_lifecycle as core_lifecycle
from futures_trading.processes import strategy_core_state as core_state
from futures_trading.processes import strategy_core_universe as core_universe
from futures_trading.trading.application.strategy.live import strategy_live_flush as strategy_live_flush
from futures_trading.trading.application.strategy.live import strategy_live_service as live_service
from futures_trading.trading.application.strategy.live.strategy_live_gate import LiveGateResult
from futures_trading.trading.application.strategy.universe import live_state
from futures_trading.trading.infrastructure.persistence import models
from tests.processes._universe_live_support import (
    AS_OF,
    EFFECTIVE,
    activate_instance,
    bar,
    create_auto_ir_instance,
    make_account,
    make_resolution,
    make_user,
    seed_snapshot,
)
from tests.processes.test_strategy_core_universe import (
    _make_universe_coordinator,
    _state,
    _write_marker,
)
from tests.support.strategy_db import patch_strategy_service_db

pytestmark = [pytest.mark.asyncio, pytest.mark.db]


@pytest.mark.parametrize("scenario", ["removed", "blocked"])
async def test_live_startup_recovery_wires_gate_reasons(
    db: Any,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """生产启动路径 _run_live_instance→_run_live_loop 实调 recover_instance_intents。

    证明 gate 的 universe_removed / universe_block_all 真正传入恢复收敛：
    已移出/全局阻断 OPEN 以 UNIVERSE_REMOVED / UNIVERSE_ENTRY_BLOCKED 取消且不复活；
    CLOSE 仍走 RESTART_DROPPED（既有恢复原因）；保护单保持 ARMED。
    """
    patch_strategy_service_db(monkeypatch, db)
    monkeypatch.setattr(core_universe, "database", db)
    monkeypatch.setattr(core_lifecycle, "database", db)
    monkeypatch.setattr(live_service, "database", db)
    monkeypatch.setattr(core_state, "database", db)
    monkeypatch.setattr(strategy_live_flush, "database", db)

    user = await make_user(db, f"u-live-recovery-{scenario}")
    await seed_snapshot(db, as_of=AS_OF, effective=EFFECTIVE, members=("rb", "i"))
    iid = await create_auto_ir_instance(db, user, name=f"auto-live-recovery-{scenario}")
    await make_account(db, 97, owner_id=int(user.id))
    await activate_instance(db, iid, account_id=97)
    assert await live_state.restore_initial_seed(iid, now=datetime(2026, 1, 12, 10, 0), trading_day=EFFECTIVE)

    if scenario == "removed":
        _write_marker(tmp_path, day=EFFECTIVE)
        coordinator = _make_universe_coordinator(
            tmp_path,
            lambda policy, as_of, **_kw: make_resolution(policy, as_of, member_symbols=("rb",)),
        )
        await coordinator.tick(datetime(2026, 1, 12, 16, 35))
        state = await _state(db, iid)
        assert state.staged_application_id is not None and state.staged_members == []
    else:
        async with db.session() as session:
            state = await session.get(models.StrategyInstanceUniverse, iid)
            assert state is not None
            state.entry_blocked = True
            state.entry_blocked_reason = "UNIVERSE_DATA_UNAVAILABLE"
            state.revision = int(state.revision or 0) + 1

    intent_specs: list[tuple[str, str, str, str, str | None]] = [
        ("rec-open-i", "i", "OPEN", "PENDING", None),
        ("rec-open-rb", "rb", "OPEN", "PENDING", None),
        ("rec-close-i", "i", "CLOSE", "PENDING", None),
        ("rec-old-cancelled", "i", "OPEN", "CANCELLED", "UNIVERSE_REMOVED"),
    ]
    async with db.session() as session:
        for intent_id, symbol, action, status, cancel_reason in intent_specs:
            session.add(
                models.StrategyOrderIntent(
                    intent_id=intent_id,
                    intent_key=f"key-{intent_id}",
                    instance_id=iid,
                    account_id=97,
                    rule_id="s1",
                    symbol=symbol,
                    contract=f"{symbol}2701",
                    action=action,
                    direction="LONG",
                    quantity_mode="RISK",
                    signal_bar_close_ts=datetime(2026, 1, 12, 9, 15),
                    signal_bar_close=Decimal("3500"),
                    signal_timeframe="15m",
                    execution_timeframe="1m",
                    execution_open_ts=datetime(2026, 1, 12, 9, 16),
                    status=status,
                    cancel_reason=cancel_reason,
                )
            )
        session.add(
            models.ProtectiveOrder(
                protective_id="rec-protect-i",
                owner_id=int(user.id),
                account_id=97,
                instance_id=iid,
                contract="i2701",
                symbol="i",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("800"),
                trigger_when="LTE",
                quantity=Decimal("1"),
                status="ARMED",
            )
        )

    fixed = datetime(2026, 1, 12, 17, 0)
    monkeypatch.setattr(
        live_state,
        "_now",
        lambda value=None: value if value is not None else fixed,
    )

    class _StartupClock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return fixed if tz is None else fixed.replace(tzinfo=tz)

    monkeypatch.setattr(live_service, "datetime", _StartupClock)
    monkeypatch.setattr(core_bars, "read_dirty_entries_strict", lambda: [])
    monkeypatch.setattr(core_bars, "entries_consistency_issues", lambda *_args, **_kwargs: [])

    def _healthy_history(symbol: str, timeframe: str) -> list[Any]:
        minutes = 15 if timeframe == "15m" else 1
        return [bar(symbol, minutes, datetime(2026, 1, 12, 10, 0), "3500")]

    monkeypatch.setattr(core_universe, "load_bars", _healthy_history)

    async def _resolve_account(*, instance_id: str, bound_account_id: int | None) -> int:
        del instance_id, bound_account_id
        return 97

    async def _gate(_live_instance: Any) -> LiveGateResult:
        return LiveGateResult(allowed=True, environment="SIM")

    monkeypatch.setattr(core_lifecycle, "resolve_runtime_account", _resolve_account)
    monkeypatch.setattr(core_lifecycle, "evaluate_live_gate", _gate)

    supervisor = strategy_core.StrategySupervisor()

    async def _noop_async(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _fake_flush(*_args: Any, **_kwargs: Any) -> set[str]:
        return set()

    async def _fake_diffs(_live_instance: Any) -> list[str]:
        return []

    monkeypatch.setattr(supervisor, "_prepare_live_roll_adjustment", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(supervisor, "_recovery_ownership_diffs", _fake_diffs)
    monkeypatch.setattr(supervisor, "_flush_live", _fake_flush)
    monkeypatch.setattr(supervisor, "_apply_resting_cancels", _noop_async)
    monkeypatch.setattr(supervisor, "_consume_live_bars", _noop_async)
    monkeypatch.setattr(supervisor, "_consume_live_order_status", _noop_async)
    monkeypatch.setattr(supervisor, "_monitor_live", _noop_async)
    monkeypatch.setattr(core_lifecycle, "delete_runtime_state", _noop_async)

    await supervisor._run_live_instance(
        iid,
        {
            "instance_id": iid,
            "owner_id": int(user.id),
            "account_id": 97,
            "execution_environment": "SIM",
            "runtime_kind": "IR",
            "status": "RUNNING",
            "subscriptions": [],
            "positions": [],
        },
    )

    async with db.session() as session:
        rows = {
            row.intent_id: row
            for row in (
                await session.execute(
                    select(models.StrategyOrderIntent).where(models.StrategyOrderIntent.instance_id == iid)
                )
            )
            .scalars()
            .all()
        }
        protective = (
            await session.execute(
                select(models.ProtectiveOrder).where(models.ProtectiveOrder.protective_id == "rec-protect-i")
            )
        ).scalar_one()

    open_reason = "UNIVERSE_REMOVED" if scenario == "removed" else "UNIVERSE_ENTRY_BLOCKED"
    kept_open_reason = "RESTART_DROPPED" if scenario == "removed" else "UNIVERSE_ENTRY_BLOCKED"
    assert rows["rec-open-i"].status == "CANCELLED"
    assert rows["rec-open-i"].cancel_reason == open_reason
    assert rows["rec-open-rb"].status == "CANCELLED"
    assert rows["rec-open-rb"].cancel_reason == kept_open_reason
    assert rows["rec-close-i"].status == "CANCELLED"
    assert rows["rec-close-i"].cancel_reason == "RESTART_DROPPED"
    assert rows["rec-old-cancelled"].status == "CANCELLED"
    assert rows["rec-old-cancelled"].cancel_reason == "UNIVERSE_REMOVED"
    assert protective.status == "ARMED"
