"""滚动名单 live 协调器验收 W-RU-12 / W-RU-14：维护水位、after-close 评估/预置/阻断/恢复/零成员
与实例 universe 接口真实状态。"""

from __future__ import annotations

import json
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, select

from futures_trading.common.trading_calendar import next_trading_day
from futures_trading.processes import maintenance
from futures_trading.processes import strategy_core_universe as core_universe
from futures_trading.processes.strategy_core_universe import UniverseCoordinator
from futures_trading.trading.application.strategy.universe import live_state
from futures_trading.trading.application.strategy.universe.instance import (
    get_instance_universe,
)
from futures_trading.trading.application.strategy.universe.marker import (
    read_maintenance_marker,
    write_maintenance_marker,
)
from futures_trading.trading.domain.universe import UniverseError
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.router import universe as universe_router
from tests.processes._universe_live_support import (
    AS_OF,
    EFFECTIVE,
    HIGH_THRESHOLD_HASH,
    HIGH_THRESHOLD_POLICY,
    POLICY_HASH,
    activate_instance,
    create_auto_code_instance,
    make_resolution,
    make_user,
    seed_snapshot,
)
from tests.processes.maintenance_fakes import FakeLockRedis, FakeRunner, _control
from tests.support.strategy_db import patch_strategy_service_db

pytestmark = [pytest.mark.asyncio, pytest.mark.db]


@pytest.fixture
async def cdb(db: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    patch_strategy_service_db(monkeypatch, db)
    monkeypatch.setattr(core_universe, "database", db)
    return db


def _marker_path(tmp_path: Any) -> Any:
    return tmp_path / "universe" / "maintenance_finalized.json"


def _write_marker(tmp_path: Any, day: date = AS_OF) -> None:
    write_maintenance_marker(
        day,
        verify_ok=True,
        finalized_at=datetime(day.year, day.month, day.day, 16, 30),
        path=_marker_path(tmp_path),
    )


def _make_universe_coordinator(tmp_path: Any, resolver: Any) -> UniverseCoordinator:
    return UniverseCoordinator(marker_path=_marker_path(tmp_path), resolver=resolver, poll_seconds=0.01)


async def _state(db: Any, instance_id: str) -> models.StrategyInstanceUniverse:
    async with db.session() as session:
        row = await session.get(models.StrategyInstanceUniverse, instance_id)
        assert row is not None
        return row


async def _load_instance_row(session: Any, instance_id: str) -> models.StrategyInstance:
    row = (
        await session.execute(select(models.StrategyInstance).where(models.StrategyInstance.instance_id == instance_id))
    ).scalar_one_or_none()
    assert row is not None
    return row


async def _apps(db: Any, instance_id: str) -> list[models.StrategyInstanceUniverseApplication]:
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(models.StrategyInstanceUniverseApplication)
                    .where(models.StrategyInstanceUniverseApplication.instance_id == instance_id)
                    .order_by(models.StrategyInstanceUniverseApplication.effective_trading_day)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)


# ---------------------------------------------------------------------- 维护 marker
async def test_marker_roundtrip_and_corrupt_is_none(tmp_path: Any) -> None:
    path = _marker_path(tmp_path)
    assert read_maintenance_marker(path=path) is None
    write_maintenance_marker(AS_OF, verify_ok=False, finalized_at=datetime(2026, 1, 9, 16, 30), path=path)
    marker = read_maintenance_marker(path=path)
    assert marker is not None and marker.trading_day == AS_OF and marker.verify_ok is False
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["trading_day"] == "2026-01-09" and payload["verify_ok"] is False and "finalized_at" in payload
    path.write_text("{broken", encoding="utf-8")
    assert read_maintenance_marker(path=path) is None
    # 原子写：不留中间文件，且覆盖写可读。
    write_maintenance_marker(AS_OF, verify_ok=True, path=path)
    rewritten = read_maintenance_marker(path=path)
    assert rewritten is not None and rewritten.verify_ok is True
    assert [p.name for p in path.parent.iterdir()] == ["maintenance_finalized.json"]


