"""P0：策略实例运行期账号绑定与 A/B 持仓隔离。

覆盖：
- supervisor 只读实例持久绑定账号，不再解析 owner 当前 active（B-016）；
- 绑定缺失时拒绝启动；运行中账号变化 → 停止实例 + P0 风险事件，且不发单；
- 空转消息按 5s 节流校验，不再每批 get_active_id；
- ``load_runtime_payload(account_id=...)`` 只加载该账号持仓（A/B 不合并）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from futures_trading.processes import strategy_core
from futures_trading.trading.application import strategy_service
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.models import WebUser

pytestmark = pytest.mark.asyncio


class FakeSandbox:
    def __init__(self, messages: list[dict[str, object]]) -> None:
        self._messages = messages

    async def messages(self):
        for message in self._messages:
            yield message


class FakeBus:
    def __init__(self) -> None:
        self.published: list[dict[str, object]] = []
        self.outcomes: list[dict[str, object]] = []

    async def publish_order_command(self, payload: dict[str, object]) -> None:
        self.published.append(payload)

    async def publish_outcome(self, payload: dict[str, object]) -> None:
        self.outcomes.append(payload)


def _patch_account(
    monkeypatch: pytest.MonkeyPatch, retained_ids: set[int]
) -> list[int]:
    """运行态判定替身：``retained_ids`` 是 active ∪ retained 的集合。"""
    calls: list[int] = []

    class _Snapshot:
        accounts_available = True
        active_ids = tuple(sorted(retained_ids))

        def is_retained(self, account_id: int) -> bool:
            calls.append(int(account_id))
            return int(account_id) in retained_ids

    async def fake_snapshot(self, **_kwargs):  # noqa: ANN001, ANN003, ARG001
        return _Snapshot()

    monkeypatch.setattr(strategy_core.AccountRuntimeRegistry, "snapshot", fake_snapshot)
    return calls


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
        account_id = await strategy_core.resolve_runtime_account(
            instance_id="si-sim", bound_account_id=7
        )
        assert account_id == 7

    async def test_missing_binding_refuses(self) -> None:
        with pytest.raises(strategy_core.NoActiveAccountError, match="缺少启动绑定"):
            await strategy_core.resolve_runtime_account(
                instance_id="si-live", bound_account_id=None
            )

    async def test_run_instance_stops_without_binding(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B-016：没有启动绑定账号时不得进沙箱（fail-closed）。"""
        status_calls, audit_calls, _risk_calls, log_calls = _patch_side_effects(monkeypatch)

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
                "subscriptions": [{"symbol": "rb", "interval": "15m"}],
            }

        monkeypatch.setattr(strategy_core, "load_runtime_payload", fake_payload)

        class _ForbiddenSandbox:
            def __init__(self, **_kwargs: object) -> None:
                raise AssertionError("无绑定账号时不得启动沙箱")

        monkeypatch.setattr(strategy_core, "SandboxProcess", _ForbiddenSandbox)
        await strategy_core.StrategySupervisor()._run_instance("si-live")

        assert status_calls
        assert status_calls[-1][1] == "STOPPED"
        assert "缺少启动绑定" in str(status_calls[-1][2])
        assert any(action == "strategy.no_active_account" for action, *_ in audit_calls)
        assert any("缺少启动绑定" in message for _iid, message, _level in log_calls)

    async def test_run_instance_stops_without_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        status_calls, audit_calls, _risk_calls, _log_calls = _patch_side_effects(monkeypatch)

        async def fake_payload(
            _instance_id: str,
            *,
            account_id: int | None = None,  # noqa: ARG001
        ):
            return {
                "instance_id": "si-bad",
                "owner_id": 1,
                "account_id": 101,
                "execution_environment": None,
                "status": "STARTING",
                "subscriptions": [],
            }

        monkeypatch.setattr(strategy_core, "load_runtime_payload", fake_payload)
        monkeypatch.setattr(
            strategy_core,
            "SandboxProcess",
            lambda **_kwargs: (_ for _ in ()).throw(AssertionError("不得启动沙箱")),
        )
        await strategy_core.StrategySupervisor()._run_instance("si-bad")
        assert status_calls[-1][1] == "STOPPED"
        assert any(
            action == "strategy.unsupported_environment" for action, *_ in audit_calls
        )


