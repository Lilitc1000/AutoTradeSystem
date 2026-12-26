"""模板 + universe_policy 自动跟踪创建：PLAN 落库、校验链、冲突与 static 不变。"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from futures_trading.common.security import hash_password
from futures_trading.trading.application.account import quota as quota_service
from futures_trading.trading.application.account import users as user_service
from futures_trading.trading.application.strategy import default_strategies
from futures_trading.trading.application.strategy import intent as strategy_intent_service
from futures_trading.trading.application.strategy.live.strategy_ir_validate import validate_plan_payload
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import strategies
from tests.support.strategy_db import code_contract_kwargs, patch_strategy_service_db

pytestmark = pytest.mark.asyncio

TEMPLATE_AUTO_CODE = """
from futures_trading.strategy_sdk import Strategy, CodeContext, Bar

class TemplateAutoDemo(Strategy):
    name = "demo"
    supported_intervals = ("15m",)
    def on_bar(self, ctx: CodeContext, bar: Bar) -> None:
        pass
"""


@pytest.fixture
async def auto_tpl_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    patch_strategy_service_db(monkeypatch, db)
    monkeypatch.setattr(user_service, "database", db)
    monkeypatch.setattr(quota_service, "database", db)
    monkeypatch.setattr(strategy_intent_service, "database", db)
    return db


async def _auto_tpl_seed_user(db: Database, *, username: str = "alice") -> tuple[models.WebUser, SimpleNamespace]:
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


async def _auto_tpl_count(db: Database, owner_id: int) -> int:
    async with db.session() as session:
        return (
            await session.execute(
                select(func.count()).select_from(models.Strategy).where(models.Strategy.owner_id == owner_id)
            )
        ).scalar_one()


AUTO_TEMPLATE_POLICY: dict[str, Any] = {
    "mode": "auto_turnover",
    "eligibility_groups": ["RETAIL", "GATE_100K"],
    "window_trading_days": 20,
    "min_avg_turnover_yuan": 2_000_000_000,
    "evaluation": "after_close",
    "effective": "next_trading_day_first_session",
    "removed_policy": "exit_only",
}


async def test_template_auto_creation_generates_auto_plan_and_validates(auto_tpl_db: Database) -> None:
    _, view = await _auto_tpl_seed_user(auto_tpl_db)
    template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
    assert template is not None
    result = await strategies.create(
        strategies.StrategyCreate(
            name="自动模板",
            template_key=template.key,
            params={"fast_window": 8},
            universe_policy=copy.deepcopy(AUTO_TEMPLATE_POLICY),
        ),
        view,
    )
    # 自动 policy 真正进入 PLAN/版本快照，而不是只改响应标记。
    plan = result["plan"]
    assert plan["universe"] == AUTO_TEMPLATE_POLICY
    assert "symbols" not in plan["universe"]
    assert plan["source"] == "form_generated"
    assert plan["timeframes"] == {"execution": "15m", "evaluation": ["15m", "60m"]}
    assert plan["rules"][0]["id"] == template.key.lower()
    assert result["kind"] == "CODE"
    assert result["code"] == template.code
    assert result["source_template_key"] == template.key
    assert result["universe"] == []
    assert result["universe_mode"] == "auto_turnover"
    assert result["universe_policy"] == AUTO_TEMPLATE_POLICY
    assert result["dynamic_required_data"] is True
    assert result["params_schema"]["fast_window"]["label"] == "快速均线窗口"
    assert result["versions"][0]["params"]["fast_window"] == 8
    assert result["versions"][0]["params"]["slow_window"] == 34
    assert result["versions"][0]["plan"]["universe"] == AUTO_TEMPLATE_POLICY
    assert result["versions"][0]["universe_mode"] == "auto_turnover"

    validated = await strategies.validate_plan_endpoint(
        strategies.PlanValidateRequest(
            plan=copy.deepcopy(plan),
            mode="custom_code",
            entrypoints=result["code_entrypoints"],
        ),
        view,
    )
    assert validated["valid"] is True
    assert validated["normalized_plan"] == plan
    assert validated["plan_hash"] == result["plan_hash"]
    assert validated["universe_policy"] == AUTO_TEMPLATE_POLICY
    assert validated["policy_hash"] == result["policy_hash"]
    assert validated["dynamic_required_data"] is True
    assert validated["required_data"] == []
    direct = validate_plan_payload(plan, mode="custom_code", entrypoints=result["code_entrypoints"])
    assert direct["policy_hash"] == result["policy_hash"] == validated["policy_hash"]

    detail = await strategies.detail(result["strategy_id"], view)
    assert detail["universe_mode"] == "auto_turnover"
    assert detail["universe_policy"] == AUTO_TEMPLATE_POLICY
    assert detail["plan"]["universe"] == AUTO_TEMPLATE_POLICY
    assert detail["versions"][0]["universe_policy"] == AUTO_TEMPLATE_POLICY
    async with auto_tpl_db.session() as session:
        row = (
            await session.execute(select(models.Strategy).where(models.Strategy.strategy_id == result["strategy_id"]))
        ).scalar_one()
        version = (
            await session.execute(select(models.StrategyVersion).where(models.StrategyVersion.strategy_pk == row.id))
        ).scalar_one()
        assert row.universe == []
        assert version.plan is not None
        assert version.plan["universe"] == AUTO_TEMPLATE_POLICY
        assert version.plan_hash == result["plan_hash"]


async def test_template_auto_policy_defaults_and_group_order_are_materialized(auto_tpl_db: Database) -> None:
    _, view = await _auto_tpl_seed_user(auto_tpl_db, username="auto-defaults")
    result = await strategies.create(
        strategies.StrategyCreate(
            name="自动模板默认值",
            template_key=default_strategies.DEFAULT_TEMPLATE_KEY,
            universe=[],
            universe_policy={
                "mode": "auto_turnover",
                "eligibility_groups": ["GATE_500K", "RETAIL"],
                "window_trading_days": 5,
            },
        ),
        view,
    )
    assert result["plan"]["universe"] == {
        "mode": "auto_turnover",
        "eligibility_groups": ["RETAIL", "GATE_500K"],
        "window_trading_days": 5,
        "min_avg_turnover_yuan": 2_000_000_000,
        "evaluation": "after_close",
        "effective": "next_trading_day_first_session",
        "removed_policy": "exit_only",
    }
    # 模板默认参数/规则/周期照旧；未显式传的参数仍由模板默认值补齐。
    assert result["versions"][0]["params"]["fast_window"] == 12
    assert result["versions"][0]["params"]["slow_window"] == 34
    assert result["plan"]["rules"][0]["name"] == "默认趋势策略"
    assert result["plan"]["timeframes"] == {"execution": "15m", "evaluation": ["15m", "60m"]}


async def test_template_static_payload_is_unchanged_without_policy(auto_tpl_db: Database) -> None:
    _, view = await _auto_tpl_seed_user(auto_tpl_db, username="static-template")
    result = await strategies.create(
        strategies.StrategyCreate(
            name="静态模板",
            template_key=default_strategies.DEFAULT_TEMPLATE_KEY,
            universe=["rb", "ag"],
            params={"fast_window": 8},
        ),
        view,
    )
    assert result["plan"]["universe"] == {"mode": "symbols", "symbols": ["rb", "ag"]}
    assert result["universe"] == ["rb", "ag"]
    assert result["universe_mode"] == "symbols"
    assert result["universe_policy"] is None
    assert result["policy_hash"] == validate_plan_payload(result["plan"], mode="custom_code")["policy_hash"]
    assert result["dynamic_required_data"] is False
    # 模板默认品种仍仅用于 static 缺省（未传 universe 时）。
    default_static = await _auto_tpl_seed_user(auto_tpl_db, username="static-default")
    default_view = default_static[1]
    defaults_result = await strategies.create(
        strategies.StrategyCreate(
            name="静态模板默认品种",
            template_key=default_strategies.DEFAULT_TEMPLATE_KEY,
        ),
        default_view,
    )
    assert defaults_result["plan"]["universe"] == {"mode": "symbols", "symbols": ["rb"]}
    assert defaults_result["universe_mode"] == "symbols"
    assert defaults_result["universe_policy"] is None
    assert defaults_result["versions"][0]["plan"]["universe"] == {"mode": "symbols", "symbols": ["rb"]}


async def test_template_auto_conflicts_and_invalid_policy_are_rejected_before_persist(
    auto_tpl_db: Database,
) -> None:
    user, view = await _auto_tpl_seed_user(auto_tpl_db, username="auto-conflicts")
    template = default_strategies.get_template(default_strategies.DEFAULT_TEMPLATE_KEY)
    assert template is not None
    bad_cases: list[tuple[dict[str, Any], str, str]] = [
        (
            {"universe_policy": copy.deepcopy(AUTO_TEMPLATE_POLICY), "universe": ["rb"]},
            "UNIVERSE_TEMPLATE_CONFLICT",
            "/universe",
        ),
        (
            {"universe_policy": {**copy.deepcopy(AUTO_TEMPLATE_POLICY), "window_trading_days": 0}},
            "UNIVERSE_WINDOW_INVALID",
            "/universe_policy/window_trading_days",
        ),
        (
            {"universe_policy": {**copy.deepcopy(AUTO_TEMPLATE_POLICY), "eligibility_groups": ["GATE_500K", "BOGUS"]}},
            "UNIVERSE_GROUP_UNSUPPORTED",
            "/universe_policy/eligibility_groups/1",
        ),
        (
            {"universe_policy": {k: v for k, v in AUTO_TEMPLATE_POLICY.items() if k != "mode"}},
            "UNIVERSE_POLICY_INVALID",
            "/universe_policy/mode",
        ),
        (
            {"universe_policy": {"mode": "symbols", "symbols": ["rb"]}},
            "UNIVERSE_POLICY_INVALID",
            "/universe_policy/symbols",
        ),
        (
            {"universe_policy": {**copy.deepcopy(AUTO_TEMPLATE_POLICY), "extra": 1}},
            "UNIVERSE_POLICY_INVALID",
            "/universe_policy/extra",
        ),
    ]
    for kwargs, code, path in bad_cases:
        with pytest.raises(HTTPException) as exc:
            await strategies.create(
                strategies.StrategyCreate(name="非法自动模板", template_key=template.key, **kwargs),
                view,
            )
        assert exc.value.status_code == 422
        detail = exc.value.detail
        assert detail["code"] == code
        assert detail.get("path") == path
    # template + 手写 plan/ir/code 仍走既有 TEMPLATE_CODE_CONFLICT；带 universe_policy 也不放行。
    with pytest.raises(HTTPException) as exc:
        await strategies.create(
            strategies.StrategyCreate(
                name="模板带计划",
                template_key=template.key,
                plan={"schema_version": 1},
                universe_policy=copy.deepcopy(AUTO_TEMPLATE_POLICY),
            ),
            view,
        )
    assert exc.value.detail["code"] == "TEMPLATE_CODE_CONFLICT"
    # IR/CODE 只接受 plan.universe；顶层 universe_policy 明确拒绝。
    with pytest.raises(HTTPException) as exc:
        await strategies.create(
            strategies.StrategyCreate(
                name="CODE 带顶层 policy",
                universe_policy=copy.deepcopy(AUTO_TEMPLATE_POLICY),
                **code_contract_kwargs(TEMPLATE_AUTO_CODE),
            ),
            view,
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["code"] == "UNIVERSE_POLICY_INVALID"
    assert exc.value.detail.get("path") == "/universe_policy"
    assert await _auto_tpl_count(auto_tpl_db, int(user.id)) == 0
