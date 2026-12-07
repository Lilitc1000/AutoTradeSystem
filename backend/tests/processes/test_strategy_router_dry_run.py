"""POST /api/strategies/dry-run 契约。

直接调用路由函数（项目同类测试风格）：验证已保存版本/草稿二选一、
输入冲突/缺 mode/不存在、以及 gate 不可用时 503 映射。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.trading.application import (
    quota_service,
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_intent_service,
    strategy_runtime_observation,
    strategy_service,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.application import strategy_dry_run_gate as gate
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.validation_client import ValidationUnavailable
from futures_trading.trading.router import strategies

CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Demo(Strategy):
    name = "demo"
    supported_intervals = ("15m",)
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        pass
"""

PLAN = {
    "schema_version": 1,
    "source": "custom_code",
    "universe": {"mode": "symbols", "symbols": ["rb"]},
    "timeframes": {"execution": "1m", "evaluation": ["15m"]},
    "rules": [
        {
            "id": "demo",
            "name": "示例",
            "summary": "示例规则",
            "execution": {"timeframe": "1m", "mode": "next_open"},
        }
    ],
}


def _user(user_id: int = 1) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, role="user", username="u", live_enabled=False)


async def test_draft_dry_run_returns_layers_actions_logs() -> None:
    payload = strategies.DryRunRequest(
        mode="CODE",
        plan=dict(PLAN),
        source_code=CODE,
        code={"entrypoints": {"demo": "Demo"}},
        params_schema={},
        params={},
    )
    result = await strategies.dry_run(payload, _user())
    assert result["ok"] is True
    assert result["layers"] == {}
    assert result["actions"] == []
    assert result["logs"] == []
    assert result["errors"] == []


async def test_draft_ir_params_merge_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """router 草稿 IR 的顶层 params 必须合并进 ir.params（risk 除外）。"""
    captured: list[gate.DryRunInput] = []

    async def _execute(input: gate.DryRunInput, **_kwargs):
        captured.append(input)
        return {"ok": True, "verdict": "PASS", "layers": {}, "actions": [],
                "logs": [], "errors": [], "duration_ms": 1, "sample": None}

    monkeypatch.setattr(strategies, "execute_dry_run", _execute)
    payload = strategies.DryRunRequest(
        mode="IR",
        plan=dict(PLAN),
        ir={"schema_version": 1, "params": {"fast": 5}},
        params={"fast": 9, "risk": {"max_position_pct": 0.2}},
    )
    result = await strategies.dry_run(payload, _user())
    assert result["ok"] is True
    assert len(captured) == 1
    assert captured[0].ir["params"] == {"fast": 9}
    assert "risk" not in captured[0].ir["params"]
    assert captured[0].params["risk"] == {"max_position_pct": 0.2}


async def test_saved_and_draft_together_is_422_conflict() -> None:
    payload = strategies.DryRunRequest(
        strategy_id="stg-x",
        version=1,
        mode="CODE",
        source_code=CODE,
    )
    with pytest.raises(HTTPException) as excinfo:
        await strategies.dry_run(payload, _user())
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "DRY_RUN_INPUT_CONFLICT"


async def test_saved_requires_both_strategy_id_and_version() -> None:
    payload = strategies.DryRunRequest(strategy_id="stg-x")
    with pytest.raises(HTTPException) as excinfo:
        await strategies.dry_run(payload, _user())
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "DRY_RUN_INPUT_CONFLICT"


async def test_draft_requires_mode() -> None:
    payload = strategies.DryRunRequest(source_code=CODE)
    with pytest.raises(HTTPException) as excinfo:
        await strategies.dry_run(payload, _user())
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "DRY_RUN_INPUT_INVALID"