class TestRuntimeAccountChange:
    async def test_account_change_stops_instance_and_drops_orders(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P0：运行中账号切换 → 停止 + P0 风险事件，旧账号持仓的订单不得发出。"""
        # 当前 active=202，且旧账号 101 已无持仓/保护/减仓 PENDING → 不在线。
        _patch_account(monkeypatch, {202})
        status_calls, audit_calls, risk_calls, log_calls = _patch_side_effects(monkeypatch)
        sandbox = FakeSandbox(
            [
                {
                    "type": "orders",
                    "orders": [
                        {
                            "contract": "rb2701",
                            "direction": "LONG",
                            "offset": "OPEN",
                            "quantity": 1,
                        }
                    ],
                }
            ]
        )
        bus = FakeBus()
        with pytest.raises(strategy_core.AccountBindingChanged):
            await strategy_core.StrategySupervisor()._consume_worker(
                sandbox,
                "si-sim",
                bus,
                False,
                owner_id=1,
                runtime_account_id=101,
            )
        assert bus.published == []  # 订单被丢弃，不用新账号发单
        assert status_calls[-1][1] == "STOPPED"
        assert "已不在线" in str(status_calls[-1][2])
        assert any(action == "strategy.account_binding_changed" for action, *_ in audit_calls)
        assert risk_calls
        assert risk_calls[0][0] == strategy_core.ACCOUNT_BINDING_CHANGED_RULE
        assert risk_calls[0][1] == "P0"
        assert risk_calls[0][2] == "si-sim"
        assert risk_calls[0][3]["bound_account_id"] == 101
        assert risk_calls[0][3]["current_account_id"] is None
        assert any("已不在线" in message for _iid, message, _level in log_calls)

    async def test_unchanged_account_uses_startup_binding(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_account(monkeypatch, {101})
        _patch_side_effects(monkeypatch)
        sandbox = FakeSandbox(
            [
                {
                    "type": "orders",
                    "orders": [
                        {
                            "contract": "rb2701",
                            "direction": "LONG",
                            "offset": "OPEN",
                            "quantity": 1,
                        }
                    ],
                }
            ]
        )
        bus = FakeBus()
        await strategy_core.StrategySupervisor()._consume_worker(
            sandbox,
            "si-sim",
            bus,
            False,
            owner_id=1,
            runtime_account_id=101,
        )
        assert len(bus.published) == 1
        assert bus.published[0]["account_id"] == 101

    async def test_idle_account_checks_are_throttled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = _patch_account(monkeypatch, {101})
        _patch_side_effects(monkeypatch)
        sandbox = FakeSandbox([{"type": "heartbeat"}, {"type": "heartbeat"}])
        await strategy_core.StrategySupervisor()._consume_worker(
            sandbox,
            "si-sim",
            FakeBus(),
            False,
            owner_id=1,
            runtime_account_id=101,
        )
        # 首条消息做一次基线校验，5 秒内第二条空转消息不重复查询。
        assert calls == [101]


async def test_worker_observations_are_persisted_as_risk_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F-82 A1-3：沙箱无 DB，缺 final/冲突观测必须由父进程落 risk_events。"""
    _patch_account(monkeypatch, {101})
    _status_calls, _audit_calls, risk_calls, _log_calls = _patch_side_effects(monkeypatch)
    sandbox = FakeSandbox(
        [
            {
                "type": "event",
                "observations": [
                    {
                        "rule": "BAR_SCHEMA_MISSING_FINAL",
                        "severity": "P1",
                        "detail": {"symbol": "rb", "interval_minutes": 15},
                    }
                ],
            }
        ]
    )
    await strategy_core.StrategySupervisor()._consume_worker(
        sandbox,
        "si-sim",
        FakeBus(),
        False,
        owner_id=1,
        runtime_account_id=101,
    )
    assert risk_calls == [
        (
            "BAR_SCHEMA_MISSING_FINAL",
            "P1",
            "si-sim",
            {"symbol": "rb", "interval_minutes": 15},
        )
    ]



async def test_load_runtime_payload_does_not_merge_accounts(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0/W2-02：同一实例 A/B 持仓按 account_id 分离，不合并。"""
    monkeypatch.setattr(strategy_service, "database", db)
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
        monkeypatch.setattr(strategy_service, "database", db)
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
