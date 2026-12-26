"""策略创建 API：普通自定义创建，模板入口/模板参数/未知字段移除。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import func, select

from futures_trading.common.security import hash_password
from futures_trading.trading.application.account import quota as quota_service
from futures_trading.trading.application.account import users as user_service
from futures_trading.trading.application.strategy import intent as strategy_intent_service
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import strategies
from tests.support.strategy_db import code_contract_kwargs, patch_strategy_service_db

pytestmark = pytest.mark.asyncio

CODE = """
from futures_trading.strategy_sdk import Strategy, CodeContext, Bar

class Demo(Strategy):
    name = "demo"
    supported_intervals = ("15m",)
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        pass
"""


@pytest.fixture
async def router_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    patch_strategy_service_db(monkeypatch, db)
    monkeypatch.setattr(user_service, "database", db)
    monkeypatch.setattr(quota_service, "database", db)
    monkeypatch.setattr(strategy_intent_service, "database", db)
    return db


async def _seed_user(db: Database, *, username: str = "alice") -> tuple[models.WebUser, SimpleNamespace]:
    async with db.session() as session:
        user = models.WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role="user",
        )
        session.add(user)
        await session.flush()
    view = SimpleNamespace(id=int(user.id), role="user", username=username)
    return user, view


def _detail_code(exc: HTTPException) -> str:
    assert isinstance(exc.detail, dict)
    return str(exc.detail["code"])


async def _strategy_count(db: Database, owner_id: int) -> int:
    async with db.session() as session:
        return (
            await session.execute(
                select(func.count()).select_from(models.Strategy).where(models.Strategy.owner_id == owner_id)
            )
        ).scalar_one()


async def test_templates_endpoint_is_removed(router_db: Database) -> None:
    paths = {getattr(route, "path", "") for route in strategies.router.routes}
    assert "/api/strategies/templates" not in paths
    assert not hasattr(strategies, "templates")
    # GET /api/strategies/templates 只会落入 /{strategy_id} 详情并 404。
    _, view = await _seed_user(router_db)
    with pytest.raises(HTTPException) as exc:
        await strategies.detail("templates", view)
    assert exc.value.status_code == 404


async def test_template_request_fields_and_unknown_fields_are_rejected() -> None:
    fields = strategies.StrategyCreate.model_fields
    assert "template_key" not in fields
    assert "universe_policy" not in fields
    with pytest.raises(PydanticValidationError):
        strategies.StrategyCreate(name="模板", template_key="DEFAULT_TREND_ATR")
    with pytest.raises(PydanticValidationError):
        strategies.StrategyCreate(name="自动", universe_policy={"mode": "auto_turnover"})
    with pytest.raises(PydanticValidationError):
        strategies.StrategyCreate(name="未知字段", unexpected=1)


async def test_template_mode_is_rejected_without_persist(router_db: Database) -> None:
    user, view = await _seed_user(router_db)
    with pytest.raises(HTTPException) as exc:
        await strategies.create(strategies.StrategyCreate(name="模板模式", mode="template"), view)
    assert exc.value.status_code == 422
    assert _detail_code(exc.value) == "INVALID_STRATEGY_MODE"
    assert await _strategy_count(router_db, int(user.id)) == 0


async def test_custom_schema_requires_label(router_db: Database) -> None:
    _, view = await _seed_user(router_db)
    with pytest.raises(HTTPException) as exc:
        await strategies.create(
            strategies.StrategyCreate(
                name="自定义",
                **code_contract_kwargs(CODE),
                params_schema={"fast_window": {"type": "int"}},
            ),
            view,
        )
    assert _detail_code(exc.value) == "PARAM_SCHEMA_LABEL_REQUIRED"
    assert exc.value.detail["context"]["fields"] == ["fast_window"]


async def test_custom_creation_works_without_template_marker(router_db: Database) -> None:
    _, view = await _seed_user(router_db)
    result: dict[str, Any] = await strategies.create(
        strategies.StrategyCreate(name="自定义", universe=["rb"], **code_contract_kwargs(CODE)),
        view,
    )
    assert "source_template_key" not in result
    assert result["kind"] == "CODE"
    assert result["plan_source"] == "custom_code"
    assert result["versions"][0]["changelog"] == "初始版本"
    async with router_db.session() as session:
        row = (
            await session.execute(select(models.Strategy).where(models.Strategy.strategy_id == result["strategy_id"]))
        ).scalar_one()
        assert not hasattr(row, "source_template_key")
