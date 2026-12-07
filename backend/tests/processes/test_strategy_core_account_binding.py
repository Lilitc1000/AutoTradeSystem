"""策略实例账号绑定与 B8-E 旧入口退役。

覆盖：
- supervisor 只读实例持久绑定账号，不再解析 owner 当前 active（B-016）；
- B8-E：LEGACY/NULL 只读拒绝、IR/CODE 只走 live 入口、无绑定账号 fail-closed；
- ``load_runtime_payload(account_id=...)`` 只加载该账号持仓（A/B 不合并）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.processes import strategy_core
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
from futures_trading.trading.application.strategy_live_account_binding import (
    NoActiveAccountError,
    resolve_runtime_account,
)
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.models import WebUser

pytestmark = pytest.mark.asyncio


def _patch_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[tuple], list[tuple], list[tuple], list[tuple]]:
    status_calls: list[tuple] = []
    audit_calls: list[tuple] = []
    risk_calls: list[tuple] = []
    log_calls: list[tuple] = []

    async def fake_status(instance_id: str, status: str, error: str | None = None) -> None:
        status_calls.append((instance_id, status, error))

    async def fake_audit(action: str, actor: str, detail: dict) -> None:
        audit_calls.append((action, actor, detail))

    async def fake_risk(rule: str, severity: str, instance_id: str | None, detail: dict) -> None:
        risk_calls.append((rule, severity, instance_id, detail))

    async def fake_log(  # noqa: ANN001
        instance_id: str,
        message: str,
        level: str = "INFO",
        ts=None,  # noqa: ARG001
    ) -> None:
        log_calls.append((instance_id, message, level))

    monkeypatch.setattr(strategy_core, "set_instance_status", fake_status)
    monkeypatch.setattr(strategy_core, "record_audit", fake_audit)
    monkeypatch.setattr(strategy_core, "record_risk_event", fake_risk)
    monkeypatch.setattr(strategy_core, "log_message", fake_log)
    return status_calls, audit_calls, risk_calls, log_calls


class TestResolveRuntimeAccount:
    async def test_uses_persisted_binding(self) -> None:
        account_id = await resolve_runtime_account(
            instance_id="si-sim", bound_account_id=7
        )
        assert account_id == 7

    async def test_missing_binding_refuses(self) -> None:
        with pytest.raises(NoActiveAccountError, match="缺少启动绑定"):
            await resolve_runtime_account(
                instance_id="si-live", bound_account_id=None
            )

    async def test_run_instance_stops_without_binding(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B8-E：IR/CODE 无启动绑定账号时走 live fail-closed，不启旧沙箱。"""
        status_calls, audit_calls, risk_calls, log_calls = _patch_side_effects(monkeypatch)

        async def fake_payload(
            _instance_id: str,
            *,
            account_id: int | None = None,  # noqa: ARG001
        ):
            return {
                "instance_id": "si-live",
                "owner_id": 1,
                "account_id": None,
                "execution_environment": "LIVE",
                "status": "STARTING",
                "runtime_kind": "IR",
                "subscriptions": [{"symbol": "rb", "interval": "15m"}],
            }

        monkeypatch.setattr(strategy_core, "load_runtime_payload", fake_payload)
        await strategy_core.StrategySupervisor()._run_instance("si-live")

        assert status_calls[-1][1] == "STOPPED"
        assert any(action == "strategy.live_rejected" for action, *_ in audit_calls)
        assert risk_calls[-1][0] == "NO_ACTIVE_ACCOUNT"
        assert any("缺少启动绑定" in message for _iid, message, _level in log_calls)

    async def test_run_instance_rejects_legacy_without_old_sandbox(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B8-E：LEGACY/NULL 只读；不得调用旧 sandbox/live runtime。"""
        status_calls, audit_calls, risk_calls, _log_calls = _patch_side_effects(monkeypatch)

        async def fake_payload(
            _instance_id: str,
            *,
            account_id: int | None = None,  # noqa: ARG001
        ):
            return {
                "instance_id": "si-legacy",
                "owner_id": 1,
                "account_id": 101,
                "execution_environment": "SIM",
                "status": "RUNNING",
                "runtime_kind": None,
                "subscriptions": [],
            }

        async def forbidden_live(*_args, **_kwargs):  # noqa: ANN002, ANN003
            raise AssertionError("LEGACY/NULL 不得进入 live runtime")

        monkeypatch.setattr(strategy_core, "load_runtime_payload", fake_payload)
        monkeypatch.setattr(strategy_core.StrategySupervisor, "_run_live_instance", forbidden_live)
        await strategy_core.StrategySupervisor()._run_instance("si-legacy")

        assert status_calls[-1][1] == "STOPPED"
        assert any(action == "strategy.live_rejected" for action, *_ in audit_calls)
        assert risk_calls[-1][0] == "LEGACY_STRATEGY_RETIRED"
        assert risk_calls[-1][1] == "P1"

    @pytest.mark.parametrize("runtime_kind", ["IR", "CODE"])
    async def test_run_instance_routes_new_kind_to_live(
        self, monkeypatch: pytest.MonkeyPatch, runtime_kind: str
    ) -> None:
        """B8-E：新 IR/CODE 实例仍走唯一 live 入口。"""
        _patch_side_effects(monkeypatch)
        routed: list[str] = []

        async def fake_payload(
            _instance_id: str,
            *,
            account_id: int | None = None,  # noqa: ARG001
        ):
            return {
                "instance_id": "si-live-core",
                "owner_id": 1,
                "account_id": 101,
                "execution_environment": "SIM",
                "status": "RUNNING",
                "runtime_kind": runtime_kind,
                "subscriptions": [{"symbol": "rb", "interval": "15m"}],
            }

        async def fake_live(_self, instance_id, payload):  # noqa: ANN001
            routed.append(f"{instance_id}:{payload['runtime_kind']}")

        monkeypatch.setattr(strategy_core, "load_runtime_payload", fake_payload)
        monkeypatch.setattr(strategy_core.StrategySupervisor, "_run_live_instance", fake_live)
        await strategy_core.StrategySupervisor()._run_instance("si-live-core")
        assert routed == [f"si-live-core:{runtime_kind}"]


async def test_load_runtime_payload_does_not_merge_accounts(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0/W2-02：同一实例 A/B 持仓按 account_id 分离，不合并。"""
    monkeypatch.setattr(strategy_catalog, "database", db)
    monkeypatch.setattr(strategy_instance_batch, "database", db)
    monkeypatch.setattr(strategy_instance_query, "database", db)
    monkeypatch.setattr(strategy_instance_lifecycle, "database", db)
    monkeypatch.setattr(strategy_instance_service, "database", db)
    monkeypatch.setattr(strategy_runtime_observation, "database", db)
    monkeypatch.setattr(strategy_state_payload, "database", db)
    monkeypatch.setattr(strategy_state_service, "database", db)
    monkeypatch.setattr(strategy_version_service, "database", db)
    async with db.session() as session:
        for account_id, user_id in ((101, "bind-a"), (102, "bind-b")):
            session.add(
                models.TradeAccount(
                    id=account_id,
                    name=f"acct-{account_id}",
                    broker_id="9999",
                    user_id=user_id,
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front="tcp://td",
                )
            )
        strategy = models.Strategy(
            strategy_id="stg-acct-bind",
            name="account bind",
            type="USER",
            universe=["rb"],
            status="READY",
        )
        session.add(strategy)
        await session.flush()
        session.add(
            models.StrategyInstance(
                instance_id="si-acct-bind",
                strategy_pk=strategy.id,
                param_version=1,
                mode="SIM",
                status="RUNNING",
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                daily_pnl=Decimal("0"),
            )
        )
        await session.flush()
        for suffix, account_id, quantity in (("a", 101, "2"), ("b", 102, "5")):
            order = models.Order(
                order_id=f"bind-o-{suffix}",
                idempotency_key=f"bind-k-{suffix}",
                account_id=account_id,
                instance_id="si-acct-bind",
                contract="rb2701",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal(quantity),
                price_type="LIMIT",
                limit_price=Decimal("3000"),
                status="FILLED",
                filled_quantity=Decimal(quantity),
                avg_fill_price=Decimal("3000"),
            )
            session.add(order)
            await session.flush()
            session.add(
                models.Trade(
                    order_pk=order.id,
                    account_id=account_id,
                    quantity=Decimal(quantity),
                    price=Decimal("3000"),
                    trade_id=f"bind-t-{suffix}",
                    ts=datetime(2026, 11, 2, 10, 0, tzinfo=UTC),
                )
            )

    payload_a = await strategy_service.load_runtime_payload(
        "si-acct-bind", account_id=101
    )
    payload_b = await strategy_service.load_runtime_payload(
        "si-acct-bind", account_id=102
    )
    assert payload_a is not None and payload_b is not None
    assert payload_a["runtime_account_id"] == 101
    assert payload_b["runtime_account_id"] == 102
    assert [(p["contract"], Decimal(p["quantity"])) for p in payload_a["positions"]] == [
        ("rb2701", Decimal("2"))
    ]
    assert [(p["contract"], Decimal(p["quantity"])) for p in payload_b["positions"]] == [
        ("rb2701", Decimal("5"))
    ]


class TestPermissionInspection:
    """F-87：supervisor 巡检活动实例 owner 权限（DB 直改兜底）。"""

    async def _seed(
        self,
        db,
        *,
        instance_id: str,
        owner_id: int | None,
        account_id: int | None = None,
        environment: str | None = None,
        status: str = "RUNNING",
    ) -> None:
        async with db.session() as session:
            strategy = models.Strategy(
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
                models.StrategyInstance(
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

    async def test_supervisor_stops_revoked_instances(
        self, db, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(strategy_instance_batch, "database", db)
        async with db.session() as session:
            disabled = WebUser(
                username="disabled",
                password_hash="x",
                role="user",
                status="disabled",
            )
            live_off = WebUser(
                username="live-off",
                password_hash="x",
                role="user",
                status="active",
                live_enabled=False,
            )
            session.add_all([disabled, live_off])
            await session.flush()
            disabled_id, live_off_id = disabled.id, live_off.id

        async with db.session() as session:
            session.add_all(
                [
                    models.TradeAccount(
                        id=9101,
                        owner_id=disabled_id,
                        name="disabled-sim",
                        broker_id="9999",
                        environment="SIM",
                        user_id="u-9101",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-9101",
                    ),
                    models.TradeAccount(
                        id=9102,
                        owner_id=live_off_id,
                        name="live-off-live",
                        broker_id="9999",
                        environment="LIVE",
                        user_id="u-9102",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-9102",
                    ),
                    models.TradeAccount(
                        id=9103,
                        owner_id=live_off_id,
                        name="live-off-sim",
                        broker_id="9999",
                        environment="SIM",
                        user_id="u-9103",
                        encrypted_password="x",
                        md_front="tcp://md",
                        trade_front="tcp://td-9103",
                    ),
                ]
            )

        await self._seed(
            db,
            instance_id="si-disabled",
            owner_id=disabled_id,
            account_id=9101,
            environment="SIM",
        )
        await self._seed(
            db,
            instance_id="si-live-off",
            owner_id=live_off_id,
            account_id=9102,
            environment="LIVE",
        )
        await self._seed(
            db,
            instance_id="si-sim-ok",
            owner_id=live_off_id,
            account_id=9103,
            environment="SIM",
        )
        await self._seed(db, instance_id="si-null-owner", owner_id=None)

        await strategy_core.StrategySupervisor()._enforce_active_permissions()

        async with db.session() as session:
            rows = {
                row.instance_id: row
                for row in (
                    await session.execute(
                        select(models.StrategyInstance).order_by(models.StrategyInstance.id)
                    )
                ).scalars().all()
            }
            risk_count = len(
                (
                    await session.execute(
                        select(models.RiskEvent).where(
                            models.RiskEvent.rule
                            == strategy_service.PERMISSION_REVOKED_RULE
                        )
                    )
                ).scalars().all()
            )
        assert rows["si-disabled"].status == "STOPPED"
        assert rows["si-disabled"].last_error == strategy_service.PERMISSION_USER_DISABLED
        assert rows["si-live-off"].status == "STOPPED"
        assert rows["si-live-off"].last_error == strategy_service.PERMISSION_LIVE_DISABLED
        assert rows["si-sim-ok"].status == "RUNNING"
        assert rows["si-null-owner"].status == "STOPPED"
        assert rows["si-null-owner"].last_error == strategy_service.PERMISSION_OWNER_MISSING
        assert risk_count == 3  # disabled + live-off + owner missing，SIM 保留

        # 幂等：再次巡检不重复写审计/风险事件
        await strategy_core.StrategySupervisor()._enforce_active_permissions()
        async with db.session() as session:
            risk_count_again = len(
                (
                    await session.execute(
                        select(models.RiskEvent).where(
                            models.RiskEvent.rule
                            == strategy_service.PERMISSION_REVOKED_RULE
                        )
                    )
                ).scalars().all()
            )
        assert risk_count_again == risk_count

    async def test_supervisor_isolates_owner_stop_failures(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """F-87：单个 owner 停止失败不得阻断同轮其他 owner。"""
        calls: list[int | None] = []

        async def fake_list() -> list[dict[str, object]]:
            return [
                {"owner_id": 1, "reason": "用户已被管理员禁用", "live_only": False},
                {"owner_id": 2, "reason": "实盘权限已关闭", "live_only": True},
            ]

        async def fake_stop(
            owner_id: int | None, **kwargs: object  # noqa: ARG001 - 对齐真实签名
        ) -> list[str]:
            calls.append(owner_id)
            if owner_id == 1:
                raise RuntimeError("boom")
            return ["si-ok"]

        monkeypatch.setattr(
            strategy_core, "list_permission_revoked_owners", fake_list
        )
        monkeypatch.setattr(
            strategy_core, "stop_instances_by_owner", fake_stop
        )

        await strategy_core.StrategySupervisor()._enforce_active_permissions()

        assert calls == [1, 2]
