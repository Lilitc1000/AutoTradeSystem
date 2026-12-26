"""滚动名单 exit-only 释放（staged 订阅保留、pending 重入不释放、移出生效日口径）。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.trading_calendar import next_trading_day
from futures_trading.processes import strategy_core_universe as core_universe
from futures_trading.processes.strategy_core_universe import UniverseCoordinator
from futures_trading.trading.application.strategy.universe import live_state
from futures_trading.trading.application.strategy.universe.marker import write_maintenance_marker
from futures_trading.trading.infrastructure.persistence import database as database_module
from futures_trading.trading.infrastructure.persistence import models
from tests.infrastructure.test_ctp_universe_demand import (
    ACCOUNT_ID,
    SYMBOL,
    _apply_initial_with_exit_only,
    _reader,
    _seed_demand_instance,
)
from tests.processes._universe_live_support import EFFECTIVE, make_resolution
from tests.support.strategy_db import patch_strategy_service_db

pytestmark = [pytest.mark.asyncio, pytest.mark.db]


@pytest.fixture
async def release_db(db: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    patch_strategy_service_db(monkeypatch, db)
    monkeypatch.setattr(database_module, "database", db)
    monkeypatch.setattr(core_universe, "database", db)
    return db


async def _stage_pending(tmp_path: Any, members: tuple[str, ...]) -> None:
    """E 收盘后评估：生成下一生效日的 PENDING（members=目标名单），staged=target-active-exit。"""
    marker = tmp_path / "universe" / "maintenance_finalized.json"
    write_maintenance_marker(
        EFFECTIVE,
        verify_ok=True,
        finalized_at=datetime(2026, 1, 12, 16, 30),
        path=marker,
    )
    coordinator = UniverseCoordinator(
        marker_path=marker,
        resolver=lambda policy, as_of, **_kw: make_resolution(policy, as_of, member_symbols=members),
        poll_seconds=0.01,
    )
    await coordinator.tick(datetime(2026, 1, 12, 16, 35))


async def _universe_state(db: Any, iid: str) -> models.StrategyInstanceUniverse:
    async with db.session() as session:
        state = await session.get(models.StrategyInstanceUniverse, iid)
        assert state is not None
        return state


async def _subscriptions(db: Any, iid: str) -> set[tuple[str, str]]:
    async with db.session() as session:
        instance = (
            await session.execute(select(models.StrategyInstance).where(models.StrategyInstance.instance_id == iid))
        ).scalar_one()
        return {(str(item["symbol"]), str(item["interval"])) for item in instance.subscriptions}


async def test_release_preserves_staged_pending_subscription(release_db: Any, tmp_path: Any) -> None:
    """存在 staged 待生效新增品种时，释放 exit-only 不得丢掉 staged 订阅/target。"""
    _user, iid = await _seed_demand_instance(release_db, username="u-rel-staged", name="auto-rel-staged")
    await _apply_initial_with_exit_only(release_db, iid)
    await _stage_pending(tmp_path, ("rb", "cu"))
    state = await _universe_state(release_db, iid)
    assert state.active_symbols == ["rb"] and state.exit_only_symbols == [SYMBOL]
    assert state.staged_members == ["cu"]
    assert await _subscriptions(release_db, iid) == {
        ("cu", "1m"),
        ("cu", "15m"),
        ("i", "1m"),
        ("i", "15m"),
        ("rb", "1m"),
        ("rb", "15m"),
    }
    reader = await _reader()
    assert await reader.strategy_contracts(ACCOUNT_ID) == frozenset({"rb2605", "i2605", "cu2605"})

    release_now = datetime(2026, 1, 12, 17, 0)
    released = await live_state.release_exit_only_symbols(iid, ACCOUNT_ID, now=release_now)
    assert [row["symbol"] for row in released] == [SYMBOL]
    state = await _universe_state(release_db, iid)
    assert state.exit_only_symbols == [] and state.active_symbols == ["rb"]
    assert state.staged_members == ["cu"]
    # 释放 i 后：staged cu 的订阅/target 保留（E 生效时不会缺 bar）。
    assert await _subscriptions(release_db, iid) == {
        ("cu", "1m"),
        ("cu", "15m"),
        ("rb", "1m"),
        ("rb", "15m"),
    }
    assert await reader.strategy_contracts(ACCOUNT_ID) == frozenset({"rb2605", "cu2605"})
    live = await live_state.load_live_universe(iid, now=release_now)
    assert live is not None
    assert live.staged == frozenset({"cu"}) and live.subscribed == ("cu", "rb")
    assert live.gate.state_for_day(next_trading_day(EFFECTIVE)).active == frozenset({"cu", "rb"})


async def test_release_skips_exit_only_symbol_reentered_by_pending_target(release_db: Any, tmp_path: Any) -> None:
    """exit-only 品种被 PENDING target 重新纳入时不得释放；E 生效后仍可开、订阅不缺。"""
    _user, iid = await _seed_demand_instance(release_db, username="u-rel-reentry", name="auto-rel-reentry")
    await _apply_initial_with_exit_only(release_db, iid)
    await _stage_pending(tmp_path, ("rb", SYMBOL))
    tuesday = next_trading_day(EFFECTIVE)
    state = await _universe_state(release_db, iid)
    assert state.active_symbols == ["rb"] and state.exit_only_symbols == [SYMBOL]
    async with release_db.session() as session:
        pending = (
            await session.execute(
                select(models.StrategyInstanceUniverseApplication).where(
                    models.StrategyInstanceUniverseApplication.instance_id == iid,
                    models.StrategyInstanceUniverseApplication.effective_trading_day == tuesday,
                )
            )
        ).scalar_one()
        assert pending.status == "PENDING" and pending.target_members == ["i", "rb"]
        assert live_state.pending_addition_symbols(state, [pending]) == set()
        blockers = await live_state.exit_only_release_blockers(
            session, instance_id=iid, account_id=ACCOUNT_ID, symbol=SYMBOL
        )
        assert "PENDING_REENTRY" in blockers

    assert await live_state.release_exit_only_symbols(iid, ACCOUNT_ID, now=datetime(2026, 1, 12, 17, 0)) == []
    state = await _universe_state(release_db, iid)
    assert state.exit_only_symbols == [SYMBOL]
    assert await _subscriptions(release_db, iid) == {
        ("i", "1m"),
        ("i", "15m"),
        ("rb", "1m"),
        ("rb", "15m"),
    }
    reader = await _reader()
    assert await reader.strategy_contracts(ACCOUNT_ID) == frozenset({"rb2605", "i2605"})

    # 确认预置并在 E 首根应用：i 重新进入 active；运行前 gate/订阅一直包含 i（未 drop）。
    confirmed, _ = await live_state.confirm_staged(iid, now=datetime(2026, 1, 12, 17, 0))
    assert confirmed is True
    before = await live_state.load_live_universe(iid, now=datetime(2026, 1, 12, 17, 0))
    assert before is not None and before.subscribed == ("i", "rb")
    assert before.gate.state_for_day(EFFECTIVE).exit_only == frozenset({"i"})
    assert before.gate.state_for_day(tuesday).active == frozenset({"i", "rb"})
    assert before.gate.state_for_day(tuesday).can_open("i") is True

    assert await live_state.apply_due_universe(iid, now=datetime(2026, 1, 13, 9, 0), trading_day=tuesday) is True
    state = await _universe_state(release_db, iid)
    assert state.active_symbols == ["i", "rb"] and state.exit_only_symbols == []
    after = await live_state.load_live_universe(iid, now=datetime(2026, 1, 13, 9, 0))
    assert after is not None and after.subscribed == ("i", "rb")
    assert after.gate.state_for_day(tuesday).can_open("i") is True
    assert await _subscriptions(release_db, iid) == {
        ("i", "1m"),
        ("i", "15m"),
        ("rb", "1m"),
        ("rb", "15m"),
    }


async def test_release_uses_initial_exit_only_effective_day_not_latest_app(release_db: Any) -> None:
    """release 的 removed_effective_day 取当前 exit-only 的最初移出生效日，不是释放日/最新应用日。"""
    _user, iid = await _seed_demand_instance(release_db, username="u-rel-day", name="auto-rel-day")
    await _apply_initial_with_exit_only(release_db, iid)  # i 在 EFFECTIVE 被移出
    tuesday = next_trading_day(EFFECTIVE)
    async with release_db.session() as session:
        state = await session.get(models.StrategyInstanceUniverse, iid)
        assert state is not None
        pending = models.StrategyInstanceUniverseApplication(
            instance_id=iid,
            snapshot_id=None,
            policy_hash=state.policy_hash,
            as_of_trading_day=EFFECTIVE,
            effective_trading_day=tuesday,
            status="PENDING",
            target_members=["rb"],
            deferred_members=[],
            applied_active=[],
            applied_exit_only=[],
            created_at=datetime(2026, 1, 12, 16, 35),
        )
        session.add(pending)
        await session.flush()
        state.staged_application_id = int(pending.id)
        state.staged_members = []
        state.revision = int(state.revision) + 1
    confirmed, _ = await live_state.confirm_staged(iid, now=datetime(2026, 1, 12, 17, 0))
    assert confirmed is True
    assert await live_state.apply_due_universe(iid, now=datetime(2026, 1, 13, 9, 0), trading_day=tuesday) is True
    state = await _universe_state(release_db, iid)
    assert state.current_application_id is not None
    async with release_db.session() as session:
        app = await session.get(models.StrategyInstanceUniverseApplication, state.current_application_id)
        assert app is not None and app.effective_trading_day == tuesday
        assert app.applied_exit_only == ["i"]

    released = await live_state.release_exit_only_symbols(iid, ACCOUNT_ID, now=datetime(2026, 1, 13, 10, 0))
    assert [row["symbol"] for row in released] == ["i"]
    # 最初移出生效日仍是 E（不是周二应用或周二释放日）。
    assert released[0]["removed_effective_day"] == EFFECTIVE.isoformat()
    async with release_db.session() as session:
        rows = (
            (
                await session.execute(
                    select(models.StrategyInstanceUniverseRelease).where(
                        models.StrategyInstanceUniverseRelease.instance_id == iid
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1 and rows[0].removed_effective_day == EFFECTIVE
        audit = (
            (
                await session.execute(
                    select(models.AuditLog).where(models.AuditLog.action == "strategy.universe.released")
                )
            )
            .scalars()
            .first()
        )
        assert audit is not None and audit.detail["effective_trading_day"] == EFFECTIVE.isoformat()
