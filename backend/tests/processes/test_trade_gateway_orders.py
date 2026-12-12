"""trade_gateway 手动/策略报单权限与 outbox 端点用例。

由 ``test_trade_gateway.py`` 按场景拆出；仅移动定义与 import，
测试函数体/断言/parametrize/fixture 语义不变。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.processes import trade_gateway as tg_module
from futures_trading.processes.trade_gateway_support import _ScopedBus
from futures_trading.trading.application.account import service as account_service_module
from futures_trading.trading.application.execution import fill_writer as fill_writer_module
from futures_trading.trading.application.execution.fill_writer import FillWriter
from futures_trading.trading.application.execution.order_outbox_consumer import consume_orders
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.router import manual_order as manual_module
from tests.support.protective import patch_protective_database

from ._outbox_gateway_support import patch_gateway_db, payload_to_command
from ._trade_gateway_core_support import PAYLOAD, FakeBus, FakeExecutor, _offline_gateway, _seed_manual_account
from ._trade_gateway_core_support import _stub_outbox_store as _stub_outbox_store


async def test_manual_protective_fields_survive_outbox_to_fill_writer(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端：手动单 → outbox 协议 → CTP 适配器 → trade.fill → FillWriter → 保护单。"""
    account_id, user = await _seed_manual_account(db)
    monkeypatch.setattr(manual_module, "database", db)
    monkeypatch.setattr(account_service_module, "database", db)

    async def no_lock(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(manual_module, "ensure_no_locked_position", no_lock)
    result = await manual_module.place_manual_order(
        manual_module.ManualOrderIn(
            account_id=account_id,
            contract="rb2701",
            direction="LONG",
            offset="OPEN",
            quantity=2,
            limit_price=Decimal("3067"),
            stop_loss_price=Decimal("2950"),
            take_profit_price=Decimal("3150"),
            trailing_mode="TICKS",
            trail_distance=Decimal("5"),
        ),
        user,
    )
    assert result["queued"] is True
    async with db.session() as session:
        outbox_row = (
            await session.execute(select(models.OrderOutbox).where(models.OrderOutbox.account_id == account_id))
        ).scalar_one()
    assert outbox_row.status == "PENDING"
    assert outbox_row.outbox_id == result["outbox_ids"][0]
    command = payload_to_command(outbox_row.payload)
    assert command.stop_loss_price == Decimal("2950")
    assert command.take_profit_price == Decimal("3150")
    assert command.trailing_mode == "TICKS"
    assert command.trail_distance == Decimal("5")

    fill_bus = FakeBus()
    gateway = _offline_gateway(_ScopedBus(fill_bus, account_id), monkeypatch)
    order = gateway.submit(command)
    assert gateway._protective[order.order_id]["stop_loss_price"] == Decimal("2950")

    order_ref = gateway._order_refs[order.order_id]
    await gateway._on_trade(
        {
            "OrderRef": order_ref,
            "InstrumentID": "rb2701",
            "Volume": "2",
            "Price": "3067",
            "TradeID": "P0-1-T1",
            "TradeDate": "20261104",
            "TradeTime": "10:00:00",
            "Direction": "0",
            "OffsetFlag": "0",
        }
    )
    fills = [payload for channel, payload in fill_bus.published if channel == "trade.fill"]
    assert len(fills) == 1
    assert fills[0]["account_id"] == account_id
    assert fills[0]["stop_loss_price"] == "2950"
    assert fills[0]["take_profit_price"] == "3150"

    monkeypatch.setattr(fill_writer_module, "database", db)
    patch_protective_database(monkeypatch, db)
    assert await FillWriter().persist(fills[0]) is True

    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(models.ProtectiveOrder).where(models.ProtectiveOrder.account_id == account_id)
                )
            )
            .scalars()
            .all()
        )
    assert {row.kind for row in rows} == {"STOP_LOSS", "TAKE_PROFIT"}
    assert {row.trigger_price for row in rows} == {Decimal("2950"), Decimal("3150")}
    assert {row.status for row in rows} == {"ARMED"}
    assert {row.parent_order_id for row in rows} == {order.order_id}


