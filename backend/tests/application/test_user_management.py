"""M4-F-1：用户管理、状态/实盘授权、配额执行。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
from futures_trading.common.security import hash_password, verify_password
from futures_trading.trading.application import (
    pending_signal_service,
    quota_service,
    strategy_service,
    user_service,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Strategy,
    UserQuota,
    WebUser,
)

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
async def services(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(user_service, "database", db)
    monkeypatch.setattr(quota_service, "database", db)
    monkeypatch.setattr(strategy_service, "database", db)
    # 用户禁用/撤销实盘会联动取消 PENDING，必须一起指向测试库。
    monkeypatch.setattr(pending_signal_service, "database", db)
    return db


async def _seed_admin(db: Database) -> WebUser:
    async with db.session() as session:
        user = WebUser(
            username="admin",
            password_hash=hash_password("password8"),
            role="admin",
            live_enabled=True,
        )
        session.add(user)
        await session.flush()
        return user


async def _seed_user(db: Database, username: str = "alice", **quota: int) -> WebUser:
    async with db.session() as session:
        user = WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role="user",
            live_enabled=False,
        )
        session.add(user)
        await session.flush()
        row = UserQuota(user_id=user.id, **quota)
        session.add(row)
        return user


class TestUsers:
    async def test_create_list_and_quota_defaults(self, services: Database) -> None:
        created = await user_service.create_user(
            username=" alice ", password="password8", role="user"
        )
        assert created["username"] == "alice"
        assert created["role"] == "user"
        assert created["live_enabled"] is False
        assert created["quota"]["max_strategies"] == 20
        users = await user_service.list_users()
        assert [u["username"] for u in users] == ["alice"]
        assert "password_hash" not in users[0]

    async def test_duplicate_username_rejected(self, services: Database) -> None:
        await user_service.create_user(username="alice", password="password8")
        with pytest.raises(ValidationError, match="已存在"):
            await user_service.create_user(username="alice", password="password8")

    async def test_reset_password_hashes(self, services: Database) -> None:
        created = await user_service.create_user(username="alice", password="password8")
        await user_service.reset_password(created["id"], "newpassword8")
        async with services.session() as session:
            user = (
                await session.execute(select(WebUser).where(WebUser.id == created["id"]))
            ).scalar_one()
            assert verify_password("newpassword8", user.password_hash)
            assert not verify_password("password8", user.password_hash)
            assert user.token_version == 1

    async def test_disable_self_rejected(self, services: Database) -> None:
        admin = await _seed_admin(services)
        with pytest.raises(ValidationError, match="自己"):
            await user_service.update_user(admin.id, actor_id=admin.id, status="disabled")

    async def test_last_admin_cannot_be_demoted_or_disabled(self, services: Database) -> None:
        admin = await _seed_admin(services)
        other = await _seed_user(services, "alice")
        with pytest.raises(ValidationError, match="至少保留"):
            await user_service.update_user(admin.id, actor_id=other.id, role="user")
        with pytest.raises(ValidationError, match="至少保留"):
            await user_service.update_user(admin.id, actor_id=other.id, status="disabled")

    async def test_live_permission_and_quota_update(self, services: Database) -> None:
        admin = await _seed_admin(services)
        user = await _seed_user(services, "alice")
        updated = await user_service.update_user(
            user.id, actor_id=admin.id, live_enabled=True, role="admin"
        )
        assert updated["live_enabled"] is True
        assert updated["role"] == "admin"
        quota = await user_service.update_quota(
            user.id, {"max_strategies": 3, "max_instances": 2}
        )
        assert quota["max_strategies"] == 3
        assert quota["max_instances"] == 2
        assert quota["max_daily_backtests"] == 20

    async def test_management_actions_are_audited_without_passwords(self, services: Database) -> None:
        admin = await _seed_admin(services)
        user = await user_service.create_user(
            username="alice", password="password8", actor_name=admin.username
        )
        await user_service.update_user(
            user["id"], actor_id=admin.id, actor_name=admin.username, live_enabled=True
        )
        await user_service.update_quota(
            user["id"], {"max_strategies": 3}, actor_name=admin.username
        )
        await user_service.reset_password(
            user["id"], "newpassword8", actor_name=admin.username
        )
        await user_service.delete_user(
            user["id"], actor_id=admin.id, actor_name=admin.username
        )
        async with services.session() as session:
            rows = (
                await session.execute(select(AuditLog).order_by(AuditLog.id))
            ).scalars().all()
        actions = [row.action for row in rows]
        assert actions == [
            "user.create",
            "user.update",
            "user.quota",
            "user.reset_password",
            "user.delete",
        ]
        assert all("password" not in str(row.detail).lower() for row in rows)

    async def test_delete_user_with_strategy_cascades(self, services: Database) -> None:
        admin = await _seed_admin(services)
        user = await _seed_user(services, "alice")
        await strategy_service.create_strategy(
            name="a", code=CODE, owner_id=user.id, is_admin=False
        )
        await user_service.delete_user(user.id, actor_id=admin.id)
        async with services.session() as session:
            count = (
                await session.execute(select(Strategy).where(Strategy.owner_id == user.id))
            ).scalars().all()
        assert count == []


class TestQuotas:
    async def test_strategy_quota_blocks_second(self, services: Database) -> None:
        user = await _seed_user(services, max_strategies=1)
        await strategy_service.create_strategy(
            name="a", code=CODE, owner_id=user.id, is_admin=False
        )
        with pytest.raises(ValidationError, match="策略数量"):
            await strategy_service.create_strategy(
                name="b", code=CODE, owner_id=user.id, is_admin=False
            )

    async def test_concurrent_strategy_create_cannot_exceed_quota(self, services: Database) -> None:
        import asyncio
        user = await _seed_user(services, max_strategies=1)
        results = await asyncio.gather(
            *[
                strategy_service.create_strategy(
                    name=f"race-{i}", code=CODE, owner_id=user.id, is_admin=False
                )
                for i in range(2)
            ],
            return_exceptions=True,
        )
        assert sum(not isinstance(item, Exception) for item in results) == 1
        assert sum(isinstance(item, ValidationError) for item in results) == 1

    async def test_version_quota_blocks_new_version(self, services: Database) -> None:
        user = await _seed_user(services, max_versions_per_strategy=1)
        strategy = await strategy_service.create_strategy(
            name="a", code=CODE, owner_id=user.id, is_admin=False
        )
        # 查看详情不能被版本配额误伤（回归：配额检查只应在写入路径）
        viewed = await strategy_service.get_strategy(
            strategy["strategy_id"], owner_id=user.id, is_admin=False
        )
        assert len(viewed["versions"]) == 1
        with pytest.raises(ValidationError, match="策略版本数"):
            await strategy_service.add_version(
                strategy["strategy_id"],
                code=CODE,
                owner_id=user.id,
                is_admin=False,
            )

    async def test_instance_quota_and_live_permission(self, services: Database) -> None:
        user = await _seed_user(services, max_instances=1, max_live_instances=0)
        strategy = await strategy_service.create_strategy(
            name="a", code=CODE, owner_id=user.id, is_admin=False
        )
        with pytest.raises(ValidationError, match="实盘权限"):
            await strategy_service.create_instance(
                strategy["strategy_id"],
                version=1,
                subscriptions=["rb@15m"],
                mode="LIVE",
                owner_id=user.id,
                is_admin=False,
                live_enabled=False,
            )
        await strategy_service.create_instance(
            strategy["strategy_id"],
            version=1,
            subscriptions=["rb@15m"],
            mode="SIM",
            owner_id=user.id,
            is_admin=False,
            live_enabled=False,
        )
        with pytest.raises(ValidationError, match="实例数量"):
            await strategy_service.create_instance(
                strategy["strategy_id"],
                version=1,
                subscriptions=["rb@15m"],
                mode="SIM",
                owner_id=user.id,
                is_admin=False,
                live_enabled=False,
            )

    async def test_owner_can_start_own_instance_in_sandbox(self, services: Database) -> None:
        user = await _seed_user(services)
        strategy = await strategy_service.create_strategy(
            name="a", code=CODE, owner_id=user.id, is_admin=False
        )
        instance = await strategy_service.create_instance(
            strategy["strategy_id"],
            version=1,
            subscriptions=["rb@15m"],
            mode="SHADOW",
            owner_id=user.id,
            is_admin=False,
        )
        started = await strategy_service.start_instance(
            instance["instance_id"],
            actor_id=user.id,
            actor_name=user.username,
            is_admin=False,
        )
        assert started["status"] == "STARTING"
        # M4-F-2：不再限制全局单活动实例；第二个实例也可进入 STARTING。
        instance2 = await strategy_service.create_instance(
            strategy["strategy_id"],
            version=1,
            subscriptions=["hc@15m"],
            mode="SHADOW",
            owner_id=user.id,
            is_admin=False,
        )
        started2 = await strategy_service.start_instance(
            instance2["instance_id"],
            actor_id=user.id,
            actor_name=user.username,
            is_admin=False,
        )
        assert started2["status"] == "STARTING"

    async def test_daily_backtest_quota(self, services: Database) -> None:
        user = await _seed_user(services, max_daily_backtests=0)
        with pytest.raises(ValidationError, match="今日回测"):
            async with services.session() as session:
                await quota_service.ensure_backtest_create(session, user.id)
