"""B7.2 / R-24：策略模板 API 与常用/自定义创建契约。"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from futures_trading.common.security import hash_password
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
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import strategies

pytestmark = pytest.mark.asyncio

CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Demo(Strategy):
    name = "demo"
    supported_intervals = ("15m",)
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        pass
"""


@pytest.fixture
async def router_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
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


async def _seed_copy(db: Database, user: models.WebUser) -> dict[str, Any]:
    async with db.session() as session:
        row = await session.get(models.WebUser, user.id)
        assert row is not None
        seeded = await strategy_service.seed_default_strategy(session, row)
        await session.flush()
    assert seeded is not None
    return seeded


def _detail_code(exc: HTTPException) -> str:
    assert isinstance(exc.detail, dict)
    return str(exc.detail["code"])


async def _strategy_count(db: Database, owner_id: int) -> int:
    async with db.session() as session:
        return (
            await session.execute(
                select(func.count())
                .select_from(models.Strategy)
                .where(models.Strategy.owner_id == owner_id)
            )
        ).scalar_one()


async def test_templates_endpoint_returns_enabled_metadata_without_code() -> None:
    payload = await strategies.templates(SimpleNamespace(id=1, role="user"))
    templates = payload["templates"]
    assert templates
    default = next(item for item in templates if item["key"] == default_strategies.DEFAULT_TEMPLATE_KEY)
    assert "code" not in default
    assert default["name"] == "默认趋势策略"
    assert default["default_universe"] == ["rb"]
    assert default["supported_intervals"] == ["15m", "60m"]
    assert default["params_schema"]["fast_window"]["label"] == "快速均线窗口"


async def test_template_creation_injects_code_schema_and_defaults(router_db: Database) -> None:
    user, view = await _seed_user(router_db)
    result = await strategies.create(
        strategies.StrategyCreate(
            name="我的趋势",
            template_key=default_strategies.DEFAULT_TEMPLATE_KEY,
            universe=["rb", "ag"],
            params={"fast_window": 8},
        ),
        view,
    )
    template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
    assert template is not None
    assert result["source_template_key"] == default_strategies.DEFAULT_TEMPLATE_KEY
    assert result["code"] == template.code
    assert result["params_schema"]["fast_window"]["label"] == "快速均线窗口"
    assert result["versions"][0]["params"]["fast_window"] == 8
    assert result["versions"][0]["params"]["slow_window"] == 34
    assert result["universe"] == ["rb", "ag"]


async def test_template_param_type_and_range_are_validated_before_persist(
    router_db: Database,
) -> None:
    user, view = await _seed_user(router_db)
    for params, field in (
        ({"fast_window": "8"}, "fast_window"),
        ({"fast_window": 1}, "fast_window"),
        ({"stop_multiplier": "high"}, "stop_multiplier"),
        ({"stop_multiplier": 0.1}, "stop_multiplier"),
    ):
        with pytest.raises(HTTPException) as exc:
            await strategies.create(
                strategies.StrategyCreate(
                    name="非法参数",
                    template_key=default_strategies.DEFAULT_TEMPLATE_KEY,
                    universe=["rb"],
                    params=params,
                ),
                view,
            )
        assert exc.value.status_code == 422
        assert _detail_code(exc.value) == "PARAM_INVALID"
        assert exc.value.detail["context"]["fields"] == [field]
    assert await _strategy_count(router_db, int(user.id)) == 0


