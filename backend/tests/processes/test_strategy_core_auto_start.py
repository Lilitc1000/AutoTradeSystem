"""滚动名单 auto 启动预置分类（staged defer / 既有成员失败 blocked）、SDK staged 与 E 边界重试。"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import pytest
from sqlalchemy import func, select

from futures_trading.common.trading_calendar import next_trading_day
from futures_trading.processes import strategy_core_bars as core_bars
from futures_trading.processes import strategy_core_universe as core_universe
from futures_trading.processes.strategy_core_bars import StrategyBarsMixin
from futures_trading.processes.strategy_core_universe import StrategyUniverseMixin, UniverseCoordinator
from futures_trading.trading.application.strategy.live import strategy_live_service as live_service
from futures_trading.trading.application.strategy.live.strategy_live_runtime import create_live_runtime
from futures_trading.trading.application.strategy.universe import live_state
from futures_trading.trading.infrastructure.persistence import models
from tests.processes._universe_live_support import (
    AS_OF,
    EFFECTIVE,
    activate_instance,
    bar,
    create_auto_code_instance,
    make_account,
    make_resolution,
    make_user,
    seed_snapshot,
)
from tests.processes.test_strategy_core_universe import (
    _apps,
    _load_instance_row,
    _make_universe_coordinator,
    _state,
    _write_marker,
)
from tests.support.strategy_db import patch_strategy_service_db

pytestmark = [pytest.mark.asyncio, pytest.mark.db]


@pytest.fixture
async def auto_start_db(db: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    patch_strategy_service_db(monkeypatch, db)
    monkeypatch.setattr(core_universe, "database", db)
    return db


# ---------------------------------------------------------------------- auto 启动分类 / E 边界
class _UniverseTestHost(StrategyBarsMixin, StrategyUniverseMixin):
    def __init__(self) -> None:
        self.logger = logging.getLogger("tests.strategy_core_universe")
        self.stopped = False


class _BoundaryRuntime:
    def __init__(self) -> None:
        self.due = True
        self.marks = 0

    def universe_boundary_due(self, _ts: datetime) -> bool:
        return self.due

    def mark_universe_boundary_applied(self) -> None:
        self.due = False
        self.marks += 1


class _FixedDateTime(datetime):
    """load_live_instance 显式取 datetime.now() 构造 gate；测试固定到 E 17:00（cutoff 前）。"""

    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        fixed = datetime(2026, 1, 12, 17, 0)
        return fixed if tz is None else fixed.replace(tzinfo=tz)


async def _load_live_instance_for_test(db: Any, monkeypatch: pytest.MonkeyPatch, iid: str) -> Any:
    monkeypatch.setattr(live_service, "database", db)
    monkeypatch.setattr(live_service, "datetime", _FixedDateTime)
    live = await live_service.load_live_instance(iid)
    assert live is not None
    return live


def _pin_universe_now(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(live_state, "_now", lambda value=None: value if value is not None else moment)


def _universe_coordinator(tmp_path: Any, members: tuple[str, ...], *, day: date = EFFECTIVE) -> UniverseCoordinator:
    _write_marker(tmp_path, day=day)
    return _make_universe_coordinator(
        tmp_path, lambda policy, as_of, **_kw: make_resolution(policy, as_of, member_symbols=members)
    )


async def _seed_active_rb_exit_i(auto_start_db: Any, *, name: str, account_id: int) -> tuple[Any, str]:
    """active=[rb] + exit_only=[i]（模拟一次移出已生效），并绑定账号便于 load_live_instance。"""
    user = await make_user(auto_start_db, f"u-{name}")
    await seed_snapshot(auto_start_db, as_of=AS_OF, effective=EFFECTIVE, members=("rb",))
    iid = await create_auto_code_instance(auto_start_db, user, name=name)
    await make_account(auto_start_db, account_id, owner_id=int(user.id))
    await activate_instance(auto_start_db, iid, account_id=account_id)
    assert await live_state.restore_initial_seed(iid, now=datetime(2026, 1, 12, 10, 0), trading_day=EFFECTIVE)
    async with auto_start_db.session() as session:
        state = await session.get(models.StrategyInstanceUniverse, iid)
        instance = await _load_instance_row(session, iid)
        assert state is not None and state.current_application_id is not None
        app = await session.get(models.StrategyInstanceUniverseApplication, state.current_application_id)
        assert app is not None
        app.applied_exit_only = ["i"]
        state.exit_only_symbols = ["i"]
        instance.subscriptions = live_state.subscriptions_for_symbols(instance, {"rb", "i"})
    return user, iid


async def test_auto_start_staged_dirty_defers_only_new_symbol(
    auto_start_db: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新增 staged 品种 dirty → 只 defer 该品种；既有 active 仍可开仓、pending 正常确认。"""
    user = await make_user(auto_start_db, "u-staged-dirty")
    await seed_snapshot(auto_start_db, as_of=AS_OF, effective=EFFECTIVE, members=("rb",))
    iid = await create_auto_code_instance(auto_start_db, user, name="auto-staged-dirty")
    await make_account(auto_start_db, 91, owner_id=int(user.id))
    await activate_instance(auto_start_db, iid, account_id=91)
    assert await live_state.restore_initial_seed(iid, now=datetime(2026, 1, 12, 10, 0), trading_day=EFFECTIVE)
    coordinator = _universe_coordinator(tmp_path, ("rb", "cu"))
    await coordinator.tick(datetime(2026, 1, 12, 16, 35))
    tuesday = next_trading_day(EFFECTIVE)
    state = await _state(auto_start_db, iid)
    assert state.staged_members == ["cu"]

    fixed = datetime(2026, 1, 12, 17, 0)
    _pin_universe_now(monkeypatch, fixed)
    live = await _load_live_instance_for_test(auto_start_db, monkeypatch, iid)
    assert live.universe is not None and live.universe.staged == frozenset({"cu"})
    assert set(live.symbols) == {"cu", "rb"}

    monkeypatch.setattr(core_bars, "read_dirty_entries_strict", lambda: [{"symbol": "cu", "late_interval": "1m"}])
    monkeypatch.setattr(
        core_bars,
        "entries_consistency_issues",
        lambda symbol, _entries, **_kwargs: ["cu dirty"] if symbol == "cu" else [],
    )

    def _healthy_history(symbol: str, timeframe: str) -> list[Any]:
        minutes = 15 if timeframe == "15m" else 1
        return [bar(symbol, minutes, datetime(2026, 1, 12, 10, 0), "3500")]

    monkeypatch.setattr(core_universe, "load_bars", _healthy_history)
    host = _UniverseTestHost()
    prepared, history = await host._prepare_auto_live_start(live)
    assert prepared.universe is not None
    assert prepared.universe.staged == frozenset()
    assert set(prepared.symbols) == {"rb"}
    assert set(history) == {("rb", "1m"), ("rb", "15m")}
    state = await _state(auto_start_db, iid)
    assert state.active_symbols == ["rb"] and state.exit_only_symbols == []
    assert state.entry_blocked is False and state.staged_members == []
    tuesday_app = [app for app in await _apps(auto_start_db, iid) if app.effective_trading_day == tuesday]
    assert len(tuesday_app) == 1 and tuesday_app[0].status == "PENDING"
    assert tuesday_app[0].target_members == ["rb"] and tuesday_app[0].deferred_members == ["cu"]
    assert tuesday_app[0].staged_at is not None
    async with auto_start_db.session() as session:
        instance = await _load_instance_row(session, iid)
        assert instance is not None
        assert {(item["symbol"], item["interval"]) for item in instance.subscriptions} == {
            ("rb", "1m"),
            ("rb", "15m"),
        }
    gate = prepared.universe.gate
    assert gate.state_for_day(tuesday).active == frozenset({"rb"})
    assert gate.state_for_day(tuesday).staged == frozenset()
    assert gate.state_for_day(EFFECTIVE).can_open("rb")


