"""新用户默认策略 seed：普通 CODE 策略、幂等、删除不重建、失败回滚。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from futures_trading.trading.application import strategy as strategy_service
from futures_trading.trading.application.account import quota as quota_service
from futures_trading.trading.application.account import users as user_service
from futures_trading.trading.application.strategy import catalog as strategy_catalog
from futures_trading.trading.application.strategy import default_strategies
from futures_trading.trading.composition.account_adapters import (
    StrategyAccountLifecycle,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Strategy,
    StrategyVersion,
    WebUser,
)
from scripts.seed import seed_e2e_user as e2e_seed
from tests.support.strategy_db import patch_strategy_service_db

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def services(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(user_service, "database", db)
    monkeypatch.setattr(quota_service, "database", db)
    user_service.configure_user_service(StrategyAccountLifecycle())
    patch_strategy_service_db(monkeypatch, db)
    return db


async def _user_row(db: Database, username: str = "alice") -> WebUser:
    async with db.session() as session:
        return (await session.execute(select(WebUser).where(WebUser.username == username))).scalar_one()


async def _owned_strategies(db: Database, owner_id: int) -> list[Strategy]:
    async with db.session() as session:
        return list(
            (await session.execute(select(Strategy).where(Strategy.owner_id == owner_id).order_by(Strategy.id)))
            .scalars()
            .all()
        )


async def test_create_user_seeds_one_ordinary_default_strategy(services: Database) -> None:
    await user_service.create_user(username="alice", password="password8")
    user = await _user_row(services)
    owned = await _owned_strategies(services, int(user.id))
    assert len(owned) == 1
    strategy = owned[0]
    assert strategy.owner_id == user.id
    assert strategy.type == "USER"
    assert strategy.name == "默认趋势策略"
    assert strategy.universe == ["rb"]
    assert strategy.current_version == 1
    assert user.default_strategy_seeded_at is not None

    async with services.session() as session:
        version = (
            await session.execute(select(StrategyVersion).where(StrategyVersion.strategy_pk == strategy.id))
        ).scalar_one()
        audit = (await session.execute(select(AuditLog).where(AuditLog.action == "strategy.seed_default"))).scalar_one()
    assert version.kind == "CODE"
    assert version.version == 1
    assert version.changelog == "初始版本"
    assert version.code == default_strategies.TREND_ATR_CODE
    assert version.params == default_strategies.TREND_ATR_DEFAULT_PARAMS
    assert version.params_schema is not None
    assert "fast_window" in version.params_schema
    assert version.plan is not None
    assert version.plan["source"] == "custom_code"
    assert version.plan["rules"][0]["id"] == "default_trend_atr"
    assert version.code_entrypoints == {"default_trend_atr": "DefaultTrendAtr"}
    assert audit.detail == {"strategy_id": strategy.strategy_id, "owner_id": user.id}

    # 公开详情与普通 CODE 策略同形：没有模板来源字段/标记。
    detail = await strategy_service.get_strategy(strategy.strategy_id, owner_id=user.id, is_admin=False)
    assert detail["kind"] == "CODE"
    assert detail["runnable"] is True
    assert detail["plan_source"] == "custom_code"
    assert detail["versions"][0]["changelog"] == "初始版本"
    assert "source_template_key" not in detail
    assert not hasattr(Strategy, "source_template_key")


async def test_seed_is_idempotent_and_does_not_duplicate(services: Database) -> None:
    await user_service.create_user(username="alice", password="password8")
    user = await _user_row(services)
    async with services.session() as session:
        row = await session.get(WebUser, user.id)
        assert row is not None
        assert await strategy_service.seed_default_strategy(session, row) is None
        assert await strategy_service.seed_default_strategy(session, row) is None
    owned = await _owned_strategies(services, int(user.id))
    assert len(owned) == 1


async def test_deleted_default_strategy_is_not_reseeded(services: Database) -> None:
    await user_service.create_user(username="alice", password="password8")
    user = await _user_row(services)
    marker = user.default_strategy_seeded_at
    strategy = (await _owned_strategies(services, int(user.id)))[0]
    assert marker is not None
    await strategy_service.delete_strategy(strategy.strategy_id, owner_id=user.id, is_admin=False)
    assert await _owned_strategies(services, int(user.id)) == []
    async with services.session() as session:
        row = await session.get(WebUser, user.id)
        assert row is not None
        assert await strategy_service.seed_default_strategy(session, row) is None
    refreshed = await _user_row(services)
    assert refreshed.default_strategy_seeded_at == marker
    assert await _owned_strategies(services, int(user.id)) == []


async def test_seed_failure_rolls_back_user_creation(services: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom() -> None:
        raise RuntimeError("default seed contract failed")

    monkeypatch.setattr(strategy_catalog, "prepare_default_strategy_contract", _boom)
    with pytest.raises(RuntimeError, match="default seed contract failed"):
        await user_service.create_user(username="rollback", password="password8")
    async with services.session() as session:
        users = (await session.execute(select(WebUser).where(WebUser.username == "rollback"))).scalar_one_or_none()
        strategies = (await session.execute(select(Strategy).where(Strategy.owner_id.is_not(None)))).scalars().all()
    assert users is None
    assert strategies == []


async def test_e2e_seed_creates_ordinary_default_strategy_once(
    services: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2E 脚本与 create_user 共用 seed，重复执行不新增。"""
    monkeypatch.setattr(e2e_seed, "database", services)
    monkeypatch.setattr(
        e2e_seed,
        "settings",
        SimpleNamespace(database_url="postgresql+asyncpg://user:secret@db:5432/autotrade_test"),
    )
    monkeypatch.setenv("E2E_USERNAME", "e2e_b7_seed")
    monkeypatch.setenv("E2E_PASSWORD", "E2e-Str0ng-Pass-1234")
    await e2e_seed.main()
    await e2e_seed.main()
    user = await _user_row(services, "e2e_b7_seed")
    owned = await _owned_strategies(services, int(user.id))
    assert len(owned) == 1
    assert owned[0].owner_id == user.id
    assert user.default_strategy_seeded_at is not None
    assert not hasattr(owned[0], "source_template_key")