async def test_template_required_and_enum_params_are_enforced(
    router_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, view = await _seed_user(router_db)
    template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
    assert template is not None
    monkeypatch.setitem(
        default_strategies._TEMPLATES,
        template.key,
        replace(
            template,
            params_schema={
                **template.params_schema,
                "mode": {
                    "type": "enum",
                    "label": "模式",
                    "options": ["fast", "slow"],
                    "required": True,
                },
            },
        ),
    )
    with pytest.raises(HTTPException) as exc:
        await strategies.create(
            strategies.StrategyCreate(
                name="缺必填",
                template_key=template.key,
                universe=["rb"],
            ),
            view,
        )
    assert _detail_code(exc.value) == "PARAM_INVALID"
    assert exc.value.detail["context"]["fields"] == ["mode"]

    with pytest.raises(HTTPException) as exc:
        await strategies.create(
            strategies.StrategyCreate(
                name="枚举非法",
                template_key=template.key,
                universe=["rb"],
                params={"mode": "middle"},
            ),
            view,
        )
    assert _detail_code(exc.value) == "PARAM_INVALID"
    assert exc.value.detail["context"]["fields"] == ["mode"]

    result = await strategies.create(
        strategies.StrategyCreate(
            name="合法枚举",
            template_key=template.key,
            universe=["rb"],
            params={"mode": "fast"},
        ),
        view,
    )
    assert result["versions"][0]["params"]["mode"] == "fast"


async def test_template_creation_keeps_risk_reserved_key(router_db: Database) -> None:
    _, view = await _seed_user(router_db)
    result = await strategies.create(
        strategies.StrategyCreate(
            name="带风控",
            template_key=default_strategies.DEFAULT_TEMPLATE_KEY,
            universe=["rb"],
            params={"risk": {"max_symbol_margin_pct": 0.3}},
        ),
        view,
    )
    assert result["versions"][0]["params"]["risk"] == {"max_symbol_margin_pct": 0.3}
    assert result["versions"][0]["params"]["fast_window"] == 12


async def test_template_conflict_not_found_and_disabled(router_db: Database) -> None:
    _, view = await _seed_user(router_db)
    with pytest.raises(HTTPException) as exc:
        await strategies.create(
            strategies.StrategyCreate(
                name="冲突",
                code=CODE,
                template_key=default_strategies.DEFAULT_TEMPLATE_KEY,
            ),
            view,
        )
    assert _detail_code(exc.value) == "TEMPLATE_CODE_CONFLICT"

    with pytest.raises(HTTPException) as exc:
        await strategies.create(
            strategies.StrategyCreate(name="不存在", template_key="NO_SUCH_TEMPLATE"),
            view,
        )
    assert _detail_code(exc.value) == "TEMPLATE_NOT_FOUND"


async def test_disabled_template_is_rejected(
    router_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, view = await _seed_user(router_db)
    template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
    assert template is not None
    monkeypatch.setitem(
        default_strategies._TEMPLATES,
        template.key,
        replace(template, enabled=False),
    )
    with pytest.raises(HTTPException) as exc:
        await strategies.create(
            strategies.StrategyCreate(name="禁用", template_key=template.key),
            view,
        )
    assert _detail_code(exc.value) == "TEMPLATE_DISABLED"


async def test_custom_schema_requires_label(router_db: Database) -> None:
    _, view = await _seed_user(router_db)
    with pytest.raises(HTTPException) as exc:
        await strategies.create(
            strategies.StrategyCreate(
                name="自定义",
                code=CODE,
                params_schema={"fast_window": {"type": "int"}},
            ),
            view,
        )
    assert _detail_code(exc.value) == "PARAM_SCHEMA_LABEL_REQUIRED"
    assert exc.value.detail["context"]["fields"] == ["fast_window"]


async def test_existing_template_copy_returns_409(router_db: Database) -> None:
    user, view = await _seed_user(router_db)
    await _seed_copy(router_db, user)
    template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
    assert template is not None
    with pytest.raises(HTTPException) as exc:
        await strategies.create(
            strategies.StrategyCreate(
                # 与 seed 副本同名同代码且处于 F-102 窗口内：seed 副本不得让新建
                # 误判为重复提交而返回旧参数，必须落到唯一索引 409。
                name=template.name,
                template_key=template.key,
            ),
            view,
        )
    assert exc.value.status_code == 409
    assert _detail_code(exc.value) == "TEMPLATE_INSTANCE_EXISTS"


async def test_custom_creation_still_works_and_source_key_is_null(router_db: Database) -> None:
    _, view = await _seed_user(router_db)
    result = await strategies.create(
        strategies.StrategyCreate(name="自定义", code=CODE, universe=["rb"]),
        view,
    )
    assert result["source_template_key"] is None
    async with router_db.session() as session:
        row = (
            await session.execute(
                select(models.Strategy).where(
                    models.Strategy.strategy_id == result["strategy_id"]
                )
            )
        ).scalar_one()
        assert row.source_template_key is None
