"""W-MA-D：strategy_core 对 DRAINING 实例的识别与生命周期。

覆盖：
- supervisor 加载 DRAINING（get_active_instances）；
- ready 回报不把 DRAINING 覆盖成 RUNNING；
- 权限巡检/批量停止识别 DRAINING；
- DRAINING 不占 max_live_instances；
- 绑定账号 retained 继续、离线停止、判定失败保守继续。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.errors import ValidationError
from futures_trading.common.security import hash_password
from futures_trading.processes import strategy_core
from futures_trading.trading.application import (
    quota_service,
    strategy_intent_service,
    strategy_service,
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


class _FakeSandbox:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self._messages = messages
        self.stopped = False

    async def messages(self):
        for message in self._messages:
            yield message

    async def stop(self) -> None:
        self.stopped = True


class _FakeBus:
    async def publish_order_command(self, _payload: dict[str, Any]) -> None:
        return None

    async def publish_outcome(self, _payload: dict[str, Any]) -> None:
        return None

    async def publish(self, _channel: str, _payload: dict[str, Any]) -> None:
        return None


@pytest.fixture
async def services(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(strategy_service, "database", db)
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


async def test_ready_event_does_not_overwrite_draining_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status_calls: list[tuple[str, str]] = []
    audits: list[tuple[str, dict[str, Any]]] = []
    logs: list[tuple[str, str, str]] = []

    async def fake_status(instance_id: str, status: str, _error: str | None = None) -> None:
        status_calls.append((instance_id, status))

    async def fake_audit(action: str, _actor: str, detail: dict[str, Any]) -> None:
        audits.append((action, detail))

    async def fake_log(
        instance_id: str, message: str, level: str = "INFO", _ts: Any = None
    ) -> None:
        logs.append((instance_id, message, level))

    async def no_account_check(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(strategy_core, "set_instance_status", fake_status)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    monkeypatch.setattr(strategy_core, "log_message", fake_log)
    monkeypatch.setattr(
        strategy_core.StrategySupervisor, "_ensure_account_unchanged", no_account_check
    )

    await strategy_core.StrategySupervisor()._consume_worker(
        _FakeSandbox([{"type": "ready", "last_bar_ts": None}]),  # type: ignore[arg-type]
        "si-draining",
        _FakeBus(),  # type: ignore[arg-type]
        False,
        owner_id=1,
        runtime_account_id=101,
        draining=True,
    )

    assert status_calls == []  # 不得写 RUNNING
    assert [action for action, _ in audits] == ["strategy.draining_resumed"]
    assert any("DRAINING" in message for _iid, message, _level in logs)


async def test_monitor_restarts_worker_when_draining_flag_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB 从 RUNNING 切到 DRAINING（或用户手动启动）时重建沙箱。"""
    async def running(_iid: str) -> str:
        return "RUNNING"

    monkeypatch.setattr(strategy_core, "get_instance_status", running)
    sandbox_old = _FakeSandbox([])
    await strategy_core.StrategySupervisor()._monitor(
        sandbox_old, "si-draining", draining=True  # type: ignore[arg-type]
    )
    assert sandbox_old.stopped is True

    async def draining(_iid: str) -> str:
        return strategy_service.DRAINING_STATUS

    monkeypatch.setattr(strategy_core, "get_instance_status", draining)
    sandbox_manual_start = _FakeSandbox([])
    await strategy_core.StrategySupervisor()._monitor(
        sandbox_manual_start, "si-draining", draining=False  # type: ignore[arg-type]
    )
    assert sandbox_manual_start.stopped is True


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
        strategy_core.AccountRuntimeRegistry, "snapshot", fake_snapshot
    )

    # 101 已非 active，但 retained（有减仓/保护敞口）→ 继续。
    assert (
        await strategy_core.ensure_runtime_account(
            instance_id="si-draining", runtime_account_id=101
        )
        == 101
    )

    # 101 不再 retained → 停止。
    state["snapshot"] = _Snapshot({202})
    with pytest.raises(strategy_core.AccountBindingChanged, match="已不在线"):
        await strategy_core.ensure_runtime_account(
            instance_id="si-draining", runtime_account_id=101
        )

    # 判定不可用 → 保守继续（不误停保护中的实例）。
    state["snapshot"] = _Snapshot(set(), available=False)
    assert (
        await strategy_core.ensure_runtime_account(
            instance_id="si-draining", runtime_account_id=101
        )
        == 101
    )


async def test_ensure_runtime_account_missing_binding_fails_closed() -> None:
    with pytest.raises(strategy_core.AccountBindingChanged):
        await strategy_core.ensure_runtime_account(
            instance_id="si-legacy", runtime_account_id=None
        )