async def test_auto_start_existing_exit_only_history_failure_blocks_all_new_opens(
    auto_start_db: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """既有 exit-only 品种历史失败 → 保留订阅/退出/保护、阻断全部新开、告警且幂等。"""
    _user, iid = await _seed_active_rb_exit_i(auto_start_db, name="existing-fail", account_id=92)
    coordinator = _universe_coordinator(tmp_path, ("rb",))
    await coordinator.tick(datetime(2026, 1, 12, 16, 35))
    tuesday = next_trading_day(EFFECTIVE)
    fixed = datetime(2026, 1, 12, 17, 0)
    _pin_universe_now(monkeypatch, fixed)
    live = await _load_live_instance_for_test(auto_start_db, monkeypatch, iid)
    assert live.universe is not None and live.universe.pending_status == "PENDING"
    assert set(live.symbols) == {"i", "rb"}

    monkeypatch.setattr(core_bars, "read_dirty_entries_strict", lambda: [])
    monkeypatch.setattr(core_bars, "entries_consistency_issues", lambda *_args, **_kwargs: [])

    def _load_fail_for_exit_only(symbol: str, timeframe: str) -> list[Any]:
        if symbol == "i":
            raise OSError("history disk down")
        minutes = 15 if timeframe == "15m" else 1
        return [bar(symbol, minutes, datetime(2026, 1, 12, 10, 0), "3500")]

    monkeypatch.setattr(core_universe, "load_bars", _load_fail_for_exit_only)
    host = _UniverseTestHost()
    prepared, history = await host._prepare_auto_live_start(live)
    assert prepared.universe is not None and prepared.universe.block_now is True
    assert prepared.universe.block_reason == "UNIVERSE_DATA_UNAVAILABLE"
    assert set(prepared.symbols) == {"i", "rb"}
    assert set(history) == {("rb", "1m"), ("rb", "15m")}
    state = await _state(auto_start_db, iid)
    assert state.entry_blocked is True and state.entry_blocked_reason == "UNIVERSE_DATA_UNAVAILABLE"
    assert state.active_symbols == ["rb"] and state.exit_only_symbols == ["i"]
    assert state.staged_application_id is None and state.staged_members == []
    tuesday_app = [app for app in await _apps(auto_start_db, iid) if app.effective_trading_day == tuesday]
    assert len(tuesday_app) == 1 and tuesday_app[0].status == "BLOCKED_GLOBAL"
    assert tuesday_app[0].reason == "UNIVERSE_DATA_UNAVAILABLE"
    async with auto_start_db.session() as session:
        instance = await _load_instance_row(session, iid)
        assert instance is not None
        assert {(item["symbol"], item["interval"]) for item in instance.subscriptions} == {
            ("i", "1m"),
            ("i", "15m"),
            ("rb", "1m"),
            ("rb", "15m"),
        }
        audits = (
            await session.execute(
                select(func.count())
                .select_from(models.AuditLog)
                .where(models.AuditLog.action == "universe.existing_history_failed")
            )
        ).scalar_one()
        risks = (
            await session.execute(
                select(func.count())
                .select_from(models.RiskEvent)
                .where(models.RiskEvent.rule == "UNIVERSE_HISTORY_FAILED")
            )
        ).scalar_one()
        assert audits == 1 and risks == 1
    gate = prepared.universe.gate
    for day in (EFFECTIVE, tuesday):
        blocked_state = gate.state_for_day(day)
        assert blocked_state.entry_blocked is True
        assert blocked_state.open_denial("rb") == "UNIVERSE_ENTRY_BLOCKED"
        assert blocked_state.active == frozenset({"rb"}) and blocked_state.exit_only == frozenset({"i"})
        assert blocked_state.staged == frozenset()
    runtime = create_live_runtime(prepared.spec, bars=history, universe=prepared.universe)
    runtime.enable_live()
    assert runtime.accepts_symbol("i") is True
    assert runtime.universe_open_denial("rb", datetime(2026, 1, 12, 21, 0)) == "UNIVERSE_ENTRY_BLOCKED"
    assert runtime.gate_membership().entry_blocked is True

    # 幂等：同一失败重复启动准备不重复 revision/audit/risk。
    revision = state.revision
    host2 = _UniverseTestHost()
    prepared2, _ = await host2._prepare_auto_live_start(prepared)
    assert prepared2.universe is not None and prepared2.universe.block_now is True
    state2 = await _state(auto_start_db, iid)
    assert state2.revision == revision and state2.entry_blocked is True
    async with auto_start_db.session() as session:
        audits2 = (
            await session.execute(
                select(func.count())
                .select_from(models.AuditLog)
                .where(models.AuditLog.action == "universe.existing_history_failed")
            )
        ).scalar_one()
        risks2 = (
            await session.execute(
                select(func.count())
                .select_from(models.RiskEvent)
                .where(models.RiskEvent.rule == "UNIVERSE_HISTORY_FAILED")
            )
        ).scalar_one()
        assert audits2 == 1 and risks2 == 1


async def test_live_code_pending_staged_visible_in_sdk_and_clears_at_e(
    auto_start_db: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DB 驱动的 PENDING staged 必须进入当前帧 membership().staged / instruments。"""
    user = await make_user(auto_start_db, "u-sdk-staged")
    await seed_snapshot(auto_start_db, as_of=AS_OF, effective=EFFECTIVE, members=("rb",))
    iid = await create_auto_code_instance(auto_start_db, user, name="auto-sdk-staged")
    await make_account(auto_start_db, 93, owner_id=int(user.id))
    await activate_instance(auto_start_db, iid, account_id=93)
    assert await live_state.restore_initial_seed(iid, now=datetime(2026, 1, 12, 10, 0), trading_day=EFFECTIVE)
    coordinator = _universe_coordinator(tmp_path, ("rb", "cu"))
    await coordinator.tick(datetime(2026, 1, 12, 16, 35))
    confirmed, _ = await live_state.confirm_staged(iid, now=datetime(2026, 1, 12, 17, 0))
    assert confirmed is True
    _pin_universe_now(monkeypatch, datetime(2026, 1, 12, 17, 0))
    live = await _load_live_instance_for_test(auto_start_db, monkeypatch, iid)
    assert live.universe is not None and live.universe.staged == frozenset({"cu"})
    runtime = create_live_runtime(live.spec, bars={}, universe=live.universe)
    runtime.enable_live()
    membership = runtime.gate_membership()
    assert membership.active == frozenset({"rb"}) and membership.staged == frozenset({"cu"})
    assert {"rb", "cu"} <= set(runtime.gate_instruments())
    init = runtime._sandbox_init_payload()
    assert init["universe"]["staged"] == ["cu"]
    assert {"rb", "cu"} <= set(init["instruments"])
    context = runtime._worker_context("rb", "demo")
    assert context["universe"]["staged"] == ["cu"]
    assert {"rb", "cu"} <= set(context["instruments"])

    e_bar = bar("rb", 15, datetime(2026, 1, 13, 9, 0), "3500")
    runtime.prepare_universe_bar(e_bar)
    after = runtime.gate_membership()
    assert after.staged == frozenset() and after.active == frozenset({"rb", "cu"})
    assert {"rb", "cu"} <= set(runtime.gate_instruments())


async def test_boundary_apply_failure_keeps_due_and_retries(
    auto_start_db: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E 边界 DB apply 失败不得标记 applied；下一根 bar 重试成功后才消费 due。"""
    user = await make_user(auto_start_db, "u-boundary-retry")
    await seed_snapshot(auto_start_db, as_of=AS_OF, effective=EFFECTIVE, members=("rb",))
    iid = await create_auto_code_instance(auto_start_db, user, name="auto-boundary-retry")
    await make_account(auto_start_db, 94, owner_id=int(user.id))
    await activate_instance(auto_start_db, iid, account_id=94)
    assert await live_state.restore_initial_seed(iid, now=datetime(2026, 1, 12, 10, 0), trading_day=EFFECTIVE)
    coordinator = _universe_coordinator(tmp_path, ("rb", "cu"))
    await coordinator.tick(datetime(2026, 1, 12, 16, 35))
    confirmed, _ = await live_state.confirm_staged(iid, now=datetime(2026, 1, 12, 17, 0))
    assert confirmed is True
    _pin_universe_now(monkeypatch, datetime(2026, 1, 12, 17, 0))
    live = await _load_live_instance_for_test(auto_start_db, monkeypatch, iid)
    tuesday = next_trading_day(EFFECTIVE)
    e_bar = bar("rb", 15, datetime(2026, 1, 13, 9, 0), "3500")
    host = _UniverseTestHost()
    rt = _BoundaryRuntime()
    real_apply = core_universe.apply_due_universe

    async def _boom(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("apply failed")

    monkeypatch.setattr(core_universe, "apply_due_universe", _boom)
    assert await host._ensure_universe_boundary(rt, live, e_bar) is False
    assert rt.marks == 0 and rt.due is True
    state = await _state(auto_start_db, iid)
    assert state.active_symbols == ["rb"] and state.current_application_id is not None
    tuesday_statuses = {app.status for app in await _apps(auto_start_db, iid) if app.effective_trading_day == tuesday}
    assert tuesday_statuses == {"PENDING"}

    monkeypatch.setattr(core_universe, "apply_due_universe", real_apply)
    assert await host._ensure_universe_boundary(rt, live, e_bar) is True
    assert rt.marks == 1 and rt.due is False
    state = await _state(auto_start_db, iid)
    assert set(state.active_symbols) == {"rb", "cu"}
    assert state.exit_only_symbols == [] and state.entry_blocked is False
    tuesday_apps = [app for app in await _apps(auto_start_db, iid) if app.effective_trading_day == tuesday]
    assert len(tuesday_apps) == 1 and tuesday_apps[0].status == "APPLIED"

    # 已标记 applied：再次调用不再重复 apply/标记。
    assert await host._ensure_universe_boundary(rt, live, e_bar) is True
    assert rt.marks == 1
