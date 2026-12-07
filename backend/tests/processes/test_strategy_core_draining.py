"""W-MA-D：strategy_core 对 DRAINING 实例的识别与生命周期。

覆盖：
- supervisor 加载 DRAINING（get_active_instances）；
- 权限巡检/批量停止识别 DRAINING；
- DRAINING 不占 max_live_instances；
- 绑定账号 retained 继续、离线停止、判定失败保守继续。

旧 sandbox ``_consume_worker``/``_monitor`` 已随 B8-E 删除，DRAINING 行为由
新 live runtime 的 ``set_draining``/monitor 测试覆盖。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
from futures_trading.common.security import hash_password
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
from futures_trading.trading.application import (
    strategy_live_account_binding as account_binding_module,
)
from futures_trading.trading.application.quota_service import ensure_instance_start
from futures_trading.trading.application.strategy_intent_service import (
    INTENT_ACTIVE_STATUSES,
)
from futures_trading.trading.application.strategy_service import DRAINING_STATUS
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    Strategy,
    StrategyInstance,
    StrategyOrderIntent,
    TradeAccount,
    WebUser,
)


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


async def _seed_owner(
    db: Database, *, username: str = "drain-user", status: str = "active"
) -> int:
    async with db.session() as session:
        user = WebUser(
            username=username,
            password_hash=hash_password("password8"),
            role="user",
            live_enabled=True,
            status=status,
        )
        session.add(user)
        await session.flush()
        return int(user.id)


async def _seed_account(
    db: Database, account_id: int, *, owner_id: int, environment: str = "LIVE"
) -> None:
    async with db.session() as session:
        session.add(
            TradeAccount(
                id=account_id,
                owner_id=owner_id,
                name=f"drain-{account_id}",
                broker_id="9999",
                environment=environment,
                user_id=f"drain-u-{account_id}",
                encrypted_password="x",
                md_front="tcp://md",
                trade_front=f"tcp://td-{account_id}",
                is_active=True,
            )
        )


async def _seed_instance(
    db: Database,
    *,
    instance_id: str,
    owner_id: int,
    account_id: int,
    status: str,
    environment: str = "LIVE",
) -> None:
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
        session.add(
            StrategyInstance(
                instance_id=instance_id,
                owner_id=owner_id,
                strategy_pk=strategy.id,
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
            )
        )


async def _seed_close_pending(
    db: Database,
    *,
    instance_id: str,
    owner_id: int,  # noqa: ARG001 - intent 行经实例关联 owner
    account_id: int,
) -> None:
    now = datetime(2026, 1, 5, 14, 45)
    async with db.session() as session:
        session.add(
            StrategyOrderIntent(
                intent_id=f"int-{instance_id}",
                intent_key=f"key-{instance_id}",
                instance_id=instance_id,
                account_id=account_id,
                rule_id="rule-1",
                symbol="rb",
                contract="rb2510",
                action="CLOSE",
                direction="SHORT",
                quantity_mode="RISK",
                requested_lots=None,
                signal_bar_close_ts=now,
                signal_bar_close=Decimal("3500"),
                signal_timeframe="15m",
                execution_timeframe="1m",
                execution_open_ts=now,
                status="PENDING",
            )
        )


async def test_get_active_instances_includes_draining(services: Database) -> None:
    owner_id = await _seed_owner(services)
    await _seed_account(services, 101, owner_id=owner_id)
    await _seed_instance(
        services,
        instance_id="si-draining",
        owner_id=owner_id,
        account_id=101,
        status=DRAINING_STATUS,
    )

    rows = await strategy_service.get_active_instances()

    assert [row["instance_id"] for row in rows] == ["si-draining"]
    assert rows[0]["status"] == DRAINING_STATUS


async def test_permission_revoke_stops_draining_instance(services: Database) -> None:
    owner_id = await _seed_owner(services, username="drain-disabled", status="disabled")
    await _seed_account(services, 101, owner_id=owner_id)
    await _seed_instance(
        services,
        instance_id="si-draining",
        owner_id=owner_id,
        account_id=101,
        status=DRAINING_STATUS,
    )
    await _seed_close_pending(
        services, instance_id="si-draining", owner_id=owner_id, account_id=101
    )

    revoked = await strategy_service.list_permission_revoked_owners()
    assert [item["owner_id"] for item in revoked] == [owner_id]

    stopped = await strategy_service.stop_instances_by_owner(
        owner_id, reason="用户已禁用", last_error="用户已禁用"
    )
    assert stopped == ["si-draining"]

    async with services.session() as session:
        instance = (
            await session.execute(
                select(StrategyInstance).where(
                    StrategyInstance.instance_id == "si-draining"
                )
            )
        ).scalar_one()
        intent = (
            await session.execute(
                select(StrategyOrderIntent).where(
                    StrategyOrderIntent.instance_id == "si-draining"
                )
            )
        ).scalar_one()
    assert instance.status == "STOPPED"
    assert intent.status == "CANCELLED"
    assert intent.status not in INTENT_ACTIVE_STATUSES


async def test_draining_does_not_consume_live_quota(services: Database) -> None:
    owner_id = await _seed_owner(services)
    await _seed_account(services, 101, owner_id=owner_id, environment="LIVE")
    await _seed_instance(
        services,
        instance_id="si-draining",
        owner_id=owner_id,
        account_id=101,
        status=DRAINING_STATUS,
    )

    # 默认 max_live_instances=1；DRAINING 不占配额，本次启动校验应放行。
    async with services.session() as session:
        await ensure_instance_start(session, owner_id, environment="LIVE")

    # 再放一个活动 LIVE 实例后，配额应被占满。
    await _seed_instance(
        services,
        instance_id="si-active",
        owner_id=owner_id,
        account_id=101,
        status="RUNNING",
    )
    async with services.session() as session:
        with pytest.raises(ValidationError, match="配额不足"):
            await ensure_instance_start(session, owner_id, environment="LIVE")


async def test_ensure_runtime_account_keeps_retained_and_stops_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Snapshot:
        accounts_available = True
        active_ids = (202,)

        def __init__(self, retained: set[int], available: bool = True) -> None:
            self._retained = retained
            self.accounts_available = available

        def is_retained(self, account_id: int) -> bool:
            return int(account_id) in self._retained

    state: dict[str, Any] = {"snapshot": _Snapshot({101, 202})}

    async def fake_snapshot(_self: Any, **_kwargs: Any) -> _Snapshot:
        return state["snapshot"]

    monkeypatch.setattr(
        account_binding_module.AccountRuntimeRegistry, "snapshot", fake_snapshot
    )

    # 101 已非 active，但 retained（有减仓/保护敞口）→ 继续。
    assert (
        await account_binding_module.ensure_runtime_account(
            instance_id="si-draining", runtime_account_id=101
        )
        == 101
    )

    # 101 不再 retained → 停止。
    state["snapshot"] = _Snapshot({202})
    with pytest.raises(account_binding_module.AccountBindingChanged, match="已不在线"):
        await account_binding_module.ensure_runtime_account(
            instance_id="si-draining", runtime_account_id=101
        )

    # 判定不可用 → 保守继续（不误停保护中的实例）。
    state["snapshot"] = _Snapshot(set(), available=False)
    assert (
        await account_binding_module.ensure_runtime_account(
            instance_id="si-draining", runtime_account_id=101
        )
        == 101
    )


async def test_ensure_runtime_account_missing_binding_fails_closed() -> None:
    with pytest.raises(account_binding_module.AccountBindingChanged):
        await account_binding_module.ensure_runtime_account(
            instance_id="si-legacy", runtime_account_id=None
        )
