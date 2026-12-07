"""M4-F-1：用户管理、状态/实盘授权、配额执行。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
from futures_trading.common.security import hash_password, verify_password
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
    user_service,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    RiskEvent,
    Strategy,
    StrategyInstance,
    StrategyOrderIntent,
    StrategyVersion,
    TradeAccount,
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


_RUNTIME_PLAN: dict[str, object] = {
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


async def _mark_code(db: Database, strategy_id: str, version: int = 1) -> None:
    """B8-A：测试版本标记为可运行 CODE（旧创建路径默认 LEGACY）。"""
    async with db.session() as session:
        strategy = (
            await session.execute(
                select(Strategy).where(Strategy.strategy_id == strategy_id)
            )
        ).scalar_one()
        row = (
            await session.execute(
                select(StrategyVersion).where(
                    StrategyVersion.strategy_pk == strategy.id,
                    StrategyVersion.version == version,
                )
            )
        ).scalar_one()
        row.kind = "CODE"
        row.plan = dict(_RUNTIME_PLAN)
        row.plan_schema_version = 1
        row.plan_hash = "a" * 64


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
    original_create = strategy_service.create_strategy

    async def create_runnable(**kwargs: object) -> dict[str, object]:
        result = await original_create(**kwargs)  # type: ignore[arg-type]
        await _mark_code(db, str(result["strategy_id"]))
        return result

    monkeypatch.setattr(strategy_service, "create_strategy", create_runnable)
    return db


async def _seed_admin(db: Database, username: str = "admin") -> WebUser:
    async with db.session() as session:
        user = WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role="admin",
            live_enabled=True,
        )
        session.add(user)
        await session.flush()
        return user


async def _seed_user(
    db: Database, username: str = "alice", *, live_enabled: bool = False, **quota: int
) -> WebUser:
    async with db.session() as session:
        user = WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role="user",
            live_enabled=live_enabled,
        )
        session.add(user)
        await session.flush()
        row = UserQuota(user_id=user.id, **quota)
        session.add(row)
        return user


async def _seed_instance(
    db: Database,
    owner_id: int | None,
    *,
    instance_id: str,
    account_id: int | None = None,
    environment: str | None = None,
    status: str = "RUNNING",
) -> None:
    """直接落一条活动实例（模拟既有运行态/外部直改库）。"""
    async with db.session() as session:
        strategy = Strategy(
            strategy_id=f"stg-{instance_id}",
            name=instance_id,
            owner_id=owner_id,
            type="USER",
            universe=["rb"],
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        version = StrategyVersion(
            strategy_pk=strategy.id,
            version=1,
            params={},
            code=CODE,
            code_hash=f"hash-{instance_id}",
            params_schema={},
            changelog="test",
            kind="CODE",
            plan=dict(_RUNTIME_PLAN),
            plan_schema_version=1,
            plan_hash="a" * 64,
        )
        session.add(version)
        await session.flush()
        session.add(
            StrategyInstance(
                instance_id=instance_id,
                owner_id=owner_id,
                strategy_pk=strategy.id,
                strategy_version_pk=version.id,
                param_version=1,
                mode="SIM",
                account_id=account_id,
                execution_environment=environment,
                status=status,
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                daily_pnl=Decimal("0"),
                runtime_kind="CODE",
                plan_snapshot=dict(_RUNTIME_PLAN),
                plan_schema_version=1,
                plan_hash="a" * 64,
                last_event_seq=0,
            )
        )


async def _seed_account(
    db: Database,
    account_id: int,
    *,
    owner_id: int | None,
    environment: str = "SIM",
    is_active: bool = True,
) -> None:
    async with db.session() as session:
        session.add(
            TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"acct-{account_id}",
                broker_id="9999",
                environment=environment,
                user_id=f"u-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
                is_active=is_active,
            )
        )


async def _instances(db: Database) -> dict[str, StrategyInstance]:
    async with db.session() as session:
        rows = (
            await session.execute(select(StrategyInstance).order_by(StrategyInstance.id))
        ).scalars().all()
        return {row.instance_id: row for row in rows}


async def _active_admin_names(db: Database) -> list[str]:
    async with db.session() as session:
        rows = (
            await session.execute(
                select(WebUser.username).where(
                    WebUser.role == "admin", WebUser.status == "active"
                )
            )
        ).scalars().all()
        return sorted(rows)


async def _seed_pending(
    db: Database,
    *,
    instance_id: str,
    owner_id: int,  # noqa: ARG001 - intent 行经实例关联 owner
    pending_id: str = "p-1",
    account_id: int | None = None,
    action: str = "OPEN",
) -> None:
    now = datetime.now(UTC)
    async with db.session() as session:
        session.add(
            StrategyOrderIntent(
                intent_id=f"int-{pending_id}",
                intent_key=f"key-{pending_id}",
                instance_id=instance_id,
                account_id=account_id,
                rule_id="rule-1",
                symbol="rb",
                contract="rb2701",
                action=action,
                direction="LONG",
                quantity_mode="RISK",
                requested_lots=None,
                signal_bar_close_ts=now,
                signal_bar_close=Decimal("3000"),
                signal_timeframe="15m",
                execution_timeframe="1m",
                execution_open_ts=now,
                status="PENDING",
            )
        )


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

    async def test_last_admin_cannot_be_deleted(self, services: Database) -> None:
        admin = await _seed_admin(services)
        other = await _seed_user(services, "alice")
        with pytest.raises(ValidationError, match="至少保留"):
            await user_service.delete_user(admin.id, actor_id=other.id)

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
            "strategy.seed_default",
            "user.update",
            "user.quota",
            "user.reset_password",
            "user.delete",
        ]
        assert all("password" not in str(row.detail).lower() for row in rows)
        assert all(row.actor == admin.username for row in rows)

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


class TestLastAdminConcurrency:
    """F-95：并发撤销仅剩的两名 active admin，最终必须保留 1 名。"""

    async def test_concurrent_mutual_disable_keeps_one_admin(
        self, services: Database
    ) -> None:
        a = await _seed_admin(services, "admin-a")
        b = await _seed_admin(services, "admin-b")

        results = await asyncio.gather(
            user_service.update_user(a.id, actor_id=b.id, status="disabled"),
            user_service.update_user(b.id, actor_id=a.id, status="disabled"),
            return_exceptions=True,
        )

        assert sum(isinstance(item, ValidationError) for item in results) == 1
        assert sum(isinstance(item, dict) for item in results) == 1
        assert len(await _active_admin_names(services)) == 1

    async def test_concurrent_mutual_demote_keeps_one_admin(
        self, services: Database
    ) -> None:
        a = await _seed_admin(services, "admin-a")
        b = await _seed_admin(services, "admin-b")

        results = await asyncio.gather(
            user_service.update_user(a.id, actor_id=b.id, role="user"),
            user_service.update_user(b.id, actor_id=a.id, role="user"),
            return_exceptions=True,
        )

        assert sum(isinstance(item, ValidationError) for item in results) == 1
        assert sum(isinstance(item, dict) for item in results) == 1
        assert len(await _active_admin_names(services)) == 1

    async def test_concurrent_mutual_delete_keeps_one_admin(
        self, services: Database
    ) -> None:
        a = await _seed_admin(services, "admin-a")
        b = await _seed_admin(services, "admin-b")

        results = await asyncio.gather(
            user_service.delete_user(a.id, actor_id=b.id),
            user_service.delete_user(b.id, actor_id=a.id),
            return_exceptions=True,
        )

        assert sum(isinstance(item, ValidationError) for item in results) == 1
        assert sum(isinstance(item, list) for item in results) == 1
        assert len(await _active_admin_names(services)) == 1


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

    async def test_double_click_strategy_create_returns_same_strategy(
        self, services: Database
    ) -> None:
        """F-102：同内容双击创建只产生一条策略。"""
        user = await _seed_user(services)
        first, second = await asyncio.gather(
            strategy_service.create_strategy(
                name="double", code=CODE, owner_id=user.id, is_admin=False
            ),
            strategy_service.create_strategy(
                name="double", code=CODE, owner_id=user.id, is_admin=False
            ),
        )
        assert first["strategy_id"] == second["strategy_id"]
        async with services.session() as session:
            count = (
                await session.execute(
                    select(Strategy).where(Strategy.owner_id == user.id)
                )
            ).scalars().all()
        assert len(count) == 1

    async def test_double_click_add_version_returns_same_version(
        self, services: Database
    ) -> None:
        """F-102：同内容双击新增版本只产生一个不可变版本。"""
        user = await _seed_user(services)
        strategy = await strategy_service.create_strategy(
            name="double-version", code=CODE, owner_id=user.id, is_admin=False
        )
        first, second = await asyncio.gather(
            strategy_service.add_version(
                strategy["strategy_id"],
                code=CODE,
                params={"fast_window": 5},
                owner_id=user.id,
                is_admin=False,
            ),
            strategy_service.add_version(
                strategy["strategy_id"],
                code=CODE,
                params={"fast_window": 5},
                owner_id=user.id,
                is_admin=False,
            ),
        )
        assert first["current_version"] == second["current_version"] == 2
        assert len(first["versions"]) == len(second["versions"]) == 2

    async def test_double_click_instance_create_returns_same_instance(
        self, services: Database
    ) -> None:
        """F-102：同配置双击建实例只产生一个 STOPPED 实例。"""
        user = await _seed_user(services)
        strategy = await strategy_service.create_strategy(
            name="double-instance", code=CODE, owner_id=user.id, is_admin=False
        )
        first, second = await asyncio.gather(
            strategy_service.create_instance(
                strategy["strategy_id"],
                version=1,
                owner_id=user.id,
                is_admin=False,
            ),
            strategy_service.create_instance(
                strategy["strategy_id"],
                version=1,
                owner_id=user.id,
                is_admin=False,
            ),
        )
        assert first["instance_id"] == second["instance_id"]
        async with services.session() as session:
            rows = (
                await session.execute(
                    select(StrategyInstance).where(
                        StrategyInstance.owner_id == user.id
                    )
                )
            ).scalars().all()
        assert len(rows) == 1

    async def test_admin_double_click_instance_create_is_idempotent(
        self, services: Database
    ) -> None:
        """F-102：admin 跳过配额也不得因双击建出两个同配置实例。"""
        admin = await _seed_admin(services, "double-admin")
        strategy = await strategy_service.create_strategy(
            name="admin-double", code=CODE, owner_id=admin.id, is_admin=True
        )
        first, second = await asyncio.gather(
            strategy_service.create_instance(
                strategy["strategy_id"],
                version=1,
                owner_id=admin.id,
                is_admin=True,
            ),
            strategy_service.create_instance(
                strategy["strategy_id"],
                version=1,
                owner_id=admin.id,
                is_admin=True,
            ),
        )
        assert first["instance_id"] == second["instance_id"]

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

    async def test_instance_create_quota_and_live_quota_moved_to_start(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B-016/D-16-8：创建不校验实盘配额；启动按绑定 LIVE 账号计数。"""
        # P0：LIVE 启动先过能力门禁；本用例只验证配额顺序。
        monkeypatch.setattr(settings, "live_execution_capability", "PASS")
        user = await _seed_user(
            services, live_enabled=True, max_instances=1, max_live_instances=0
        )
        await _seed_account(services, 7001, owner_id=user.id, environment="LIVE")
        strategy = await strategy_service.create_strategy(
            name="a", code=CODE, owner_id=user.id, is_admin=False
        )
        instance = await strategy_service.create_instance(
            strategy["strategy_id"],
            version=1,
            owner_id=user.id,
            is_admin=False,
        )
        with pytest.raises(ValidationError, match="实例数量"):
            await strategy_service.create_instance(
                strategy["strategy_id"],
                version=1,
                owner_id=user.id,
                is_admin=False,
            )
        with pytest.raises(ValidationError, match="实盘实例数"):
            await strategy_service.start_instance(
                instance["instance_id"],
                actor_id=user.id,
                actor_name=user.username,
                is_admin=False,
            )

    async def test_admin_live_instance_quota_is_not_bypassed(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F-102=A：admin 也受 max_live_instances 限制，运行时不跳过配额。"""
        monkeypatch.setattr(settings, "live_execution_capability", "PASS")
        admin = await _seed_admin(services, "root-admin")
        async with services.session() as session:
            session.add(UserQuota(user_id=admin.id, max_live_instances=1))
        await _seed_account(services, 7003, owner_id=admin.id, environment="LIVE")
        # 第一条活动 LIVE 实例，占满 admin 的实盘配额。
        await _seed_instance(
            services,
            admin.id,
            instance_id="admin-live-1",
            account_id=7003,
            environment="LIVE",
            status="RUNNING",
        )
        await _seed_instance(
            services,
            admin.id,
            instance_id="admin-live-2",
            environment="LIVE",
            status="STOPPED",
        )

        with pytest.raises(ValidationError, match="实盘实例数"):
            await strategy_service.start_instance(
                "admin-live-2",
                actor_id=admin.id,
                actor_name=admin.username,
                is_admin=True,
            )
        instances = await _instances(services)
        assert instances["admin-live-2"].status == "STOPPED"

    async def test_instance_symbol_quota_deduplicates_symbols(
        self, services: Database
    ) -> None:
        """配额按去重 symbol：同一品种多周期只占一个品种额度。"""
        user = await _seed_user(services, max_symbols_per_instance=1)
        strategy = await strategy_service.create_strategy(
            name="a", code=CODE, owner_id=user.id, is_admin=False
        )
        instance = await strategy_service.create_instance(
            strategy["strategy_id"],
            version=1,
            owner_id=user.id,
            is_admin=False,
        )
        # B8-D：订阅由 PLAN 推导 = universe × (evaluation ∪ execution)；
        # 同品种多周期只占一个品种额度。
        assert instance["subscriptions"] == [
            {"symbol": "rb", "interval": "15m"},
            {"symbol": "rb", "interval": "1m"},
        ]
        # 把 PLAN universe 扩到两个品种后，推导订阅将占 2 个品种额度 → 拒绝。
        async with services.session() as session:
            strategy_row = (
                await session.execute(
                    select(Strategy).where(
                        Strategy.strategy_id == strategy["strategy_id"]
                    )
                )
            ).scalar_one()
            version = (
                await session.execute(
                    select(StrategyVersion).where(
                        StrategyVersion.strategy_pk == strategy_row.id,
                        StrategyVersion.version == 1,
                    )
                )
            ).scalar_one()
            version.plan = {
                **dict(version.plan or {}),
                "universe": {"mode": "symbols", "symbols": ["rb", "hc"]},
            }
        with pytest.raises(ValidationError, match="单实例订阅品种数"):
            await strategy_service.create_instance(
                strategy["strategy_id"],
                version=1,
                owner_id=user.id,
                is_admin=False,
            )

    async def test_owner_can_start_own_instance_in_sandbox(self, services: Database) -> None:
        user = await _seed_user(services)
        await _seed_account(services, 7002, owner_id=user.id, environment="SIM")
        strategy = await strategy_service.create_strategy(
            name="a", code=CODE, owner_id=user.id, is_admin=False
        )
        instance = await strategy_service.create_instance(
            strategy["strategy_id"],
            version=1,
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
        assert started["account_id"] == 7002
        assert started["execution_environment"] == "SIM"
        # M4-F-2：不再限制全局单活动实例；第二个实例也可进入 STARTING。
        # 不同资金切片避免命中 F-102 重复提交窗口，验证第二个实例也能启动。
        instance2 = await strategy_service.create_instance(
            strategy["strategy_id"],
            version=1,
            capital_slice=Decimal("900000"),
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

    async def test_instance_model_mode_defaults_to_sim(
        self, services: Database
    ) -> None:
        """B-015：ORM 未显式给 mode 时默认 SIM（不再落到 SHADOW）。"""
        async with services.session() as session:
            strategy = Strategy(
                strategy_id="stg-default-mode",
                name="default",
                type="USER",
                universe=["rb"],
                status="READY",
            )
            session.add(strategy)
            await session.flush()
            instance = StrategyInstance(
                instance_id="si-default-mode",
                strategy_pk=strategy.id,
                param_version=1,
                status="STOPPED",
                subscriptions=[],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
            )
            session.add(instance)
            await session.flush()
            assert instance.mode == "SIM"

    async def test_daily_backtest_quota(self, services: Database) -> None:
        user = await _seed_user(services, max_daily_backtests=0)
        with pytest.raises(ValidationError, match="今日回测"):
            async with services.session() as session:
                await quota_service.ensure_backtest_create(session, user.id)


class TestPermissionRevocation:
    """F-87：权限撤销与运行态联动（用户事务 + 唯一写点 + 启动校验）。"""

    async def test_disable_user_stops_all_active_instances(
        self, services: Database
    ) -> None:
        admin = await _seed_admin(services)
        user = await _seed_user(services, live_enabled=True)
        for instance_id in ("si-sim2", "si-sim", "si-live"):
            await _seed_instance(services, user.id, instance_id=instance_id)
        # 已停止实例不得被重复处理
        await _seed_instance(
            services, user.id, instance_id="si-old", status="STOPPED"
        )

        result = await user_service.update_user(
            user.id, actor_id=admin.id, actor_name=admin.username, status="disabled"
        )

        assert sorted(result["stopped_instances"]) == ["si-live", "si-sim", "si-sim2"]
        rows = await _instances(services)
        for instance_id in ("si-sim", "si-sim2", "si-live"):
            assert rows[instance_id].status == "STOPPED"
            assert rows[instance_id].last_error == strategy_service.PERMISSION_USER_DISABLED
        assert rows["si-old"].status == "STOPPED"

        async with services.session() as session:
            audits = (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action.in_(["user.update", "strategy.permission_revoked"])
                    )
                )
            ).scalars().all()
            risks = (
                await session.execute(
                    select(RiskEvent).where(
                        RiskEvent.rule == strategy_service.PERMISSION_REVOKED_RULE
                    )
                )
            ).scalars().all()
        assert {row.action for row in audits} == {
            "user.update",
            "strategy.permission_revoked",
        }
        revoked = next(row for row in audits if row.action == "strategy.permission_revoked")
        assert revoked.actor == admin.username
        assert revoked.detail["target_user_id"] == user.id
        assert sorted(revoked.detail["instance_ids"]) == ["si-live", "si-sim", "si-sim2"]
        # 每个被停实例一条 P0 风险事件（A1-87-06 条数 = 实例数）。
        assert sorted(str(row.instance_id) for row in risks) == [
            "si-live",
            "si-sim",
            "si-sim2",
        ]
        assert {row.severity for row in risks} == {"P0"}

    async def test_live_disabled_stops_only_live_instances(
        self, services: Database
    ) -> None:
        admin = await _seed_admin(services)
        user = await _seed_user(services, "alice", live_enabled=True)
        await _seed_account(services, 7101, owner_id=user.id, environment="SIM")
        await _seed_account(
            services, 7102, owner_id=user.id, environment="LIVE", is_active=False
        )
        await _seed_instance(
            services,
            user.id,
            instance_id="si-sim",
            account_id=7101,
            environment="SIM",
        )
        await _seed_instance(
            services,
            user.id,
            instance_id="si-live",
            account_id=7102,
            environment="LIVE",
        )

        result = await user_service.update_user(
            user.id, actor_id=admin.id, actor_name=admin.username, live_enabled=False
        )

        assert result["stopped_instances"] == ["si-live"]
        rows = await _instances(services)
        assert rows["si-live"].status == "STOPPED"
        assert rows["si-live"].last_error == strategy_service.PERMISSION_LIVE_DISABLED
        assert rows["si-sim"].status == "RUNNING"
        assert rows["si-sim"].last_error is None

    async def test_reenable_does_not_restore_instances(self, services: Database) -> None:
        admin = await _seed_admin(services)
        user = await _seed_user(services)
        await _seed_instance(services, user.id, instance_id="si-sim")
        await user_service.update_user(
            user.id, actor_id=admin.id, actor_name=admin.username, status="disabled"
        )

        result = await user_service.update_user(
            user.id, actor_id=admin.id, actor_name=admin.username, status="active"
        )

        assert result["stopped_instances"] == []
        rows = await _instances(services)
        assert rows["si-sim"].status == "STOPPED"

    async def test_stop_instances_by_owner_is_idempotent(self, services: Database) -> None:
        user = await _seed_user(services)
        await _seed_instance(services, user.id, instance_id="si-sim")

        first = await strategy_service.stop_instances_by_owner(
            user.id,
            reason=strategy_service.PERMISSION_USER_DISABLED,
            last_error=strategy_service.PERMISSION_USER_DISABLED,
            actor="tester",
        )
        second = await strategy_service.stop_instances_by_owner(
            user.id,
            reason=strategy_service.PERMISSION_USER_DISABLED,
            last_error=strategy_service.PERMISSION_USER_DISABLED,
            actor="tester",
        )

        assert first == ["si-sim"]
        assert second == []
        async with services.session() as session:
            audit_count = len(
                (
                    await session.execute(
                        select(AuditLog).where(
                            AuditLog.action == "strategy.permission_revoked"
                        )
                    )
                ).scalars().all()
            )
        assert audit_count == 1

    async def test_start_rejected_after_disable(self, services: Database) -> None:
        admin = await _seed_admin(services)
        user = await _seed_user(services)
        await _seed_instance(
            services, user.id, instance_id="si-sim", status="STOPPED"
        )
        await user_service.update_user(
            user.id, actor_id=admin.id, actor_name=admin.username, status="disabled"
        )

        with pytest.raises(ValidationError, match="禁用"):
            await strategy_service.start_instance(
                "si-sim",
                actor_id=admin.id,
                actor_name=admin.username,
                is_admin=True,
            )

    async def test_start_live_rejected_when_live_disabled(
        self, services: Database
    ) -> None:
        user = await _seed_user(services, live_enabled=False)
        await _seed_account(services, 7201, owner_id=user.id, environment="LIVE")
        await _seed_instance(
            services, user.id, instance_id="si-live", status="STOPPED"
        )

        with pytest.raises(ValidationError, match="实盘权限"):
            await strategy_service.start_instance(
                "si-live",
                actor_id=user.id,
                actor_name=user.username,
                is_admin=False,
            )

    async def test_start_rejected_when_owner_missing(self, services: Database) -> None:
        await _seed_instance(
            services, None, instance_id="si-null", status="STOPPED"
        )

        with pytest.raises(ValidationError, match="缺少归属用户"):
            await strategy_service.start_instance(
                "si-null",
                actor_id=1,
                actor_name="admin",
                is_admin=True,
            )

    async def test_concurrent_start_and_disable_never_leaves_active_instance(
        self, services: Database
    ) -> None:
        """INV-87-1：启动与禁用并发，提交后实例不得停在 STARTING/RUNNING。"""
        admin = await _seed_admin(services)
        user = await _seed_user(services)
        await _seed_account(services, 7301, owner_id=user.id, environment="SIM")
        await _seed_instance(
            services, user.id, instance_id="si-race", status="STOPPED"
        )

        results = await asyncio.gather(
            strategy_service.start_instance(
                "si-race",
                actor_id=admin.id,
                actor_name=admin.username,
                is_admin=True,
            ),
            user_service.update_user(
                user.id, actor_id=admin.id, actor_name=admin.username, status="disabled"
            ),
            return_exceptions=True,
        )

        for result in results:
            assert not isinstance(result, Exception) or isinstance(result, ValidationError)
        rows = await _instances(services)
        assert rows["si-race"].status == "STOPPED"

    async def test_delete_user_stops_instances_cancels_pending_and_returns_ids(
        self, services: Database
    ) -> None:
        """F-87 §2.3：删除前停实例 + 显式取消 PENDING（不只靠 FK CASCADE）。"""
        admin = await _seed_admin(services)
        user = await _seed_user(services)
        await _seed_instance(services, user.id, instance_id="si-del")
        await _seed_pending(services, instance_id="si-del", owner_id=user.id)

        stopped = await user_service.delete_user(
            user.id, actor_id=admin.id, actor_name=admin.username
        )

        assert stopped == ["si-del"]
        assert "si-del" not in await _instances(services)
        async with services.session() as session:
            intents = (
                await session.execute(
                    select(StrategyOrderIntent).where(
                        StrategyOrderIntent.instance_id == "si-del"
                    )
                )
            ).scalars().all()
            cancelled_audits = (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == strategy_intent_service.AUDIT_INTENT_CANCELLED
                    )
                )
            ).scalars().all()
            cancelled_risks = (
                await session.execute(
                    select(RiskEvent).where(
                        RiskEvent.rule == strategy_intent_service.RISK_INTENT_CANCELLED
                    )
                )
            ).scalars().all()
        # intent 无实例 FK：删除用户后保留 CANCELLED 历史行，不依赖 CASCADE 清理。
        assert [row.status for row in intents] == ["CANCELLED"]
        assert len(cancelled_audits) == 1
        assert cancelled_audits[0].detail["reason"] == strategy_service.PERMISSION_USER_DELETED
        assert len(cancelled_risks) == 1
