"""B7.2 / R-22：默认策略副本 seed（用户创建入口、幂等、删除不重建、失败回滚）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from futures_trading.trading.application import (
    default_strategies,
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
    user_service,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Strategy,
    StrategyVersion,
    WebUser,
)
from scripts.seed import seed_e2e_user as e2e_seed

pytestmark = pytest.mark.asyncio

TEMPLATE_KEY = default_strategies.DEFAULT_TEMPLATE_KEY


@pytest.fixture
async def services(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(user_service, "database", db)
    monkeypatch.setattr(quota_service, "database", db)
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    monkeypatch.setattr(strategy_intent_service, "database", db)
    return db


async def _user_row(db: Database, username: str = "alice") -> WebUser:
    async with db.session() as session:
        return (
            await session.execute(select(WebUser).where(WebUser.username == username))
        ).scalar_one()


async def _copies(db: Database) -> list[Strategy]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(Strategy).where(Strategy.source_template_key == TEMPLATE_KEY)
                )
            )
            .scalars()
            .all()
        )


async def test_create_user_seeds_one_editable_default_copy(services: Database) -> None:
    await user_service.create_user(username="alice", password="password8")
    user = await _user_row(services)
    copies = await _copies(services)
    assert len(copies) == 1
    copy = copies[0]
    assert copy.owner_id == user.id
    assert copy.type == "USER"
    assert copy.name == "默认趋势策略"
    assert copy.universe == ["rb"]
    assert copy.current_version == 1
    assert user.default_strategy_seeded_at is not None

    async with services.session() as session:
        version = (
            await session.execute(
                select(StrategyVersion).where(StrategyVersion.strategy_pk == copy.id)
            )
        ).scalar_one()
        audit = (
            await session.execute(
                select(AuditLog).where(AuditLog.action == "strategy.seed_default")
            )
        ).scalar_one()
    template = default_strategies.get_template(TEMPLATE_KEY)
    assert template is not None
    assert version.code == template.code
    assert version.params == template.default_params
    assert version.params_schema is not None
    assert "fast_window" in version.params_schema
    assert audit.detail["owner_id"] == user.id
    assert audit.detail["template_key"] == TEMPLATE_KEY


async def test_seed_is_idempotent_and_does_not_duplicate(services: Database) -> None:
    await user_service.create_user(username="alice", password="password8")
    user = await _user_row(services)
    async with services.session() as session:
        row = await session.get(WebUser, user.id)
        assert row is not None
        first = await strategy_service.seed_default_strategy(session, row)
        second = await strategy_service.seed_default_strategy(session, row)
    assert first is not None
    assert second is not None
    assert first["strategy_id"] == second["strategy_id"]
    async with services.session() as session:
        count = (
            await session.execute(
                select(func.count())
                .select_from(Strategy)
                .where(Strategy.source_template_key == TEMPLATE_KEY)
            )
        ).scalar_one()
    assert count == 1


async def test_deleted_copy_is_not_reseeded(services: Database) -> None:
    await user_service.create_user(username="alice", password="password8")
    user = await _user_row(services)
    marker = user.default_strategy_seeded_at
    copy = (await _copies(services))[0]
    assert marker is not None
    await strategy_service.delete_strategy(
        copy.strategy_id, owner_id=user.id, is_admin=False
    )
    assert await _copies(services) == []
    async with services.session() as session:
        row = await session.get(WebUser, user.id)
        assert row is not None
        assert await strategy_service.seed_default_strategy(session, row) is None
    refreshed = await _user_row(services)
    assert refreshed.default_strategy_seeded_at == marker
    assert await _copies(services) == []


async def test_seed_failure_rolls_back_user_creation(
    services: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(default_strategies, "get_template", lambda _key: None)
    with pytest.raises(RuntimeError):
        await user_service.create_user(username="rollback", password="password8")
    async with services.session() as session:
        users = (
            await session.execute(
                select(WebUser).where(WebUser.username == "rollback")
            )
        ).scalar_one_or_none()
        strategies = (
            await session.execute(
                select(Strategy).where(Strategy.owner_id.is_not(None))
            )
        ).scalars().all()
    assert users is None
    assert strategies == []


async def test_e2e_seed_creates_default_copy_once(
    services: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B7 / R-22 W-B7-23：E2E 脚本与 create_user 共用 seed，重复执行不新增。"""
    monkeypatch.setattr(e2e_seed, "database", services)
    monkeypatch.setattr(
        e2e_seed,
        "settings",
        SimpleNamespace(
            database_url="postgresql+asyncpg://user:secret@db:5432/autotrade_test"
        ),
    )
    monkeypatch.setenv("E2E_USERNAME", "e2e_b7_seed")
    monkeypatch.setenv("E2E_PASSWORD", "E2e-Str0ng-Pass-1234")
    await e2e_seed.main()
    await e2e_seed.main()
    user = await _user_row(services, "e2e_b7_seed")
    copies = await _copies(services)
    assert len(copies) == 1
    assert copies[0].owner_id == user.id
    assert user.default_strategy_seeded_at is not None
