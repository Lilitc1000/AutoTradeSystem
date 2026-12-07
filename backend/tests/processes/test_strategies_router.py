"""策略实例 API：B-016 创建契约。

直接调用路由函数（项目同类测试风格，不绕 HTTP 栈）验证：
- 创建请求不再接收/依赖 mode；旧客户端多传 mode 由 Pydantic 忽略；
- 无 active 账号也允许创建 STOPPED（D-16-3=A），且无绑定账号。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.common.settings import settings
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
    monkeypatch.setattr(quota_service, "database", db)
    monkeypatch.setattr(strategy_intent_service, "database", db)
    return db


async def _seed_strategy(db: Database) -> tuple[SimpleNamespace, str]:
    async with db.session() as session:
        user = models.WebUser(
            username="router-user",
            password_hash=hash_password("password8"),
            role="user",
        )
        session.add(user)
        await session.flush()
        user_id = int(user.id)
    strategy = await strategy_service.create_strategy(
        name="router", code=CODE, owner_id=user_id, is_admin=False
    )
    # B8-A：旧创建路径默认 LEGACY；本文件测实例创建契约，标记为可运行 CODE。
    async with db.session() as session:
        version = (
            await session.execute(
                select(models.StrategyVersion).where(
                    models.StrategyVersion.strategy_pk == strategy["id"],
                    models.StrategyVersion.version == 1,
                )
            )
        ).scalar_one()
        version.kind = "CODE"
        version.plan = {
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
        version.plan_schema_version = 1
        version.plan_hash = "a" * 64
    student = SimpleNamespace(
        id=user_id, role="user", live_enabled=False, username="router-user"
    )
    return student, str(strategy["strategy_id"])


async def test_create_instance_api_has_no_mode_field() -> None:
    """B-016：创建 DTO 不再有 mode；执行环境由启动绑定账号决定。"""
    assert "mode" not in strategies.InstanceCreate.model_fields


async def test_create_instance_without_active_account_is_stopped(router_db: Database) -> None:
    user, strategy_id = await _seed_strategy(router_db)
    result = await strategies.new_instance(
        strategy_id,
        strategies.InstanceCreate(version=1),
        user,
    )
    assert result["status"] == "STOPPED"
    assert result["mode"] == "SIM"  # legacy 占位，不参与执行判定
    assert result["account_id"] is None
    assert result["execution_environment"] is None
    assert result["bound_at"] is None


async def test_old_client_mode_is_ignored(router_db: Database) -> None:
    """旧前端多传 mode 不 422，也不影响新语义。"""
    user, strategy_id = await _seed_strategy(router_db)
    payload = strategies.InstanceCreate.model_validate(
        {"version": 1, "mode": "BACKTEST"}
    )
    result = await strategies.new_instance(strategy_id, payload, user)
    assert result["status"] == "STOPPED"
    assert result["mode"] == "SIM"
    assert result["execution_environment"] is None


async def test_start_live_without_capability_returns_422(
    router_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0：start API 同步调用 live gate；能力未 PASS 直接 422。"""
    monkeypatch.setattr(settings, "live_execution_capability", "")
    user, strategy_id = await _seed_strategy(router_db)
    async with router_db.session() as session:
        owner = await session.get(models.WebUser, user.id)
        assert owner is not None
        owner.live_enabled = True
        session.add(
            models.TradeAccount(
                id=901,
                owner_id=user.id,
                name="router-live",
                broker_id="9999",
                environment="LIVE",
                ctp_session_profile="STANDARD",
                user_id="router-live-user",
                encrypted_password="x",
                encrypted_auth_code="x",
                md_front="tcp://md",
                trade_front="tcp://td",
                is_active=True,
            )
        )
    created = await strategies.new_instance(
        strategy_id, strategies.InstanceCreate(version=1), user
    )
    with pytest.raises(HTTPException) as caught:
        await strategies.start(created["instance_id"], user)
    assert caught.value.status_code == 422
    assert caught.value.detail["code"] == "EXECUTION_CAPABILITY_UNAVAILABLE"