class TestOrderPermission:
    """F-87：出口报单前的 owner 权限校验（INV-87-3/7）。"""

    async def _seed_user(
        self,
        db: Database,
        *,
        username: str,
        status: str = "active",
        live_enabled: bool = True,
    ) -> int:
        async with db.session() as session:
            user = models.WebUser(
                username=username,
                password_hash="x",
                role="user",
                status=status,
                live_enabled=live_enabled,
            )
            session.add(user)
            await session.flush()
            return user.id

    async def _seed_instance(
        self,
        db: Database,
        *,
        instance_id: str,
        owner_id: int | None,
        account_id: int | None = None,
        environment: str | None = None,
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
                    status="RUNNING",
                    subscriptions=[{"symbol": "rb", "interval": "15m"}],
                    state={},
                    capital_slice=Decimal("1000000"),
                    slice_peak=Decimal("1000000"),
                    daily_pnl=Decimal("0"),
                )
            )

    async def _seed_account(
        self,
        db: Database,
        *,
        account_id: int,
        owner_id: int,
        environment: str = "UNKNOWN",
        broker_id: str = "9999",
    ) -> None:
        async with db.session() as session:
            session.add(
                models.TradeAccount(
                    id=account_id,
                    owner_id=owner_id,
                    name=f"acct-{account_id}",
                    broker_id=broker_id,
                    environment=environment,
                    user_id=f"ctp-{account_id}",
                    encrypted_password="x",
                    md_front="tcp://md",
                    trade_front="tcp://td",
                )
            )

    async def test_disabled_owner_order_is_rejected_with_risk_event(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="disabled", status="disabled")
        await self._seed_instance(db, instance_id="i1", owner_id=owner_id)

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
        logger = __import__("logging").getLogger("test")
        await consume_orders(executor, bus, logger, permission_check=tg_module._order_permission_denied)

        assert executor.calls == []  # 不下柜台
        channel, payload = bus.published[0]
        assert channel == "trade.order.status"
        assert payload["status"] == "ERROR"
        assert "权限已撤销" in str(payload["msg"])
        async with db.session() as session:
            risks = (
                (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "PERMISSION_REVOKED")))
                .scalars()
                .all()
            )
        assert len(risks) == 1
        assert risks[0].severity == RiskSeverity.CRITICAL
        assert risks[0].instance_id == "i1"

    async def test_active_sim_owner_is_allowed(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="sim-owner", live_enabled=False)
        await self._seed_account(db, account_id=9301, owner_id=owner_id, environment="SIM")
        await self._seed_instance(
            db,
            instance_id="i1",
            owner_id=owner_id,
            account_id=9301,
            environment="SIM",
        )

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9301})])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert len(executor.calls) == 1
        assert bus.published[0][1]["status"] == "FILLED"

    async def test_live_owner_without_live_enabled_is_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="live-owner", live_enabled=False)
        await self._seed_account(db, account_id=9302, owner_id=owner_id, environment="LIVE")
        await self._seed_instance(
            db,
            instance_id="i1",
            owner_id=owner_id,
            account_id=9302,
            environment="LIVE",
        )

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9302})])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        assert "实盘权限已关闭" in str(bus.published[0][1]["msg"])

    async def test_strategy_order_without_account_id_is_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """INV-16-7：策略单 account_id 为空一律拒绝（不按绑定账号兜底）。"""
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="no-account", live_enabled=True)
        await self._seed_account(db, account_id=9303, owner_id=owner_id, environment="SIM")
        await self._seed_instance(db, instance_id="i1", owner_id=owner_id, account_id=9303, environment="SIM")
        # 无 account_id 的指令连 outbox 信封都无法通过（producer 不允许
        # 产生），因此直接验证权限层 INV-16-7 仍 fail-closed。
        denial = await tg_module._order_permission_denied(payload_to_command({**PAYLOAD, "account_id": None}))
        assert denial is not None
        assert denial.reason_code == "PERMISSION_ACCOUNT_MISSING"
        assert "缺少交易账号" in denial.reason

    async def test_strategy_order_account_must_match_instance_binding(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """订单账号 ≠ 实例绑定账号 → 拒绝、无占位、risk 事件。"""
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="mismatch", live_enabled=True)
        await self._seed_account(db, account_id=9304, owner_id=owner_id, environment="SIM")
        await self._seed_account(db, account_id=9305, owner_id=owner_id, environment="SIM")
        await self._seed_instance(db, instance_id="i1", owner_id=owner_id, account_id=9304, environment="SIM")
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9305})])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )
        assert executor.calls == []
        assert "绑定账号不一致" in str(bus.published[0][1]["msg"])
        async with db.session() as session:
            risk = (
                (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "PERMISSION_REVOKED")))
                .scalars()
                .one()
            )
        assert risk.detail["reason_code"] == "PERMISSION_ACCOUNT_BINDING_MISMATCH"
        assert risk.detail["instance_bound_account_id"] == 9304
        assert risk.detail["account_id"] == 9305

    async def test_strategy_instance_without_binding_is_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="unbound", live_enabled=True)
        await self._seed_instance(db, instance_id="i1", owner_id=owner_id)
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9306})])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )
        assert executor.calls == []
        assert "缺少启动绑定" in str(bus.published[0][1]["msg"])

    async def test_strategy_bound_account_owner_mismatch_is_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="bind-owner", live_enabled=True)
        other_id = await self._seed_user(db, username="other-owner", live_enabled=True)
        await self._seed_account(db, account_id=9307, owner_id=other_id, environment="SIM")
        await self._seed_instance(db, instance_id="i1", owner_id=owner_id, account_id=9307, environment="SIM")
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9307})])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )
        assert executor.calls == []
        assert "不属于实例归属用户" in str(bus.published[0][1]["msg"])

    async def test_strategy_live_bound_with_live_enabled_is_allowed(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="live-ok", live_enabled=True)
        await self._seed_account(db, account_id=9308, owner_id=owner_id, environment="LIVE")
        await self._seed_instance(db, instance_id="i1", owner_id=owner_id, account_id=9308, environment="LIVE")
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 9308})])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )
        assert len(executor.calls) == 1

    async def test_manual_order_checks_account_owner(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="manual-owner")
        await self._seed_account(db, account_id=901, owner_id=owner_id)
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 901}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )
        assert len(executor.calls) == 1

        async with db.session() as session:
            user = await session.get(models.WebUser, owner_id)
            assert user is not None
            user.status = "disabled"
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )
        assert executor.calls == []
        assert "权限已撤销" in str(bus.published[0][1]["msg"])

    async def test_manual_sim_account_without_live_enabled_is_allowed(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-87-12 / INV-87-9：显式 SIM 不要求 live_enabled。"""
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="sim-manual", live_enabled=False)
        await self._seed_account(db, account_id=911, owner_id=owner_id, environment="SIM")
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 911}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert len(executor.calls) == 1
        assert bus.published[0][1]["status"] == "FILLED"
        async with db.session() as session:
            risks = (await session.execute(select(models.RiskEvent))).scalars().all()
        assert risks == []

    async def test_manual_live_account_without_live_enabled_is_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-87-13 / INV-87-10：LIVE 必须 live_enabled，拒绝证据完整。"""
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="live-manual", live_enabled=False)
        await self._seed_account(db, account_id=912, owner_id=owner_id, environment="LIVE")
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 912}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        assert "实盘权限已关闭" in str(bus.published[0][1]["msg"])
        async with db.session() as session:
            risk = (
                (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "PERMISSION_REVOKED")))
                .scalars()
                .one()
            )
            audit = (
                (
                    await session.execute(
                        select(models.AuditLog).where(models.AuditLog.action == "trade.order.permission_revoked")
                    )
                )
                .scalars()
                .one()
            )
        detail = risk.detail
        assert detail["order_kind"] == "MANUAL"
        assert detail["owner_id"] == owner_id
        assert detail["reason_code"] == "PERMISSION_LIVE_DISABLED"
        assert detail["account_environment"] == "LIVE"
        assert detail["effective_environment"] == "LIVE"
        assert detail["broker_id"] == "9999"
        assert detail["environment_warning"] is None
        assert detail["live_enabled"] is False
        assert audit.detail["reason_code"] == "PERMISSION_LIVE_DISABLED"

    async def test_manual_live_account_with_live_enabled_is_allowed(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-87-14：LIVE + live_enabled=true 放行。"""
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="live-ok", live_enabled=True)
        await self._seed_account(db, account_id=913, owner_id=owner_id, environment="LIVE")
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 913}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert len(executor.calls) == 1
        async with db.session() as session:
            risks = (await session.execute(select(models.RiskEvent))).scalars().all()
        assert risks == []

    @pytest.mark.parametrize("environment", ["SIM", "LIVE"])
    async def test_manual_disabled_owner_is_rejected_for_all_environments(
        self,
        db: Database,
        monkeypatch: pytest.MonkeyPatch,
        environment: str,
    ) -> None:
        """A1-87-15 / INV-87-8：用户禁用时任意账号环境全拒。"""
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username=f"disabled-{environment}", status="disabled", live_enabled=True)
        await self._seed_account(db, account_id=914, owner_id=owner_id, environment=environment)
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 914}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        assert "用户已被管理员禁用" in str(bus.published[0][1]["msg"])
        async with db.session() as session:
            risks = (
                (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "PERMISSION_REVOKED")))
                .scalars()
                .all()
            )
        assert len(risks) == 1
        assert risks[0].detail["reason_code"] == "PERMISSION_USER_DISABLED"

    async def test_manual_unknown_environment_without_live_enabled_is_rejected(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-87-16 / INV-87-11：UNKNOWN 按 LIVE 处理，缺授权即拒。"""
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="unknown-manual", live_enabled=False)
        await self._seed_account(db, account_id=915, owner_id=owner_id, environment="UNKNOWN")
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 915}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        assert "账号环境未知" in str(bus.published[0][1]["msg"])
        async with db.session() as session:
            risk = (
                (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "PERMISSION_REVOKED")))
                .scalars()
                .one()
            )
        assert risk.detail["reason_code"] == "PERMISSION_ACCOUNT_ENV_UNKNOWN"
        assert risk.detail["owner_id"] == owner_id
        assert risk.detail["account_environment"] == "UNKNOWN"
        assert risk.detail["effective_environment"] == "LIVE"

    async def test_manual_unknown_environment_with_live_enabled_is_allowed(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-87-16：UNKNOWN 按 LIVE 处理，live_enabled=true 仍放行。"""
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="unknown-ok", live_enabled=True)
        await self._seed_account(db, account_id=916, owner_id=owner_id, environment="UNKNOWN")
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 916}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert len(executor.calls) == 1

    async def test_manual_sim_with_broker_warning_stays_sim(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-87-25 / INV-87-18：broker 不在提示集合只警告，不降级为 LIVE。"""
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="sim-warn", live_enabled=False)
        await self._seed_account(
            db,
            account_id=917,
            owner_id=owner_id,
            environment="SIM",
            broker_id="8888",
        )
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 917}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert len(executor.calls) == 1
        async with db.session() as session:
            risks = (await session.execute(select(models.RiskEvent))).scalars().all()
        assert risks == []

    async def test_manual_missing_account_is_rejected(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        """A1-87-17：手动单账号不存在必须拒绝，不得放行。"""
        patch_gateway_db(monkeypatch, db)
        await self._seed_user(db, username="missing-account", live_enabled=True)
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 99999}

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        assert "缺少有效归属用户" in str(bus.published[0][1]["msg"])

    async def test_permission_denial_does_not_reserve_idempotency(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A1-87-20 / INV-87-16：权限拒绝先于幂等占位，不占用 key。"""
        patch_gateway_db(monkeypatch, db)
        owner_id = await self._seed_user(db, username="live-denied", live_enabled=False)
        await self._seed_account(db, account_id=918, owner_id=owner_id, environment="LIVE")
        manual_payload = {**PAYLOAD, "instance_id": "manual", "account_id": 918}
        reserved: list[OrderCommand] = []

        async def reserve(command: OrderCommand) -> bool:
            reserved.append(command)
            return True

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", manual_payload)])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
            reserve=reserve,
        )

        assert reserved == []
        assert executor.calls == []

    async def test_owner_missing_is_rejected(self, db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
        patch_gateway_db(monkeypatch, db)
        await self._seed_instance(db, instance_id="i1", owner_id=None)

        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        assert "缺少有效归属用户" in str(bus.published[0][1]["msg"])

    async def test_permission_check_db_unavailable_fails_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _BrokenDatabase:
            def session(self):
                raise RuntimeError("db down")

        patch_gateway_db(monkeypatch, _BrokenDatabase())
        executor = FakeExecutor()
        bus = FakeBus([("trade.order", {**PAYLOAD, "account_id": 1})])
        await consume_orders(
            executor,
            bus,
            __import__("logging").getLogger("test"),
            permission_check=tg_module._order_permission_denied,
        )

        assert executor.calls == []
        # 权限校验 DB 不可用属基础设施暂态，保持 PUBLISHED 等重发，
        # 不写终态、不发执行回执（不再直发 ERROR）。
        assert bus.published == []
