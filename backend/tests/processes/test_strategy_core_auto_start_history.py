"""滚动名单 auto 启动：新实例 staged SDK 视图与历史缺失/空 fail-closed 分类。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from futures_trading.common.trading_calendar import next_trading_day
from futures_trading.processes import strategy_core_bars as core_bars
from futures_trading.processes import strategy_core_universe as core_universe
from futures_trading.trading.application.strategy.live import strategy_live_service as live_service
from futures_trading.trading.application.strategy.live.strategy_live_runtime import create_live_runtime
from futures_trading.trading.application.strategy.universe import live_state
from futures_trading.trading.infrastructure.market_data import parquet_store
from futures_trading.trading.infrastructure.persistence import models
from tests.processes._universe_live_support import (
    AS_OF,
    EFFECTIVE,
    activate_instance,
    bar,
    create_auto_code_instance,
    make_account,
    make_user,
    seed_snapshot,
)
from tests.processes.test_strategy_core_auto_start import (
    _load_live_instance_for_test,
    _pin_universe_now,
    _universe_coordinator,
    _UniverseTestHost,
)
from tests.processes.test_strategy_core_universe import (
    _apps,
    _load_instance_row,
    _state,
)
from tests.support.strategy_db import patch_strategy_service_db

pytestmark = [pytest.mark.asyncio, pytest.mark.db]


@pytest.fixture
async def _history_auto_start_db(db: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    patch_strategy_service_db(monkeypatch, db)
    monkeypatch.setattr(core_universe, "database", db)
    return db


AUTO_START_SDK_PROBE = """
from futures_trading.strategy_sdk import Strategy, CodeContext, Bar

class UniverseLiveDemo(Strategy):
    def on_start(self, ctx: CodeContext) -> None:
        m = ctx.membership()
        ctx.save_state({
            "start_active": sorted(m.active),
            "start_exit_only": sorted(m.exit_only),
            "start_staged": sorted(m.staged),
            "start_entry_blocked": bool(m.entry_blocked),
            "start_effective": m.effective_trading_day.isoformat() if m.effective_trading_day else None,
            "start_instruments": sorted(ctx.instruments().keys()),
        })

    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        m = ctx.membership()
        ctx.save_state({
            "bar_active": sorted(m.active),
            "bar_staged": sorted(m.staged),
            "bar_instruments": sorted(ctx.instruments().keys()),
        })
