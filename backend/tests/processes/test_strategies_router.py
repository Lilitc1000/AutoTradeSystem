"""策略实例 API：B-015 模式收敛。

直接调用路由函数（项目同类测试风格，不绕 HTTP 栈）验证：
- 实例创建 API 拒绝 SHADOW/PAUSED/BACKTEST（422）；
- SIM 实例创建成功，返回 mode=SIM。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from futures_trading.common.security import hash_password
from futures_trading.trading.application import strategy_service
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
    monkeypatch.setattr(strategy_service, "database", db)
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
    student = SimpleNamespace(
        id=user_id, role="user", live_enabled=False, username="router-user"
    )
    return student, str(strategy["strategy_id"])


async def test_create_instance_api_rejects_removed_modes(router_db: Database) -> None:
    user, strategy_id = await _seed_strategy(router_db)
    for mode in ("SHADOW", "PAUSED", "BACKTEST"):
        with pytest.raises(HTTPException) as exc_info:
            await strategies.new_instance(
                strategy_id,
                strategies.InstanceCreate(
                    version=1, subscriptions=["rb@15m"], mode=mode
                ),
                user,
            )
        assert exc_info.value.status_code == 422
        assert "mode 必须是" in str(exc_info.value.detail)


async def test_create_instance_api_accepts_sim(router_db: Database) -> None:
    user, strategy_id = await _seed_strategy(router_db)
    result = await strategies.new_instance(
        strategy_id,
        strategies.InstanceCreate(version=1, subscriptions=["rb@15m"], mode="SIM"),
        user,
    )
    assert result["mode"] == "SIM"
    assert result["status"] == "STOPPED"