async def test_gate_unavailable_maps_503(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Down:
        async def submit(self, _request):
            raise ValidationUnavailable("worker down")

    monkeypatch.setattr(gate, "default_validation_client", lambda: _Down())
    payload = strategies.DryRunRequest(
        mode="CODE",
        plan=dict(PLAN),
        source_code=CODE,
        code={"entrypoints": {"demo": "Demo"}},
    )
    with pytest.raises(HTTPException) as excinfo:
        await strategies.dry_run(payload, _user())
    assert excinfo.value.status_code == 503
    assert excinfo.value.detail["code"] == "STRATEGY_DRY_RUN_UNAVAILABLE"


@pytest.fixture
async def services(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    monkeypatch.setattr(quota_service, "database", db)
    monkeypatch.setattr(strategy_intent_service, "database", db)
    return db


async def _seed_version(db: Database) -> tuple[models.WebUser, str]:
    async with db.session() as session:
        user = models.WebUser(
            username="dry-run-user",
            password_hash=hash_password("password8"),
            role="user",
        )
        session.add(user)
        await session.flush()
        user_id = int(user.id)
    created = await strategy_service.create_strategy(
        name="dry-run",
        code=CODE,
        owner_id=user_id,
        is_admin=False,
        actor_name="dry-run-user",
    )
    strategy_id = str(created["strategy_id"])
    async with db.session() as session:
        strategy = (
            await session.execute(
                select(models.Strategy).where(models.Strategy.strategy_id == strategy_id)
            )
        ).scalar_one()
        version = (
            await session.execute(
                select(models.StrategyVersion).where(
                    models.StrategyVersion.strategy_pk == strategy.id,
                    models.StrategyVersion.version == 1,
                )
            )
        ).scalar_one()
        version.kind = "CODE"
        version.plan = dict(PLAN)
        version.plan_schema_version = 1
        version.plan_hash = "a" * 64
        user_id = int(strategy.owner_id)
    async with db.session() as session:
        user = await session.get(models.WebUser, user_id)
        assert user is not None
        return user, strategy_id


async def test_saved_version_dry_run_uses_snapshot(
    services: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, strategy_id = await _seed_version(services)
    captured: list[gate.DryRunInput] = []

    async def _execute(input: gate.DryRunInput, **_kwargs):
        captured.append(input)
        return {"ok": True, "verdict": "PASS", "layers": {}, "actions": [],
                "logs": [], "errors": [], "duration_ms": 1, "sample": None}

    monkeypatch.setattr(strategies, "execute_dry_run", _execute)
    payload = strategies.DryRunRequest(strategy_id=strategy_id, version=1)
    view = SimpleNamespace(id=int(user.id), role="user", username=user.username)
    result = await strategies.dry_run(payload, view)
    assert result["ok"] is True
    assert len(captured) == 1
    snapshot = captured[0]
    assert snapshot.kind == "CODE"
    assert snapshot.plan == PLAN
    assert snapshot.source_code == CODE
    assert snapshot.expected_code_hash is not None


async def test_saved_version_not_found_is_404(services: Database) -> None:
    user, strategy_id = await _seed_version(services)
    view = SimpleNamespace(id=int(user.id), role="user", username=user.username)
    payload = strategies.DryRunRequest(strategy_id=strategy_id, version=999)
    with pytest.raises(HTTPException) as excinfo:
        await strategies.dry_run(payload, view)
    assert excinfo.value.status_code == 404
    assert excinfo.value.detail["code"] == "STRATEGY_NOT_FOUND"


async def test_invalid_mode_is_422_not_404() -> None:
    payload = strategies.DryRunRequest(mode="nonsense", source_code=CODE)
    with pytest.raises(HTTPException) as excinfo:
        await strategies.dry_run(payload, _user())
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "INVALID_STRATEGY_MODE"


async def test_invalid_sample_profile_is_422() -> None:
    payload = strategies.DryRunRequest(mode="CODE", source_code=CODE, sample_profile="huge")
    with pytest.raises(HTTPException) as excinfo:
        await strategies.dry_run(payload, _user())
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "DRY_RUN_INPUT_INVALID"