def _isolate_maintenance(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    roll_path = tmp_path / "main_contract_history.json"
    roll_path.write_text(json.dumps({"rb": {"2026-11-06": "rb2601"}}), encoding="utf-8")
    monkeypatch.setattr(maintenance, "ROLL_MAP_PATH", roll_path)
    monkeypatch.setattr(maintenance, "DERIVED_CONSISTENCY_REPORT_DIR", tmp_path / "consistency")
    monkeypatch.setenv(maintenance.ROLL_MAP_ENV, "1")
    monkeypatch.setattr(maintenance, "_check_last_bar_integrity", lambda *_a, **_k: [])
    monkeypatch.setattr(maintenance, "known_symbols", lambda: [])
    monkeypatch.setattr(maintenance.derived_repair, "read_dirty_entries", lambda *_a, **_k: [])
    monkeypatch.setattr(maintenance.derived_repair, "_redis_connection", lambda: FakeLockRedis())
    monkeypatch.setattr(
        maintenance.derived_repair,
        "repair_symbols",
        lambda *_a, **_k: SimpleNamespace(repaired=[], deferred=[], failed=[]),
    )


async def test_maintenance_writes_marker_even_when_verify_fails(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_maintenance(tmp_path, monkeypatch)
    marker_path = tmp_path / "universe" / "maintenance_finalized.json"
    day = date(2026, 11, 6)
    _actions, control = _control()
    ok = maintenance.daily_maintenance(
        runner=FakeRunner(), control=control, today=day, universe_marker_path=marker_path
    )
    assert ok is True
    marker = read_maintenance_marker(path=marker_path)
    assert marker is not None and marker.trading_day == day and marker.verify_ok is True

    failed = maintenance.daily_maintenance(
        runner=FakeRunner({"verify_data.py --cross": False}),
        control=control,
        today=day,
        universe_marker_path=marker_path,
    )
    assert failed is False  # verify 失败仍让维护返回 FAIL（不假绿）
    marker = read_maintenance_marker(path=marker_path)
    assert marker is not None and marker.verify_ok is False  # 但数据已 final，marker 照写


# ---------------------------------------------------------------------- 评估/预置/生效
async def test_after_close_stages_then_applies_at_first_session_boundary(cdb: Any, tmp_path: Any) -> None:
    user = await make_user(cdb, "u-stage")
    iid = await create_auto_code_instance(cdb, user, name="auto-stage")
    await activate_instance(cdb, iid)
    _write_marker(tmp_path)
    coordinator = _make_universe_coordinator(tmp_path, lambda policy, as_of, **_kw: make_resolution(policy, as_of))

    summary = await coordinator.tick(datetime(2026, 1, 9, 16, 35))
    assert summary["snapshots_created"] == 1
    assert summary["applications_pending"] == 1

    async with cdb.session() as session:
        snapshots = list((await session.execute(select(models.UniverseSnapshot))).scalars().all())
        assert len(snapshots) == 1
        snapshot = snapshots[0]
        assert snapshot.policy_hash == POLICY_HASH
        assert snapshot.as_of_trading_day == AS_OF and snapshot.effective_trading_day == EFFECTIVE
        assert snapshot.member_count == 1
        apps = list((await session.execute(select(models.StrategyInstanceUniverseApplication))).scalars().all())
        assert len(apps) == 1
        app = apps[0]
        assert app.status == "PENDING" and app.snapshot_id == snapshot.id
        assert app.effective_trading_day == EFFECTIVE and app.target_members == ["rb"] and app.staged_at is None
        state = await session.get(models.StrategyInstanceUniverse, iid)
        assert state is not None
        assert state.staged_application_id == app.id
        assert state.staged_members == ["rb"] and state.staged_removed == []
        assert state.entry_blocked is False and state.entry_blocked_reason is None
        assert state.last_evaluated_for == AS_OF
        instance = await _load_instance_row(session, state.instance_id)
        assert instance is not None
        # auto 订阅由 state 派生：pending additions 提前订阅，不含 symbols 回退。
        assert instance.subscriptions == [
            {"symbol": "rb", "interval": "15m"},
            {"symbol": "rb", "interval": "1m"},
        ]
        revision = state.revision
        assert revision >= 1

    # 幂等：重复 tick 不新增 snapshot/application、不递增 revision、不重复 snapshot 审计。
    await coordinator.tick(datetime(2026, 1, 9, 16, 40))
    async with cdb.session() as session:
        assert (await session.execute(select(func.count()).select_from(models.UniverseSnapshot))).scalar_one() == 1
        assert (
            await session.execute(select(func.count()).select_from(models.StrategyInstanceUniverseApplication))
        ).scalar_one() == 1
        state = await session.get(models.StrategyInstanceUniverse, iid)
        assert state is not None and state.revision == revision
        audits = list(
            (
                await session.execute(
                    select(models.AuditLog).where(models.AuditLog.action == "universe.snapshot.created")
                )
            )
            .scalars()
            .all()
        )
        assert len(audits) == 1

    # 预置前（E 前）：新符号已订阅但不可开仓；gate 当前帧仍是 blocked 空态。
    before = await live_state.load_live_universe(iid, now=datetime(2026, 1, 9, 16, 45))
    assert before is not None
    assert before.subscribed == ("rb",) and before.staged == frozenset({"rb"})
    assert before.gate.state_for_day(AS_OF).open_denial("rb") is not None
    assert before.gate.state_for_day(EFFECTIVE).active == frozenset({"rb"})

    ok, confirmed = await live_state.confirm_staged(iid, now=datetime(2026, 1, 9, 17, 0))
    assert ok is True and confirmed is not None
    assert confirmed.gate.state_for_day(EFFECTIVE).can_open("rb")
    app = (await _apps(cdb, iid))[0]
    assert app.staged_at is not None

    # DB staged_at 为 aware UTC，cutoff/now 为本地 naive；比较须 db_local，不得 TypeError。
    outcome = await coordinator._reconcile_evaluation(
        iid,
        snapshot=None,
        failure=None,
        as_of=AS_OF,
        effective=EFFECTIVE,
        cutoff=datetime(2026, 1, 9, 20, 30),
        boundary=datetime(2026, 1, 9, 21, 0),
        now=datetime(2026, 1, 9, 20, 40),
    )
    assert outcome == "none"
    assert (await _apps(cdb, iid))[0].status == "PENDING"

    # 21:00 前（边界前）不应用：trading_day_of 仍是 D。
    assert await live_state.apply_due_universe(iid, now=datetime(2026, 1, 9, 20, 45)) is False

    # E 首根（周一）：应用 → active/exit_only/订阅原子替换。
    assert await live_state.apply_due_universe(iid, now=datetime(2026, 1, 12, 9, 0)) is True
    async with cdb.session() as session:
        app = (
            await session.execute(
                select(models.StrategyInstanceUniverseApplication).where(
                    models.StrategyInstanceUniverseApplication.instance_id == iid
                )
            )
        ).scalar_one()
        assert app.status == "APPLIED" and app.applied_at is not None
        assert app.applied_active == ["rb"] and app.applied_exit_only == []
        state = await session.get(models.StrategyInstanceUniverse, iid)
        assert state is not None
        assert state.current_application_id == app.id and state.staged_application_id is None
        assert state.active_symbols == ["rb"] and state.exit_only_symbols == []
        assert state.entry_blocked is False
        assert state.initial_seed_allowed is False and state.initialized_at is not None
    live = await live_state.load_live_universe(iid, now=datetime(2026, 1, 12, 9, 0))
    assert live is not None and live.gate.state_for_day(EFFECTIVE).can_open("rb")

    data = await universe_router.instance_universe(iid, user)
    assert data["active"] == ["rb"] and data["entry_blocked"] is False
    assert data["current"]["status"] == "APPLIED"
    assert data["current"]["effective_trading_day"] == "2026-01-12"
    assert data["current"]["as_of_trading_day"] == "2026-01-09"
    assert data["current"]["exit_only_reasons"] == {}
    assert data["staged"] == []
    assert data["revision"] == (await _state(cdb, iid)).revision


async def test_cutoff_without_staged_confirmation_blocks(cdb: Any, tmp_path: Any) -> None:
    user = await make_user(cdb, "u-cutoff")
    iid = await create_auto_code_instance(cdb, user, name="auto-cutoff")
    await activate_instance(cdb, iid)
    _write_marker(tmp_path)
    coordinator = _make_universe_coordinator(tmp_path, lambda policy, as_of, **_kw: make_resolution(policy, as_of))
    await coordinator.tick(datetime(2026, 1, 9, 16, 35))
    assert (await _apps(cdb, iid))[0].status == "PENDING"

    # 20:35 已过 20:30 硬截止且 staged_at 为空 → MISSED + 全局 blocked（保留旧名单/旧订阅）。
    summary = await coordinator.tick(datetime(2026, 1, 9, 20, 35))
    assert summary["applications_blocked"] >= 1
    app = (await _apps(cdb, iid))[0]
    assert app.status == "MISSED"
    state = await _state(cdb, iid)
    assert state.entry_blocked is True and state.entry_blocked_reason == "UNIVERSE_STAGING_MISSED"
    assert state.staged_members == [] and state.staged_application_id is None
    assert state.initial_seed_allowed is False
    async with cdb.session() as session:
        instance = await _load_instance_row(session, iid)
        assert instance is not None and instance.subscriptions == []
        assert (
            await session.execute(
                select(func.count())
                .select_from(models.AuditLog)
                .where(models.AuditLog.action == "universe.application.missed")
            )
        ).scalar_one() == 1
        assert (await session.execute(select(func.count()).select_from(models.RiskEvent))).scalar_one() >= 1
    # 未加载新名单（E 帧 blocked）：E 与之后一律禁新开。
    live = await live_state.load_live_universe(iid, now=datetime(2026, 1, 9, 20, 35))
    assert live is not None
    assert live.gate.state_for_day(EFFECTIVE).entry_blocked is True
    assert live.gate.state_for_day(EFFECTIVE).active == frozenset()
    # 重复 tick 不重复写 audit/风险。
    await coordinator.tick(datetime(2026, 1, 9, 20, 45))
    async with cdb.session() as session:
        assert (await session.execute(select(func.count()).select_from(models.RiskEvent))).scalar_one() == 1


async def test_initial_seed_today_and_blocked_cannot_use_shortcut(cdb: Any, tmp_path: Any) -> None:
    user = await make_user(cdb, "u-seed")
    await seed_snapshot(cdb, as_of=AS_OF, effective=EFFECTIVE, members=("rb", "i"))
    iid = await create_auto_code_instance(cdb, user, name="auto-seed")
    await activate_instance(cdb, iid)
    coordinator = _make_universe_coordinator(tmp_path, lambda policy, as_of, **_kw: make_resolution(policy, as_of))
    # 周一盘中（无当日 marker）：E==today 且 as_of==prev(E) 的已存 READY 快照 → 初始种子直接生效。
    summary = await coordinator.tick(datetime(2026, 1, 12, 10, 0))
    assert summary["applications_seeded"] == 1
    state = await _state(cdb, iid)
    assert state.active_symbols == ["i", "rb"] and state.current_application_id is not None
    assert state.entry_blocked is False and state.initial_seed_allowed is False
    apps = await _apps(cdb, iid)
    assert len(apps) == 1 and apps[0].status == "APPLIED" and apps[0].applied_active == ["i", "rb"]
    assert apps[0].reason == "INITIAL_SEED"
    live = await live_state.load_live_universe(iid, now=datetime(2026, 1, 12, 10, 0))
    assert live is not None and live.gate.state_for_day(EFFECTIVE).can_open("rb")

    # 进入 blocked 后（无 marker + 过 cutoff）不得再用 E==today 的 READY 快照走种子捷径。
    await coordinator.tick(datetime(2026, 1, 12, 20, 35))
    state = await _state(cdb, iid)
    assert state.entry_blocked is True and state.initial_seed_allowed is False
    assert state.active_symbols == ["i", "rb"]
    assert await live_state.restore_initial_seed(iid, now=datetime(2026, 1, 12, 21, 0)) is False
    # 已 blocked 的实例即使再次出现当日快照也不能被初始种子覆盖。
    assert (await _state(cdb, iid)).current_application_id == state.current_application_id


async def test_missing_marker_after_cutoff_blocks_and_next_success_recovers(cdb: Any, tmp_path: Any) -> None:
    user = await make_user(cdb, "u-recover")
    await seed_snapshot(cdb, as_of=AS_OF, effective=EFFECTIVE, members=("rb", "i"))
    iid = await create_auto_code_instance(cdb, user, name="auto-recover")
    await activate_instance(cdb, iid)
    coordinator = _make_universe_coordinator(tmp_path, lambda policy, as_of, **_kw: make_resolution(policy, as_of))
    await coordinator.tick(datetime(2026, 1, 12, 10, 0))  # 初始种子
    assert (await _state(cdb, iid)).active_symbols == ["i", "rb"]

    # 周一 20:35 无当日 marker：→ E=Tuesday 全局 blocked，保留旧成员/订阅。
    await coordinator.tick(datetime(2026, 1, 12, 20, 35))
    state = await _state(cdb, iid)
    assert state.entry_blocked is True and state.entry_blocked_reason == "UNIVERSE_SNAPSHOT_MISSING"
    assert state.active_symbols == ["i", "rb"]
    async with cdb.session() as session:
        instance = await _load_instance_row(session, iid)
        assert instance is not None
        assert instance.subscriptions == [
            {"symbol": "i", "interval": "15m"},
            {"symbol": "i", "interval": "1m"},
            {"symbol": "rb", "interval": "15m"},
            {"symbol": "rb", "interval": "1m"},
        ]
    blocked_apps = await _apps(cdb, iid)
    tuesday = next_trading_day(EFFECTIVE)
    tuesday_app = [app for app in blocked_apps if app.effective_trading_day == tuesday]
    assert len(tuesday_app) == 1 and tuesday_app[0].status == "BLOCKED_GLOBAL"
    assert tuesday_app[0].reason == "UNIVERSE_SNAPSHOT_MISSING"
    # 旧成员被保留但全部新开被阻断；CLOSE 仍然可（gate 只影响 open_denial）。
    live = await live_state.load_live_universe(iid, now=datetime(2026, 1, 12, 20, 35))
    assert live is not None
    blocked_state = live.gate.state_for_day(tuesday)
    assert blocked_state.entry_blocked is True
    assert blocked_state.active == frozenset({"rb", "i"})
    assert blocked_state.open_denial("rb") == "UNIVERSE_ENTRY_BLOCKED"

    # 周二 16:35 marker 恢复：成功评估 → 周三（下一生效日）预置 PENDING；blocked 保持到该生效日。
    _write_marker(tmp_path, day=tuesday)
    summary = await coordinator.tick(datetime(2026, 1, 13, 16, 35))
    assert summary["snapshots_created"] == 1 and summary["applications_pending"] == 1
    wednesday = next_trading_day(tuesday)
    app = [row for row in await _apps(cdb, iid) if row.effective_trading_day == wednesday][0]
    assert app.status == "PENDING" and app.target_members == ["rb"] and app.staged_at is None
    state = await _state(cdb, iid)
    assert state.entry_blocked is True  # 下一次成功应用生效日前不得解除
    ok, _confirmed = await live_state.confirm_staged(iid, now=datetime(2026, 1, 13, 17, 0))
    assert ok is True
    live = await live_state.load_live_universe(iid, now=datetime(2026, 1, 13, 17, 0))
    assert live is not None
    assert live.gate.state_for_day(tuesday).entry_blocked is True  # 当前帧仍 blocked
    assert live.gate.state_for_day(wednesday).entry_blocked is False  # 待生效帧解除
    assert live.gate.state_for_day(wednesday).active == frozenset({"rb"})
    assert live.gate.state_for_day(wednesday).exit_only == frozenset({"i"})
    assert await live_state.apply_due_universe(iid, now=datetime(2026, 1, 14, 9, 0)) is True
    state = await _state(cdb, iid)
    assert state.entry_blocked is False
    assert state.active_symbols == ["rb"] and state.exit_only_symbols == ["i"]
    assert state.staged_application_id is None


async def test_global_failure_preserves_members_and_does_not_release(cdb: Any, tmp_path: Any) -> None:
    user = await make_user(cdb, "u-global")
    await seed_snapshot(cdb, as_of=AS_OF, effective=EFFECTIVE, members=("rb", "i"))
    iid = await create_auto_code_instance(cdb, user, name="auto-global")
    await activate_instance(cdb, iid)
    _write_marker(tmp_path)
    coordinator = _make_universe_coordinator(tmp_path, lambda policy, as_of, **_kw: make_resolution(policy, as_of))
    await coordinator.tick(datetime(2026, 1, 12, 10, 0))  # 初始种子（E==today）
    _write_marker(tmp_path, day=EFFECTIVE)  # 周一当日 marker：评估失败走数据失败路径

    def failing(_policy: Any, _as_of: date, **_kw: Any) -> Any:
        raise UniverseError("UNIVERSE_DATA_UNAVAILABLE", "synthetic data root down", status_code=503)

    failing_coord = _make_universe_coordinator(tmp_path, failing)
    # 16:35 数据失败：可重试到 cutoff，暂不阻断当前交易。
    await failing_coord.tick(datetime(2026, 1, 12, 16, 35))
    state = await _state(cdb, iid)
    assert state.entry_blocked is False
    assert state.active_symbols == ["i", "rb"]
    # 20:35 到点仍失败 → 全局 blocked，保留旧成员/旧订阅。
    await failing_coord.tick(datetime(2026, 1, 12, 20, 35))
    state = await _state(cdb, iid)
    assert state.entry_blocked is True and state.entry_blocked_reason == "UNIVERSE_DATA_UNAVAILABLE"
    assert state.active_symbols == ["i", "rb"] and state.initial_seed_allowed is False
    async with cdb.session() as session:
        instance = await _load_instance_row(session, iid)
        assert instance is not None and len(instance.subscriptions) == 4
        app = (
            await session.execute(
                select(models.StrategyInstanceUniverseApplication).where(
                    models.StrategyInstanceUniverseApplication.instance_id == iid,
                    models.StrategyInstanceUniverseApplication.effective_trading_day == next_trading_day(EFFECTIVE),
                )
            )
        ).scalar_one()
        assert app.status == "BLOCKED_GLOBAL" and app.snapshot_id is None
        assert app.reason == "UNIVERSE_DATA_UNAVAILABLE"


async def test_zero_members_legal_and_distinct_policy_snapshots(cdb: Any, tmp_path: Any) -> None:
    user = await make_user(cdb, "u-zero")
    low_id = await create_auto_code_instance(cdb, user, name="auto-low")
    high_id = await create_auto_code_instance(cdb, user, name="auto-high", policy=HIGH_THRESHOLD_POLICY)
    await activate_instance(cdb, low_id)
    await activate_instance(cdb, high_id)
    _write_marker(tmp_path)

    def resolver(policy: dict[str, Any], as_of: date, **_kw: Any) -> Any:
        if policy["min_avg_turnover_yuan"] > 100:
            return make_resolution(policy, as_of, member_symbols=())
        return make_resolution(policy, as_of, member_symbols=("rb",))

    coordinator = _make_universe_coordinator(tmp_path, resolver)
    summary = await coordinator.tick(datetime(2026, 1, 9, 16, 35))
    assert summary["snapshots_created"] == 2

    async with cdb.session() as session:
        rows = list((await session.execute(select(models.UniverseSnapshot))).scalars().all())
        by_hash = {row.policy_hash: row for row in rows}
        assert set(by_hash) == {POLICY_HASH, HIGH_THRESHOLD_HASH}
        assert by_hash[POLICY_HASH].member_count == 1
        assert by_hash[HIGH_THRESHOLD_HASH].member_count == 0  # 合法零成员：evaluated>0 但全低于阈值
    high_app = (await _apps(cdb, high_id))[0]
    assert high_app.status == "PENDING" and high_app.target_members == []
    high_state = await _state(cdb, high_id)
    assert high_state.staged_members == [] and high_state.entry_blocked is False
    async with cdb.session() as session:
        instance = await _load_instance_row(session, high_id)
        assert instance is not None and instance.subscriptions == []
    ok, _ = await live_state.confirm_staged(high_id, now=datetime(2026, 1, 9, 17, 0))
    assert ok is True
    assert await live_state.apply_due_universe(high_id, now=datetime(2026, 1, 12, 9, 0)) is True
    high_state = await _state(cdb, high_id)
    assert high_state.active_symbols == [] and high_state.exit_only_symbols == []
    assert high_state.entry_blocked is False and high_state.current_application_id is not None
    live = await live_state.load_live_universe(high_id, now=datetime(2026, 1, 12, 9, 0))
    assert live is not None
    at_e = live.gate.state_for_day(EFFECTIVE)
    assert at_e.entry_blocked is False and at_e.active == frozenset()
    assert at_e.open_denial("rb") is not None


async def test_instance_universe_api_exposes_exit_only_reasons(cdb: Any, tmp_path: Any) -> None:
    """API 的 exit_only_reasons 由快照 items/移除差确定性重建；current/pending 均带字段。"""
    user = await make_user(cdb, "u-api")
    await seed_snapshot(cdb, as_of=AS_OF, effective=EFFECTIVE, members=("rb", "i"))
    iid = await create_auto_code_instance(cdb, user, name="auto-api")
    await activate_instance(cdb, iid)
    coordinator = _make_universe_coordinator(tmp_path, lambda policy, as_of, **_kw: make_resolution(policy, as_of))
    await coordinator.tick(datetime(2026, 1, 12, 10, 0))
    # 周一下午评估 → 周二 E 的 pending：target 只留 rb（i 将 exit-only）。
    _write_marker(tmp_path, day=EFFECTIVE)
    await coordinator.tick(datetime(2026, 1, 12, 16, 35))
    data = await get_instance_universe(iid, is_admin=True)
    pending = data["pending"]
    assert pending is not None and pending["status"] == "PENDING"
    assert pending["removed"] == ["i"]
    assert "i" in pending["exit_only_reasons"] and pending["exit_only_reasons"]["i"]
    assert data["staged"] == []  # rb 已在 active；本次仅移出 i（无新增）
    assert data["current"]["applied_active"] == ["i", "rb"]
    assert data["current"]["exit_only_reasons"] == {}
