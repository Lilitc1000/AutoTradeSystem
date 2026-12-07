"""B8-A：旧运行时硬切换边界（实例创建/启动）。

旧 worker 只能写已归档的 ``strategy_pending_signals``，因此 B8-A 必须在入口
fail-closed：

- ``create_instance``：LEGACY/NULL 或快照不完整的版本 → ``LEGACY_STRATEGY_RETIRED``；
- ``start_instance``：实例 runtime_kind 为 LEGACY/NULL → ``LEGACY_STRATEGY_RETIRED``；
  实例与绑定版本 kind 不一致 → ``INSTANCE_RUNTIME_MISMATCH``。
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.common.security import hash_password
from futures_trading.trading.application import (
    strategy_catalog,
    strategy_instance_batch,
    strategy_instance_lifecycle,
    strategy_instance_query,
    strategy_instance_service,
    strategy_runtime_observation,
    strategy_service,
    strategy_state_payload,
    strategy_state_service,
    strategy_version_service,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database

pytestmark = pytest.mark.asyncio

CODE = """
from futures_trading.strategy_sdk import Strategy, Context, Bar

class Demo(Strategy):
    name = "demo"
    def on_bar(self, ctx: Context, bar: Bar) -> None:
        pass
"""

PLAN: dict[str, object] = {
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


@pytest.fixture
async def runtime_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    return db


async def _seed(
    db: Database, *, kind: str, plan: dict[str, object] | None
) -> tuple[str, int]:
    """返回 ``(owner_id, strategy_pk)``。"""
    async with db.session() as session:
        user = models.WebUser(
            username="b8a-runtime", password_hash=hash_password("password8"), role="user"
        )
        session.add(user)
        await session.flush()
        strategy = models.Strategy(
            strategy_id="stg-b8a-runtime",
            name="b8a-runtime",
            owner_id=int(user.id),
            type="USER",
            universe=["rb"],
            code=CODE,
            params_schema={},
            current_version=1,
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            models.StrategyVersion(
                strategy_pk=strategy.id,
                version=1,
                params={},
                code=CODE,
                code_hash="hash",
                params_schema={},
                changelog="test",
                kind=kind,
                plan=plan,
                plan_schema_version=1 if plan is not None else None,
                plan_hash="a" * 64 if plan is not None else None,
            )
        )
        return str(user.id), int(strategy.id)


async def test_create_instance_rejects_legacy_or_incomplete_version(
    runtime_db: Database,
) -> None:
    _, strategy_pk = await _seed(runtime_db, kind="LEGACY", plan=None)
    with pytest.raises(strategy_service.StrategyContractError) as exc:
        await strategy_service.create_instance(
            "stg-b8a-runtime",
            version=1,
            capital_slice=Decimal("1000000"),
            is_admin=True,
        )
    assert exc.value.code == "LEGACY_STRATEGY_RETIRED"
    async with runtime_db.session() as session:
        instances = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.strategy_pk == strategy_pk
                )
            )
        ).scalars().all()
    assert instances == []

    # CODE 但缺 PLAN 快照同样不可运行，防止“标记 CODE 即放行”绕过。
    async with runtime_db.session() as session:
        version = (
            await session.execute(
                select(models.StrategyVersion).where(
                    models.StrategyVersion.strategy_pk == strategy_pk
                )
            )
        ).scalar_one()
        version.kind = "CODE"
        version.plan = None
        version.plan_schema_version = None
        version.plan_hash = None
    with pytest.raises(strategy_service.StrategyContractError) as exc:
        await strategy_service.create_instance(
            "stg-b8a-runtime",
            version=1,
            capital_slice=Decimal("1000000"),
            is_admin=True,
        )
    assert exc.value.code == "LEGACY_STRATEGY_RETIRED"


async def test_create_instance_freezes_runtime_kind_and_snapshots(
    runtime_db: Database,
) -> None:
    _, strategy_pk = await _seed(runtime_db, kind="CODE", plan=PLAN)
    instance = await strategy_service.create_instance(
        "stg-b8a-runtime",
        version=1,
        capital_slice=Decimal("1000000"),
        is_admin=True,
    )
    async with runtime_db.session() as session:
        row = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == instance["instance_id"]
                )
            )
        ).scalar_one()
    assert row.runtime_kind == "CODE"
    assert row.plan_snapshot == PLAN
    assert row.plan_hash == "a" * 64
    assert row.plan_schema_version == 1
    assert row.ir_snapshot is None
    assert row.last_event_seq == 0


async def test_start_instance_rejects_legacy_runtime(
    runtime_db: Database,
) -> None:
    owner_id, strategy_pk = await _seed(runtime_db, kind="LEGACY", plan=None)
    async with runtime_db.session() as session:
        version = (
            await session.execute(
                select(models.StrategyVersion).where(
                    models.StrategyVersion.strategy_pk == strategy_pk
                )
            )
        ).scalar_one()
        session.add(
            models.StrategyInstance(
                instance_id="si-b8a-legacy",
                owner_id=int(owner_id),
                strategy_pk=strategy_pk,
                strategy_version_pk=version.id,
                param_version=1,
                mode="SIM",
                status="STOPPED",
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                daily_pnl=Decimal("0"),
                runtime_kind="LEGACY",
                last_event_seq=0,
            )
        )

    with pytest.raises(strategy_service.StrategyContractError) as exc:
        await strategy_service.start_instance(
            "si-b8a-legacy", actor_id=int(owner_id), actor_name="b8a-runtime", is_admin=True
        )
    assert exc.value.code == "LEGACY_STRATEGY_RETIRED"
    async with runtime_db.session() as session:
        row = (
            await session.execute(
                select(models.StrategyInstance).where(
                    models.StrategyInstance.instance_id == "si-b8a-legacy"
                )
            )
        ).scalar_one()
        rejected = (
            await session.execute(
                select(models.AuditLog).where(
                    models.AuditLog.action == "strategy.start_rejected"
                )
            )
        ).scalars().all()
    assert row.status == "STOPPED"
    assert row.account_id is None
    assert row.bound_at is None
    assert any(item.detail.get("reason_code") == "LEGACY_STRATEGY_RETIRED" for item in rejected)


async def test_start_instance_rejects_runtime_kind_mismatch(
    runtime_db: Database,
) -> None:
    owner_id, strategy_pk = await _seed(runtime_db, kind="IR", plan=PLAN)
    # IR 版本需 IR 快照才可运行；实例 runtime_kind 却写成 CODE。
    async with runtime_db.session() as session:
        version = (
            await session.execute(
                select(models.StrategyVersion).where(
                    models.StrategyVersion.strategy_pk == strategy_pk
                )
            )
        ).scalar_one()
        version.ir = {"schema_version": 1}
        version.ir_schema_version = 1
        version.compiled_hash = "b" * 64
        session.add(
            models.StrategyInstance(
                instance_id="si-b8a-mismatch",
                owner_id=int(owner_id),
                strategy_pk=strategy_pk,
                strategy_version_pk=version.id,
                param_version=1,
                mode="SIM",
                status="STOPPED",
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                daily_pnl=Decimal("0"),
                runtime_kind="CODE",
                plan_snapshot=PLAN,
                last_event_seq=0,
            )
        )

    with pytest.raises(strategy_service.StrategyContractError) as exc:
        await strategy_service.start_instance(
            "si-b8a-mismatch", actor_id=int(owner_id), actor_name="b8a-runtime", is_admin=True
        )
    assert exc.value.code == "INSTANCE_RUNTIME_MISMATCH"


async def test_create_instance_derives_subscriptions_from_plan(
    runtime_db: Database,
) -> None:
    """B8-D：省略 subscriptions 时由 PLAN 推导；显式不一致必须 422。"""
    await _seed(runtime_db, kind="CODE", plan=PLAN)
    instance = await strategy_service.create_instance(
        "stg-b8a-runtime",
        version=1,
        capital_slice=Decimal("1000000"),
        is_admin=True,
    )
    assert instance["subscriptions"] == [
        {"symbol": "rb", "interval": "15m"},
        {"symbol": "rb", "interval": "1m"},
    ]

    # 显式一致（顺序不同）允许。
    matched = await strategy_service.create_instance(
        "stg-b8a-runtime",
        version=1,
        subscriptions=["rb@1m", "rb@15m"],
        capital_slice=Decimal("900000"),
        is_admin=True,
    )
    assert matched["subscriptions"] == [
        {"symbol": "rb", "interval": "1m"},
        {"symbol": "rb", "interval": "15m"},
    ]

    with pytest.raises(strategy_service.StrategyContractError) as exc:
        await strategy_service.create_instance(
            "stg-b8a-runtime",
            version=1,
            subscriptions=["rb@15m"],
            capital_slice=Decimal("800000"),
            is_admin=True,
        )
    assert exc.value.code == "INSTANCE_SUBSCRIPTIONS_MISMATCH"
