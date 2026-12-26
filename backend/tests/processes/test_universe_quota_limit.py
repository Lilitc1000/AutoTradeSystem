"""自动跟踪名单的单实例订阅品种数配额：预览/回测/实盘统一按前 N 名截取。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from futures_trading.processes import strategy_core_universe as core_universe
from futures_trading.processes.strategy_core_universe import UniverseCoordinator
from futures_trading.trading.application.strategy.backtest.backtest_service import BacktestJobSpec
from futures_trading.trading.application.strategy.backtest.rolling_plan import build_rolling_timeline
from futures_trading.trading.application.strategy.universe import build_catalog_snapshot
from futures_trading.trading.application.strategy.universe import preview as preview_module
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.router import universe as universe_router
from tests.processes._universe_live_support import (
    activate_instance,
    create_auto_code_instance,
    make_resolution,
    make_user,
    seed_snapshot,
)
from tests.processes.test_strategy_core_universe import (
    _apps,
    _make_universe_coordinator,
    _state,
    _write_marker,
)
from tests.support.rolling import (
    CODE_MEMBERSHIP,
    END,
    POLICY,
    START,
    day_bars_loader,
    make_code_spec,
)
from tests.support.strategy_db import patch_strategy_service_db


@pytest.fixture
async def quota_db(db: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    patch_strategy_service_db(monkeypatch, db)
    monkeypatch.setattr(core_universe, "database", db)
    return db


async def _set_quota(db: Any, user_id: int, limit: int) -> None:
    async with db.session() as session:
        session.add(models.UserQuota(user_id=int(user_id), max_symbols_per_instance=int(limit)))


@pytest.mark.asyncio
async def test_preview_router_passes_current_user_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    async def _fake_preview(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"members": []}

    async def _fake_quota(user_id: int) -> dict[str, int]:
        captured["quota_user"] = user_id
        return {"max_symbols_per_instance": 2}

    monkeypatch.setattr(universe_router, "preview_universe", _fake_preview)
    monkeypatch.setattr(universe_router, "get_quota", _fake_quota)
    await universe_router.universe_preview(
        universe_router.UniversePreviewIn(policy=POLICY),
        SimpleNamespace(id=7, role="admin"),
    )
    assert captured["quota_user"] == 7
    assert captured["member_limit"] == 2


def test_preview_limit_keeps_ranked_prefix_and_reports_qualified() -> None:
    payload = {
        "members": [
            {"symbol": "a", "total_turnover_yuan": "300"},
            {"symbol": "b", "total_turnover_yuan": "200"},
            {"symbol": "c", "total_turnover_yuan": "100"},
        ],
        "counts": {"members": 3},
    }
    capped = preview_module._apply_member_limit(payload, 2)
    assert [item["symbol"] for item in capped["members"]] == ["a", "b"]
    assert capped["member_limit"] == 2 and capped["qualified_member_count"] == 3
    assert capped["counts"] == {"members": 3}
    zero = preview_module._apply_member_limit({"members": [{"symbol": "a"}, {"symbol": "b"}, {"symbol": "c"}]}, 0)
    assert zero["members"] == [] and zero["qualified_member_count"] == 3


def test_backtest_timeline_caps_members_and_records_limit(tmp_path: Any) -> None:
    timeline = build_rolling_timeline(
        POLICY,
        START,
        END,
        data_root=tmp_path,
        catalog=build_catalog_snapshot(),
        bars_loader=day_bars_loader,
        member_limit=2,
    )
    assert timeline.member_limit == 2
    first = timeline.day_for(START)
    assert first is not None
    assert len(first.active) == 2 and set(first.active) <= {"hc", "rb", "zn"}
    assert [item["symbol"] for item in first.members] == list(first.active)
    assert first.counts["members"] == 2 and first.counts["qualified_members"] == 3
    assert all(len(day.active) <= 2 for day in timeline.days)
    assert timeline.summary()["member_limit"] == 2


def test_backtest_spec_roundtrip_keeps_member_limit() -> None:
    spec = replace(make_code_spec(CODE_MEMBERSHIP), member_limit=2)
    payload = spec.to_dict()
    assert payload["member_limit"] == 2
    restored = BacktestJobSpec.from_dict(payload)
    assert restored.member_limit == 2
    with pytest.raises(Exception, match="member_limit"):
        BacktestJobSpec.from_dict({**payload, "member_limit": -1})


@pytest.mark.asyncio
@pytest.mark.db
async def test_live_staged_target_is_capped_by_owner_quota(quota_db: Any, tmp_path: Any) -> None:
    user = await make_user(quota_db, "u-quota-stage")
    await _set_quota(quota_db, int(user.id), 2)
    iid = await create_auto_code_instance(quota_db, user, name="quota-stage")
    await activate_instance(quota_db, iid)
    _write_marker(tmp_path)
    coordinator: UniverseCoordinator = _make_universe_coordinator(
        tmp_path, lambda policy, as_of, **_kw: make_resolution(policy, as_of, member_symbols=("rb", "i", "cu"))
    )
    summary = await coordinator.tick(datetime(2026, 1, 9, 16, 35))
    assert summary["applications_pending"] == 1
    state = await _state(quota_db, iid)
    assert state.staged_members == ["cu", "i"] and state.active_symbols == []
    apps = await _apps(quota_db, iid)
    assert apps[0].target_members == ["cu", "i"]


@pytest.mark.asyncio
@pytest.mark.db
async def test_live_initial_seed_is_capped_by_owner_quota(quota_db: Any, tmp_path: Any) -> None:
    user = await make_user(quota_db, "u-quota-seed")
    await _set_quota(quota_db, int(user.id), 2)
    iid = await create_auto_code_instance(quota_db, user, name="quota-seed")
    await activate_instance(quota_db, iid)
    await seed_snapshot(quota_db, members=("rb", "i", "cu"))
    coordinator = _make_universe_coordinator(tmp_path, lambda policy, as_of, **_kw: make_resolution(policy, as_of))
    summary = await coordinator.tick(datetime(2026, 1, 12, 10, 0))
    assert summary["applications_seeded"] == 1
    state = await _state(quota_db, iid)
    assert state.active_symbols == ["i", "rb"] and state.entry_blocked is False
