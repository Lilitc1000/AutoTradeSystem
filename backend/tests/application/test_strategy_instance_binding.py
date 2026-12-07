"""B-016：策略实例启动绑定账号、环境快照与无账号拒绝。

覆盖：
- 无 active 账号允许创建 STOPPED，启动同步拒绝且不写 STARTING；
- 启动绑定 owner 当前 active 账号，execution_environment 由账号环境推导；
- LIVE 权限、SIM 放行、重复 start 幂等、mode 不参与执行判定；
- 历史未绑定实例首启绑定当前 active。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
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
from futures_trading.trading.application.strategy_service import StrategyContractError
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Strategy,
    StrategyInstance,
    StrategyVersion,
    TradeAccount,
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


async def _seed_user(
    db: Database, *, username: str = "b016-user", live_enabled: bool = False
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
        return user


async def _seed_account(
    db: Database,
    account_id: int,
    *,
    owner_id: int,
    environment: str,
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


async def _create_strategy(user: WebUser) -> str:
    result = await strategy_service.create_strategy(
        name="b016", code=CODE, owner_id=user.id, is_admin=False
    )
    strategy_id = str(result["strategy_id"])
    await _mark_code(strategy_catalog.database, strategy_id)
    return strategy_id


async def _get_instance(db: Database, instance_id: str) -> StrategyInstance:
    async with db.session() as session:
        row = (
            await session.execute(
                select(StrategyInstance).where(
                    StrategyInstance.instance_id == instance_id
                )
            )
        ).scalar_one()
        return row


async def _audit_actions(db: Database, action: str) -> list[AuditLog]:
    async with db.session() as session:
        return list(
            (
                await session.execute(
                    select(AuditLog)
                    .where(AuditLog.action == action)
                    .order_by(AuditLog.id)
                )
            )
            .scalars()
            .all()
        )


class TestCreateWithoutAccount:
    async def test_create_is_stopped_and_unbound(self, services: Database) -> None:
        user = await _seed_user(services)
        strategy_id = await _create_strategy(user)
        instance = await strategy_service.create_instance(
            strategy_id,
            version=1,
            owner_id=user.id,
            is_admin=False,
        )
        assert instance["status"] == "STOPPED"
        assert instance["account_id"] is None
        assert instance["execution_environment"] is None
        assert instance["bound_at"] is None
        assert instance["mode"] == "SIM"  # legacy 占位

    async def test_start_without_active_account_is_rejected(
        self, services: Database
    ) -> None:
        user = await _seed_user(services)
        strategy_id = await _create_strategy(user)
        instance = await strategy_service.create_instance(
            strategy_id,
            version=1,
            owner_id=user.id,
            is_admin=False,
        )
        with pytest.raises(ValidationError, match="请先创建并激活交易账号"):
            await strategy_service.start_instance(
                instance["instance_id"],
                actor_id=user.id,
                actor_name=user.username,
                is_admin=False,
            )
        row = await _get_instance(services, instance["instance_id"])
        assert row.status == "STOPPED"
        assert row.account_id is None
        assert row.execution_environment is None
        audits = await _audit_actions(services, "strategy.start_rejected")
        assert len(audits) == 1
        assert audits[0].detail["reason_code"] == "NO_ACTIVE_ACCOUNT"


class TestStartBinding:
    async def test_binds_active_sim_without_live_enabled(self, services: Database) -> None:
        user = await _seed_user(services, live_enabled=False)
        await _seed_account(services, 801, owner_id=user.id, environment="SIM")
        strategy_id = await _create_strategy(user)
        instance = await strategy_service.create_instance(
            strategy_id,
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
        assert started["account_id"] == 801
        assert started["execution_environment"] == "SIM"
        assert started["bound_at"] is not None
        audits = await _audit_actions(services, "strategy.start")
        assert audits[0].detail["account_id"] == 801
        assert audits[0].detail["environment"] == "SIM"
        assert audits[0].detail["old_account_id"] is None

    async def test_binds_live_refused_without_live_enabled(
        self, services: Database
    ) -> None:
        user = await _seed_user(services, live_enabled=False)
        await _seed_account(services, 802, owner_id=user.id, environment="LIVE")
        strategy_id = await _create_strategy(user)
        instance = await strategy_service.create_instance(
            strategy_id,
            version=1,
            owner_id=user.id,
            is_admin=False,
        )
        with pytest.raises(ValidationError, match="实盘权限已关闭"):
            await strategy_service.start_instance(
                instance["instance_id"],
                actor_id=user.id,
                actor_name=user.username,
                is_admin=False,
            )
        row = await _get_instance(services, instance["instance_id"])
        assert row.status == "STOPPED"
        assert row.account_id is None
        assert row.execution_environment is None
        audits = await _audit_actions(services, "strategy.start_rejected")
        assert audits[-1].detail["reason_code"] == "LIVE_DISABLED"

    async def test_binds_live_with_live_enabled(
        self, services: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # P0：LIVE 启动必须能力门禁 PASS，API 同步判定与 supervisor 同源。
        monkeypatch.setattr(settings, "live_execution_capability", "PASS")
        user = await _seed_user(services, live_enabled=True)
        await _seed_account(services, 803, owner_id=user.id, environment="LIVE")
        strategy_id = await _create_strategy(user)
        instance = await strategy_service.create_instance(
            strategy_id,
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
        assert started["account_id"] == 803
        assert started["execution_environment"] == "LIVE"

    async def test_legacy_mode_does_not_affect_execution(self, services: Database) -> None:
        """B-016：即使历史行 mode=LIVE，执行环境仍只由绑定账号决定。"""
        user = await _seed_user(services, live_enabled=False)
        await _seed_account(services, 804, owner_id=user.id, environment="SIM")
        async with services.session() as session:
            strategy = Strategy(
                strategy_id="stg-mode-legacy",
                name="legacy",
                owner_id=user.id,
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
                code_hash="mode-legacy",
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
                    instance_id="si-mode-legacy",
                    owner_id=user.id,
                    strategy_pk=strategy.id,
                    strategy_version_pk=version.id,
                    param_version=1,
                    mode="LIVE",  # legacy 脏值，不得参与判定
                    status="STOPPED",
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
        started = await strategy_service.start_instance(
            "si-mode-legacy",
            actor_id=user.id,
            actor_name=user.username,
            is_admin=False,
        )
        assert started["status"] == "STARTING"
        assert started["execution_environment"] == "SIM"
        assert started["account_id"] == 804

    async def test_repeated_start_keeps_binding(self, services: Database) -> None:
        user = await _seed_user(services, live_enabled=True)
        await _seed_account(services, 805, owner_id=user.id, environment="SIM")
        await _seed_account(
            services, 806, owner_id=user.id, environment="SIM", is_active=False
        )
        strategy_id = await _create_strategy(user)
        instance = await strategy_service.create_instance(
            strategy_id,
            version=1,
            owner_id=user.id,
            is_admin=False,
        )
        first = await strategy_service.start_instance(
            instance["instance_id"], actor_id=user.id, actor_name=user.username, is_admin=False
        )
        assert first["account_id"] == 805
        # 运行期直接切 active（绕过 API，模拟外部改库），重复 start 不改绑定。
        async with services.session() as session:
            rows = (
                await session.execute(
                    select(TradeAccount).where(
                        TradeAccount.owner_id == user.id
                    )
                )
            ).scalars().all()
            for row in rows:
                row.is_active = row.id == 806
        second = await strategy_service.start_instance(
            instance["instance_id"], actor_id=user.id, actor_name=user.username, is_admin=False
        )
        assert second["account_id"] == 805
        assert second["execution_environment"] == "SIM"

    async def test_historical_instance_without_runtime_is_retired(
        self, services: Database
    ) -> None:
        """B8-A 硬切换：无版本/无 runtime 的历史实例不得再启动或绑定账号。"""
        user = await _seed_user(services)
        await _seed_account(services, 807, owner_id=user.id, environment="SIM")
        async with services.session() as session:
            strategy = Strategy(
                strategy_id="stg-historical",
                name="historical",
                owner_id=user.id,
                type="USER",
                universe=["rb"],
                status="READY",
            )
            session.add(strategy)
            await session.flush()
            session.add(
                StrategyInstance(
                    instance_id="si-historical",
                    owner_id=user.id,
                    strategy_pk=strategy.id,
                    param_version=1,
                    mode="SIM",
                    status="STOPPED",
                    subscriptions=[{"symbol": "rb", "interval": "15m"}],
                    state={},
                    capital_slice=Decimal("1000000"),
                    slice_peak=Decimal("1000000"),
                    daily_pnl=Decimal("0"),
                    created_at=datetime.now(UTC),
                )
            )
        with pytest.raises(strategy_service.StrategyContractError) as exc:
            await strategy_service.start_instance(
                "si-historical",
                actor_id=user.id,
                actor_name=user.username,
                is_admin=False,
            )
        assert exc.value.code == "LEGACY_STRATEGY_RETIRED"
        row = await _get_instance(services, "si-historical")
        assert row.status == "STOPPED"
        assert row.account_id is None
        assert row.bound_at is None


async def test_live_start_without_capability_is_422(
    services: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0：LIVE 未 PASS 能力门禁 → API 同步 422，不写 STARTING。"""
    monkeypatch.setattr(settings, "live_execution_capability", "")
    user = await _seed_user(services, username="cap-user", live_enabled=True)
    await _seed_account(services, 805, owner_id=user.id, environment="LIVE")
    strategy_id = await _create_strategy(user)
    instance = await strategy_service.create_instance(
        strategy_id, version=1, owner_id=user.id, is_admin=False
    )
    with pytest.raises(StrategyContractError) as caught:
        await strategy_service.start_instance(
            instance["instance_id"],
            actor_id=user.id,
            actor_name=user.username,
            is_admin=False,
        )
    assert caught.value.status_code == 422
    assert caught.value.code == "EXECUTION_CAPABILITY_UNAVAILABLE"
    row = await _get_instance(services, instance["instance_id"])
    assert row.status == "STOPPED"
    assert row.account_id is None
    assert row.execution_environment is None
    audits = await _audit_actions(services, "strategy.start_rejected")
    assert audits[-1].detail["reason_code"] == "EXECUTION_CAPABILITY_UNAVAILABLE"


async def test_live_start_with_unknown_account_environment_is_422(
    services: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0：账号环境未声明（UNKNOWN → effective LIVE）也 422，不得放行实盘。"""
    monkeypatch.setattr(settings, "live_execution_capability", "PASS")
    user = await _seed_user(services, username="env-user", live_enabled=True)
    await _seed_account(services, 806, owner_id=user.id, environment="UNKNOWN")
    strategy_id = await _create_strategy(user)
    instance = await strategy_service.create_instance(
        strategy_id, version=1, owner_id=user.id, is_admin=False
    )
    with pytest.raises(StrategyContractError) as caught:
        await strategy_service.start_instance(
            instance["instance_id"],
            actor_id=user.id,
            actor_name=user.username,
            is_admin=False,
        )
    assert caught.value.status_code == 422
    assert caught.value.code == "EXECUTION_CAPABILITY_UNAVAILABLE"
    row = await _get_instance(services, instance["instance_id"])
    assert row.status == "STOPPED"
    assert row.account_id is None