"""


async def test_new_instance_pending_staged_visible_in_sdk_before_start_and_clears_at_e(
    _history_auto_start_db: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新实例无 current 帧（仅 PENDING 目标）：E 前 SDK 看到 staged、active 仍空；E 后切换。"""
    user = await make_user(_history_auto_start_db, "u-new-staged")
    iid = await create_auto_code_instance(
        _history_auto_start_db, user, name="auto-new-staged", source_code=AUTO_START_SDK_PROBE
    )
    await make_account(_history_auto_start_db, 95, owner_id=int(user.id))
    await activate_instance(_history_auto_start_db, iid, account_id=95)
    coordinator = _universe_coordinator(tmp_path, ("rb", "cu"), day=AS_OF)
    await coordinator.tick(datetime(2026, 1, 9, 16, 35))
    state = await _state(_history_auto_start_db, iid)
    assert state.current_application_id is None and state.active_symbols == []
    assert state.staged_members == ["cu", "rb"] and state.entry_blocked is False

    fixed = datetime(2026, 1, 9, 17, 0)
    _pin_universe_now(monkeypatch, fixed)

    class _FixedMorning(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return fixed if tz is None else fixed.replace(tzinfo=tz)

    monkeypatch.setattr(live_service, "database", _history_auto_start_db)
    monkeypatch.setattr(live_service, "datetime", _FixedMorning)
    live = await live_service.load_live_instance(iid)
    assert live is not None and live.universe is not None
    assert live.universe.staged == frozenset({"rb", "cu"})
    initial = live.universe.gate.initial_state()
    assert initial.active == frozenset() and initial.exit_only == frozenset()
    assert initial.staged == frozenset({"rb", "cu"}) and initial.entry_blocked is False
    assert initial.effective_trading_day is None
    pre_day = live.universe.gate.state_for_day(AS_OF)
    assert pre_day.active == frozenset() and pre_day.staged == frozenset({"rb", "cu"})
    e_frame = live.universe.gate.state_for_day(EFFECTIVE)
    assert e_frame.active == frozenset({"rb", "cu"}) and e_frame.staged == frozenset()
    assert e_frame.effective_trading_day == EFFECTIVE and e_frame.entry_blocked is False

    runtime = create_live_runtime(live.spec, bars={}, universe=live.universe)
    runtime.enable_live()
    membership = runtime.gate_membership()
    assert membership.active == frozenset() and membership.exit_only == frozenset()
    assert membership.staged == frozenset({"rb", "cu"}) and membership.entry_blocked is False
    assert membership.effective_trading_day is None
    assert set(runtime.gate_instruments()) == {"rb", "cu"}
    init = runtime._sandbox_init_payload()
    assert init["universe"] == {
        "active": [],
        "exit_only": [],
        "staged": ["cu", "rb"],
        "entry_blocked": False,
        "effective_trading_day": None,
    }
    assert set(init["instruments"]) == {"rb", "cu"}
    assert set(init["symbols"]) == {"rb", "cu"}
    context = runtime._worker_context("rb", "demo")
    assert context["universe"]["staged"] == ["cu", "rb"] and context["universe"]["active"] == []
    assert set(context["instruments"]) == {"rb", "cu"}

    # 实际触发 SDK on_start：初始 staged 可见、active 仍空；on_bar 同样口径。
    signal = bar("rb", 15, datetime(2026, 1, 9, 14, 45), "3500")
    runtime.on_signal_bar(signal, "demo")
    sdk_state = runtime.rule_state("rb", "demo")
    assert sdk_state["start_active"] == [] and sdk_state["start_staged"] == ["cu", "rb"]
    assert sdk_state["start_entry_blocked"] is False and sdk_state["start_effective"] is None
    assert sdk_state["start_instruments"] == ["cu", "rb"]
    assert sdk_state["bar_active"] == [] and sdk_state["bar_staged"] == ["cu", "rb"]

    # E 边界：先确认预置（cutoff 前）再 apply_due_universe；E 首根起 active=target、staged 清空。
    confirmed, _ = await live_state.confirm_staged(iid, now=datetime(2026, 1, 9, 17, 0))
    assert confirmed is True
    assert await live_state.apply_due_universe(iid, now=datetime(2026, 1, 12, 9, 0), trading_day=EFFECTIVE) is True
    state = await _state(_history_auto_start_db, iid)
    assert state.current_application_id is not None and set(state.active_symbols) == {"rb", "cu"}
    assert state.exit_only_symbols == [] and state.staged_members == []
    reloaded = await live_service.load_live_instance(iid)
    assert reloaded is not None and reloaded.universe is not None
    assert reloaded.universe.staged == frozenset()
    after_initial = reloaded.universe.gate.initial_state()
    assert after_initial.active == frozenset({"rb", "cu"}) and after_initial.staged == frozenset()
    assert after_initial.effective_trading_day == EFFECTIVE

    e_bar = bar("rb", 15, datetime(2026, 1, 12, 9, 0), "3500")
    runtime.prepare_universe_bar(e_bar)
    after = runtime.gate_membership()
    assert after.staged == frozenset() and after.active == frozenset({"rb", "cu"})
    assert after.effective_trading_day == EFFECTIVE
    assert set(runtime.gate_instruments()) == {"rb", "cu"}
    runtime.on_signal_bar(e_bar, "demo")
    sdk_after = runtime.rule_state("rb", "demo")
    assert sdk_after["start_staged"] == ["cu", "rb"]  # on_start 只调用一次
    assert sdk_after["bar_active"] == ["cu", "rb"] and sdk_after["bar_staged"] == []


_HISTORY_FAILURE_CASES = (
    ("rb", "1m", "missing", "blocked"),
    ("i", "15m", "empty", "blocked"),
    ("cu", "1m", "missing", "deferred"),
    ("cu", "15m", "empty", "deferred"),
)


@pytest.mark.parametrize(
    ("bad_symbol", "bad_timeframe", "bad_kind", "expected"),
    _HISTORY_FAILURE_CASES,
)
async def test_auto_start_history_missing_or_empty_classified_by_membership(
    _history_auto_start_db: Any,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    bad_symbol: str,
    bad_timeframe: str,
    bad_kind: str,
    expected: str,
) -> None:
    """既有成员缺失/空 → 全局 blocked；staged 缺失/空 → 仅 defer（真实 Parquet loader 口径）。"""
    case_id = f"{bad_symbol}-{bad_timeframe}-{bad_kind}"
    user = await make_user(_history_auto_start_db, f"u-hist-{case_id}")
    await seed_snapshot(_history_auto_start_db, as_of=AS_OF, effective=EFFECTIVE, members=("rb",))
    iid = await create_auto_code_instance(_history_auto_start_db, user, name=f"auto-hist-{case_id}")
    await make_account(_history_auto_start_db, 96, owner_id=int(user.id))
    await activate_instance(_history_auto_start_db, iid, account_id=96)
    assert await live_state.restore_initial_seed(iid, now=datetime(2026, 1, 12, 10, 0), trading_day=EFFECTIVE)
    async with _history_auto_start_db.session() as session:
        state = await session.get(models.StrategyInstanceUniverse, iid)
        instance = await _load_instance_row(session, iid)
        assert state is not None and state.current_application_id is not None
        app = await session.get(models.StrategyInstanceUniverseApplication, state.current_application_id)
        assert app is not None
        app.applied_exit_only = ["i"]
        state.exit_only_symbols = ["i"]
        instance.subscriptions = live_state.subscriptions_for_symbols(instance, {"rb", "i"})

    members = ("rb", "cu") if expected == "deferred" else ("rb",)
    await _universe_coordinator(tmp_path, members).tick(datetime(2026, 1, 12, 16, 35))
    fixed = datetime(2026, 1, 12, 17, 0)
    _pin_universe_now(monkeypatch, fixed)
    monkeypatch.setattr(parquet_store, "DATA_ROOT", tmp_path / "history-data")
    for symbol in ("rb", "i", "cu"):
        for timeframe, minutes in (("1m", 1), ("15m", 15)):
            if (symbol, timeframe) == (bad_symbol, bad_timeframe):
                if bad_kind == "empty":
                    parquet_store.save_bars(parquet_store.bars_to_df([]), symbol, timeframe)
                continue
            history_bar = bar(symbol, minutes, datetime(2026, 1, 12, 10, 0), "3500")
            parquet_store.save_bars(parquet_store.bars_to_df([history_bar]), symbol, timeframe)
    monkeypatch.setattr(core_bars, "read_dirty_entries_strict", lambda: [])
    monkeypatch.setattr(core_bars, "entries_consistency_issues", lambda *_args, **_kwargs: [])

    live = await _load_live_instance_for_test(_history_auto_start_db, monkeypatch, iid)
    assert live.universe is not None
    prepared, history = await _UniverseTestHost()._prepare_auto_live_start(live)
    assert prepared.universe is not None
    state = await _state(_history_auto_start_db, iid)
    tuesday = next_trading_day(EFFECTIVE)
    tuesday_apps = [item for item in await _apps(_history_auto_start_db, iid) if item.effective_trading_day == tuesday]
    assert len(tuesday_apps) == 1
    if expected == "blocked":
        assert prepared.universe.block_now is True
        assert prepared.universe.block_reason == "UNIVERSE_DATA_UNAVAILABLE"
        assert state.entry_blocked is True and state.entry_blocked_reason == "UNIVERSE_DATA_UNAVAILABLE"
        assert state.active_symbols == ["rb"] and state.exit_only_symbols == ["i"]
        assert state.staged_members == []
        assert tuesday_apps[0].status == "BLOCKED_GLOBAL"
        assert tuesday_apps[0].reason == "UNIVERSE_DATA_UNAVAILABLE"
        blocked_state = prepared.universe.gate.state_for_day(tuesday)
        assert blocked_state.entry_blocked is True
        assert blocked_state.open_denial("rb") == "UNIVERSE_ENTRY_BLOCKED"
        assert blocked_state.active == frozenset({"rb"}) and blocked_state.exit_only == frozenset({"i"})
    else:
        assert prepared.universe.block_now is False and prepared.universe.staged == frozenset()
        assert set(prepared.symbols) == {"rb", "i"}
        assert set(history) == {("rb", "1m"), ("rb", "15m"), ("i", "1m"), ("i", "15m")}
        assert state.entry_blocked is False and state.staged_members == []
        assert state.active_symbols == ["rb"] and state.exit_only_symbols == ["i"]
        assert tuesday_apps[0].status == "PENDING" and tuesday_apps[0].target_members == ["rb"]
        assert tuesday_apps[0].deferred_members == ["cu"] and tuesday_apps[0].staged_at is not None
        gate = prepared.universe.gate
        assert gate.state_for_day(tuesday).active == frozenset({"rb"})
        assert gate.state_for_day(tuesday).staged == frozenset()
