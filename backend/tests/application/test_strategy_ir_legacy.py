"""B8-A：GET /strategies/{id} 的 LEGACY/IR 契约字段（只读语义）。

LEGACY 版本必须返回 ``plan=null/ir=null/runnable=false``；IR 版本返回快照与
``runnable=true``。本测试只验证读模型，不启动运行时。
"""

from __future__ import annotations

import pytest

from futures_trading.trading.application import (
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_runtime_observation,
    strategy_service,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio

STRATEGY_ID = "stg-b8a-legacy"


@pytest.fixture
async def ir_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    async with db.session() as session:
        await session.execute(
            models.Strategy.__table__.delete().where(models.Strategy.strategy_id == STRATEGY_ID)
        )
    return db


async def _seed_legacy(db: Database) -> int:
    async with db.session() as session:
        strategy = models.Strategy(
            strategy_id=STRATEGY_ID,
            name="历史策略",
            type="USER",
            universe=["rb"],
            code="",
            params_schema={},
            current_version=1,
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            models.StrategyVersion(
                strategy_pk=strategy.id,
                version=1,
                params={},
                code="class X: pass",
                params_schema={},
                changelog="历史版本",
            )
        )
        await session.flush()
        return int(strategy.id)


async def test_legacy_version_is_readonly_in_detail(ir_db: Database) -> None:
    await _seed_legacy(ir_db)
    detail = await strategy_service.get_strategy(STRATEGY_ID, is_admin=True)
    assert detail["kind"] == "LEGACY"
    assert detail["plan"] is None
    assert detail["ir"] is None
    assert detail["compiled_hash"] is None
    assert detail["runnable"] is False
    assert detail["versions"][0]["kind"] == "LEGACY"
    assert detail["versions"][0]["runnable"] is False


async def test_ir_version_exposes_snapshot_and_runnable(ir_db: Database) -> None:
    strategy_pk = await _seed_legacy(ir_db)
    plan = {
        "schema_version": 1,
        "source": "form_generated",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "示例",
                "summary": "示例",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }
    ir = {"schema_version": 1, "rules": [{"id": "s1"}]}
    async with ir_db.session() as session:
        session.add(
            models.StrategyVersion(
                strategy_pk=strategy_pk,
                version=2,
                params={},
                code=None,
                params_schema={},
                changelog="IR 版本",
                kind="IR",
                plan=plan,
                plan_schema_version=1,
                plan_hash="a" * 64,
                ir=ir,
                ir_schema_version=1,
                compiled_hash="b" * 64,
            )
        )
        strategy = await session.get(models.Strategy, strategy_pk)
        assert strategy is not None
        strategy.current_version = 2
        await session.flush()

    detail = await strategy_service.get_strategy(STRATEGY_ID, is_admin=True)
    assert detail["kind"] == "IR"
    assert detail["plan"] == plan
    assert detail["ir"] == ir
    assert detail["plan_hash"] == "a" * 64
    assert detail["compiled_hash"] == "b" * 64
    assert detail["runnable"] is True
    assert [item["runnable"] for item in detail["versions"]] == [False, True]


async def test_runnable_requires_kind_specific_snapshot(ir_db: Database) -> None:
    """B8-A：runnable 按 kind 校验执行快照，不能只看 plan 是否存在。"""
    strategy_pk = await _seed_legacy(ir_db)
    plan = {
        "schema_version": 1,
        "source": "custom_code",
        "universe": {"mode": "symbols", "symbols": ["rb"]},
        "timeframes": {"execution": "1m", "evaluation": ["15m"]},
        "rules": [
            {
                "id": "s1",
                "name": "示例",
                "summary": "示例",
                "execution": {"timeframe": "1m", "mode": "next_open"},
            }
        ],
    }
    async with ir_db.session() as session:
        session.add_all(
            [
                # IR 缺 IR 快照：不可运行。
                models.StrategyVersion(
                    strategy_pk=strategy_pk,
                    version=2,
                    params={},
                    code=None,
                    params_schema={},
                    changelog="IR 缺 ir",
                    kind="IR",
                    plan=plan,
                    plan_schema_version=1,
                    plan_hash="a" * 64,
                    ir=None,
                ),
                # CODE 有 plan + code：可运行。
                models.StrategyVersion(
                    strategy_pk=strategy_pk,
                    version=3,
                    params={},
                    code="class X: pass",
                    params_schema={},
                    changelog="CODE 完整",
                    kind="CODE",
                    plan=plan,
                    plan_schema_version=1,
                    plan_hash="a" * 64,
                ),
                # CODE 缺 code：不可运行。
                models.StrategyVersion(
                    strategy_pk=strategy_pk,
                    version=4,
                    params={},
                    code=None,
                    params_schema={},
                    changelog="CODE 缺 code",
                    kind="CODE",
                    plan=plan,
                    plan_schema_version=1,
                    plan_hash="a" * 64,
                ),
            ]
        )
        strategy = await session.get(models.Strategy, strategy_pk)
        assert strategy is not None
        strategy.current_version = 3
        await session.flush()

    detail = await strategy_service.get_strategy(STRATEGY_ID, is_admin=True)
    assert detail["kind"] == "CODE"
    assert detail["runnable"] is True
    assert [item["runnable"] for item in detail["versions"]] == [
        False,  # LEGACY
        False,  # IR 缺 ir
        True,   # CODE 完整
        False,  # CODE 缺 code
    ]
