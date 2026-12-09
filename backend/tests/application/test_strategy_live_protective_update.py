"""R-08 保护单更新运行时测试（G-01-E3 从 ``test_strategy_live_runtime`` 迁出）。

仅迁移测试文件位置，用例与断言不变；复用原测试模块的 bar/plan/CODE 辅助与
``TestCodeReplay.CODE``。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from futures_trading.common.market_data_dto import Bar
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.common.security import hash_password
from futures_trading.platform.sandbox_protocol import bar_to_payload
from futures_trading.processes.live_sandbox_worker import LiveCodeWorker
from futures_trading.trading.application.strategy.live import (
    strategy_live_code_protective as strategy_live_code_protective,
)
from futures_trading.trading.application.strategy.live import (
    strategy_live_runtime_helpers as strategy_live_runtime_helpers,
)
from futures_trading.trading.application.strategy.live.strategy_live_runtime import (
    CodeLiveRuntime,
    create_live_runtime,
    load_live_spec,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    ProtectiveOrder,
    RiskEvent,
    Strategy,
    StrategyInstance,
    StrategyVersion,
    Trade,
    TradeAccount,
    WebUser,
)
from futures_trading.trading.router import protective_orders as protective_router
from tests.application.test_strategy_live_runtime import (
    BASE,
    TestCodeReplay,
    _bar,
    _exec_bars,
    _plan,
)


class TestProtectiveUpdateRuntime:
    """R-08：父进程解析/执行 PROTECTIVE_UPDATE，失败写事件但不中断整根 bar。"""

    CODE = (
        "from futures_trading.strategy_sdk import Strategy\n"
        "\n"
        "class S(Strategy):\n"
        "    def on_bar(self, ctx, bar):\n"
        "        ctx.update_protective(\n"
        "            bar.symbol, 'STOP_LOSS', trigger_price=3490, quantity=1\n"
        "        )\n"
    )

    @staticmethod
    def _protective_runtime(
        account_id: int | None = 7, *, source_code: str | None = None
    ) -> CodeLiveRuntime:
        signal = _bar("rb", 15, BASE, "3500")
        spec = load_live_spec(
            instance_id="si-protective",
            kind="CODE",
            plan=_plan(source="custom_code"),
            source_code=source_code or TestCodeReplay.CODE,
            code_entrypoints={"s1": "S"},
            account_id=account_id,
            initial_capital=Decimal("1000000"),
            risk_per_trade_pct=Decimal("0.01"),
        )
        runtime = create_live_runtime(
            spec,
            bars={
                ("rb", "15m"): [signal],
                ("rb", "1m"): _exec_bars(count=30),
            },
        )
        assert isinstance(runtime, CodeLiveRuntime)
        return runtime

    @staticmethod
    def _seed_ownership(runtime: CodeLiveRuntime) -> Bar:
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        pending = runtime.pending_intents[0]
        runtime.apply_fill(pending.intent_key, ts=BASE + timedelta(minutes=16))
        assert runtime.ownership_view["rb"].contract == "rb2510"
        return signal

    def test_signal_request_parses_update_and_marks_invalid(self) -> None:
        request = strategy_live_runtime_helpers._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "stop_loss",
                "trigger_price": "3490",
                "quantity": 2,
                "reason": "tighten",
            }
        )
        assert request.error is None
        assert request.symbol == "rb"
        assert request.kind == "STOP_LOSS"
        assert request.trigger_price == Decimal("3490")
        assert request.quantity == Decimal("2")

        missing = strategy_live_runtime_helpers._signal_request(
            {"action": "PROTECTIVE_UPDATE", "symbol": "rb", "kind": "STOP_LOSS"}
        )
        assert missing.error and "至少需要" in missing.error
        bad_kind = strategy_live_runtime_helpers._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "BREAKEVEN",
                "trigger_price": "3490",
            }
        )
        assert bad_kind.error and "kind" in bad_kind.error
        bad_qty = strategy_live_runtime_helpers._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "STOP_LOSS",
                "quantity": "0.5",
            }
        )
        assert bad_qty.error and "quantity" in bad_qty.error

    def test_sync_replay_rejects_protective_update_explicitly(self) -> None:
        runtime = self._protective_runtime(source_code=self.CODE)
        signal = _bar("rb", 15, BASE, "3500")
        runtime.register_bar(signal)
        runtime.on_signal_bar(signal, "s1")
        rejected = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("action") == "PROTECTIVE_UPDATE"
        ]
        assert rejected
        assert (
            rejected[-1].payload.get("error_code")
            == "PROTECTIVE_UPDATE_UNAVAILABLE"
        )

    @pytest.mark.asyncio
    async def test_update_uses_frozen_instance_and_account(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = self._protective_runtime()
        signal = self._seed_ownership(runtime)
        calls: list[dict[str, Any]] = []

        async def fake_update(**kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            return {"changed": True}

        async def fake_record(**kwargs: Any) -> None:
            calls.append({"rejected": kwargs})

        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "update_strategy_protective_order",
            fake_update,
        )
        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        request = strategy_live_runtime_helpers._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "STOP_LOSS",
                "trigger_price": "3490",
                "quantity": 1,
                "reason": "tighten",
            }
        )
        await runtime._handle_protective_updates(
            [request], "rb", "s1", signal, BASE + timedelta(minutes=15)
        )
        assert calls == [
            {
                "instance_id": runtime.spec.instance_id,
                "account_id": runtime.spec.account_id,
                "contract": "rb2510",
                "symbol": "rb",
                "kind": "STOP_LOSS",
                "trigger_price": Decimal("3490"),
                "quantity": Decimal("1"),
                "reason": "tighten",
            }
        ]
        assert not any(
            event.event_type == "INTENT_REJECTED" for event in runtime.events
        )

    @pytest.mark.asyncio
    async def test_failure_writes_event_and_risk_with_p1(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = self._protective_runtime()
        signal = self._seed_ownership(runtime)
        rejected: list[dict[str, Any]] = []

        async def fake_update(**kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
            raise strategy_live_code_protective.protective_service.ProtectiveError(
                404,
                "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND",
                "未找到本实例可更新的 ARMED 保护单",
            )

        async def fake_record(**kwargs: Any) -> None:
            rejected.append(kwargs)

        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "update_strategy_protective_order",
            fake_update,
        )
        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        # 同一根 bar 的后续 CANCEL 动作仍会被处理（失败不抛异常）。
        await runtime._apply_worker_result(
            "s1",
            "rb",
            signal,
            BASE + timedelta(minutes=15),
            {
                "actions": [
                    {
                        "action": "PROTECTIVE_UPDATE",
                        "symbol": "rb",
                        "kind": "STOP_LOSS",
                        "trigger_price": "3490",
                    },
                    {
                        "action": "CANCEL",
                        "symbol": "rb",
                        "intent_id": None,
                    },
                ]
            },
        )
        events = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("action") == "PROTECTIVE_UPDATE"
        ]
        assert events
        assert (
            events[-1].payload.get("error_code")
            == "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND"
        )
        assert rejected and rejected[0]["severity"] == RiskSeverity.HIGH
        assert rejected[0]["reason_code"] == "PROTECTIVE_STRATEGY_UPDATE_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_identity_mismatch_is_p0(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = self._protective_runtime()
        signal = self._seed_ownership(runtime)
        rejected: list[dict[str, Any]] = []

        async def fake_update(**kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
            raise strategy_live_code_protective.protective_service.ProtectiveError(
                409,
                strategy_live_code_protective.protective_service.PROTECTIVE_STRATEGY_IDENTITY_MISMATCH,
                "保护单归属与策略实例不一致，拒绝更新",
                protective_id="po-other",
            )

        async def fake_record(**kwargs: Any) -> None:
            rejected.append(kwargs)

        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "update_strategy_protective_order",
            fake_update,
        )
        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        request = strategy_live_runtime_helpers._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "STOP_LOSS",
                "trigger_price": "3490",
            }
        )
        await runtime._handle_protective_updates(
            [request], "rb", "s1", signal, BASE + timedelta(minutes=15)
        )
        assert rejected and rejected[0]["severity"] == RiskSeverity.CRITICAL
        assert rejected[0]["protective_id"] == "po-other"

    @pytest.mark.asyncio
    async def test_missing_account_rejects_without_service_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = self._protective_runtime(account_id=None)
        signal = _bar("rb", 15, BASE, "3500")
        rejected: list[dict[str, Any]] = []

        async def forbidden(**kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
            raise AssertionError("无账号/归属时不得调用保护单服务")

        async def fake_record(**kwargs: Any) -> None:
            rejected.append(kwargs)

        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "update_strategy_protective_order",
            forbidden,
        )
        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        request = strategy_live_runtime_helpers._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "rb",
                "kind": "STOP_LOSS",
                "trigger_price": "3490",
            }
        )
        await runtime._handle_protective_updates(
            [request], "rb", "s1", signal, BASE + timedelta(minutes=15)
        )
        assert rejected and rejected[0]["reason_code"] == (
            "PROTECTIVE_STRATEGY_UPDATE_NO_ACCOUNT"
        )

    @pytest.mark.asyncio
    async def test_symbol_mismatch_is_rejected_without_service_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P2：请求品种与当前 bar 品种不一致时拒绝，不更新当前品种。"""
        runtime = self._protective_runtime()
        signal = self._seed_ownership(runtime)
        rejected: list[dict[str, Any]] = []

        async def forbidden(**kwargs: Any) -> dict[str, Any]:  # noqa: ARG001
            raise AssertionError("品种不一致时不得调用保护单服务")

        async def fake_record(**kwargs: Any) -> None:
            rejected.append(kwargs)

        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "update_strategy_protective_order",
            forbidden,
        )
        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        request = strategy_live_runtime_helpers._signal_request(
            {
                "action": "PROTECTIVE_UPDATE",
                "symbol": "hc",
                "kind": "STOP_LOSS",
                "trigger_price": "3490",
            }
        )
        await runtime._handle_protective_updates(
            [request], "rb", "s1", signal, BASE + timedelta(minutes=15)
        )
        assert rejected and rejected[0]["reason_code"] == (
            "PROTECTIVE_SYMBOL_MISMATCH"
        )
        assert rejected[0]["symbol"] == "hc"
        events = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("action") == "PROTECTIVE_UPDATE"
        ]
        assert events
        assert events[-1].payload.get("error_code") == "PROTECTIVE_SYMBOL_MISMATCH"

    @pytest.mark.asyncio
    async def test_invalid_update_in_same_bar_keeps_valid_actions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """P1：同 bar 的合法 OPEN 保留，只有带 error 的 update 被拒绝。"""
        runtime = self._protective_runtime()
        signal = self._seed_ownership(runtime)
        rejected: list[dict[str, Any]] = []
        handled: list[strategy_live_runtime_helpers._SignalRequest] = []

        async def fake_record(**kwargs: Any) -> None:
            rejected.append(kwargs)

        def fake_handle(
            requests: list[strategy_live_runtime_helpers._SignalRequest],
            *args: Any,  # noqa: ARG001 - 只需截获请求，其余参数不参与
        ) -> None:
            handled.extend(requests)

        monkeypatch.setattr(
            strategy_live_code_protective.protective_service,
            "record_strategy_protective_update_rejection",
            fake_record,
        )
        monkeypatch.setattr(runtime, "_handle_requests", fake_handle)
        await runtime._apply_worker_result(
            "s1",
            "rb",
            signal,
            BASE + timedelta(minutes=15),
            {
                "actions": [
                    {
                        "action": "OPEN",
                        "symbol": "rb",
                        "direction": "LONG",
                        "lots": 1,
                        "stop_loss": None,
                        "take_profit": None,
                        "intent_id": None,
                        "kind": None,
                        "trigger_price": None,
                        "quantity": None,
                        "error": None,
                    },
                    {
                        "action": "PROTECTIVE_UPDATE",
                        "symbol": "rb",
                        "kind": "STOP_LOSS",
                        "trigger_price": None,
                        "quantity": None,
                        "error": "quantity 必须为正整数",
                    },
                ]
            },
        )
        assert [request.action for request in handled] == ["OPEN"]
        assert rejected and rejected[0]["reason_code"] == (
            "PROTECTIVE_UPDATE_INVALID"
        )
        events = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("action") == "PROTECTIVE_UPDATE"
        ]
        assert events
        assert events[-1].payload.get("error_code") == "PROTECTIVE_UPDATE_INVALID"

    @pytest.mark.asyncio
    async def test_worker_update_persists_real_pg_and_manual_patch_is_409(
        self, db: Database, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PASS(SIM)：on_bar→worker→父进程→真实 PG 更新自身 ARMED 单。

        覆盖边界：
        - ``LiveCodeWorker`` 在测试进程内真实执行 ``ctx.update_protective``（非 bwrap）；
          产出 actions 后走生产父进程 ``_apply_worker_result`` → ``_signal_request``
          → ``_handle_protective_updates`` → 真实 ``risk_protection.order_service``；
        - 真实 PG 建 owner/account/instance/version/父单/成交/ARMED 保护单；
        - 唯一 mock 是 ``_broker_position_snapshot``（柜台 CTP 快照外部依赖），
          与现有保护单测试同口径，服务/审计/状态机全部真实执行；
        - 断言价格+数量落库、``protective.update`` 审计、同值 ``changed=false``、
          人工 PATCH 仍 409 ``PROTECTIVE_STRATEGY_MANAGED``、无 RiskEvent/拒绝事件。
        """
        instance_id = "si-protective"
        protective_id = "po-b4-strategy"
        code = (
            "from futures_trading.strategy_sdk import Strategy\n"
            "\n"
            "class S(Strategy):\n"
            "    def on_bar(self, ctx, bar):\n"
            "        ctx.update_protective(\n"
            "            bar.symbol, 'STOP_LOSS', trigger_price=3490, quantity=2,\n"
            "            reason='tighten',\n"
            "        )\n"
        )

        async with db.session() as session:
            owner = WebUser(
                username="b4-protective-owner",
                password_hash=hash_password("password8"),
                role="user",
            )
            session.add(owner)
            await session.flush()
            account = TradeAccount(
                owner_id=owner.id,
                name="B4-PROTECTIVE",
                broker_id="9999",
                user_id="b4-protective",
                encrypted_password="x",
                app_id="",
                encrypted_auth_code="",
                md_front="tcp://b4",
                trade_front="tcp://b4",
            )
            session.add(account)
            await session.flush()
            strategy = Strategy(
                strategy_id="stg-b4-protective",
                name="stg-b4-protective",
                owner_id=owner.id,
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
                kind="CODE",
            )
            session.add(version)
            await session.flush()
            instance = StrategyInstance(
                instance_id=instance_id,
                owner_id=owner.id,
                strategy_pk=strategy.id,
                strategy_version_pk=version.id,
                param_version=1,
                mode="SIM",
                account_id=account.id,
                execution_environment="SIM",
                status="RUNNING",
                subscriptions=[{"symbol": "rb", "interval": "15m"}],
                state={},
                capital_slice=Decimal("1000000"),
                slice_peak=Decimal("1000000"),
                runtime_kind="CODE",
            )
            session.add(instance)
            await session.flush()
            parent = Order(
                order_id="b4-protective-parent",
                idempotency_key="b4-protective-parent",
                account_id=account.id,
                instance_id=instance_id,
                contract="rb2510",
                symbol="rb",
                direction="LONG",
                offset="OPEN",
                quantity=Decimal("2"),
                price_type="LIMIT",
                limit_price=Decimal("3500"),
                status="FILLED",
                filled_quantity=Decimal("2"),
            )
            session.add(parent)
            await session.flush()
            session.add(
                Trade(
                    order_pk=parent.id,
                    account_id=account.id,
                    quantity=Decimal("2"),
                    price=Decimal("3500"),
                    trade_id="B4-PROTECTIVE-T1",
                    ts=datetime(2026, 1, 5, 9, 0, tzinfo=UTC),
                )
            )
            await session.flush()
            protective = ProtectiveOrder(
                protective_id=protective_id,
                owner_id=owner.id,
                account_id=account.id,
                instance_id=instance_id,
                parent_order_id="b4-protective-parent",
                contract="rb2510",
                symbol="rb",
                position_direction="LONG",
                kind="STOP_LOSS",
                trigger_price=Decimal("3480"),
                trigger_when="LTE",
                quantity=Decimal("1"),
                trailing_mode="NONE",
                status="ARMED",
                created_by="system",
            )
            session.add(protective)
            await session.flush()
            account_id = int(account.id)
            protective_pk = int(protective.id)
        # 真实 service 指向测试库；柜台持仓快照是唯一外部依赖替身（无 CTP）。
        from futures_trading.trading.application.risk_protection import query as protective_query
        from tests.support.protective import patch_protective_database
        patch_protective_database(monkeypatch, db)
        async def _snapshot(
            _account_id: int,
        ) -> tuple[list[dict[str, Any]], str, str]:
            return [
                {"InstrumentID": "rb2510", "PosiDirection": "2", "Position": "2"}
            ], strategy_live_code_protective.protective_service.SNAPSHOT_OK, ""

        monkeypatch.setattr(
            protective_query,
            "_broker_position_snapshot",
            _snapshot,
        )

        runtime = self._protective_runtime(account_id=account_id)
        signal = self._seed_ownership(runtime)
        assert runtime.ownership_view["rb"].contract == "rb2510"

        # 真实执行策略 on_bar（进程内 worker，非 bwrap），产出 PROTECTIVE_UPDATE。
        worker = LiveCodeWorker(
            {
                "instance_id": instance_id,
                "code": code,
                "entrypoints": {"s1": "S"},
                "params": {},
                "state": {},
                "symbols": ["rb"],
                "evaluation_timeframes": ["15m"],
                "history": [],
            }
        )
        result = worker.handle_bar(
            {
                "type": "bar",
                "rule_id": "s1",
                "symbol": "rb",
                "bar": bar_to_payload(signal),
                "context": {"positions": [], "orders": [], "state": {}},
            }
        )
        assert result["error"] is None
        actions = result.get("actions")
        assert isinstance(actions, list) and actions
        first_action = actions[0]
        assert isinstance(first_action, dict)
        assert first_action["action"] == "PROTECTIVE_UPDATE"
        assert first_action["quantity"] == 2

        close_ts = BASE + timedelta(minutes=15)
        await runtime._apply_worker_result("s1", "rb", signal, close_ts, result)

        async with db.session() as session:
            row = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.protective_id == protective_id
                    )
                )
            ).scalar_one()
            assert row.trigger_price == Decimal("3490")
            assert row.quantity == Decimal("2")
            assert row.status == "ARMED"
            audits = list(
                (
                    await session.execute(
                        select(AuditLog)
                        .where(AuditLog.action == "protective.update")
                        .order_by(AuditLog.id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(audits) == 1
            detail = audits[0].detail
            assert audits[0].actor == instance_id
            assert detail["source"] == "strategy"
            assert detail["strategy_instance_id"] == instance_id
            assert detail["protective_id"] == protective_id
            assert Decimal(detail["before_trigger_price"]) == Decimal("3480")
            assert Decimal(detail["after_trigger_price"]) == Decimal("3490")
            assert Decimal(detail["before_quantity"]) == Decimal("1")
            assert Decimal(detail["after_quantity"]) == Decimal("2")
            assert detail["changed"] is True

        # 同值二次更新：成功写审计但 changed=false，不产生副作用。
        result_same = worker.handle_bar(
            {
                "type": "bar",
                "rule_id": "s1",
                "symbol": "rb",
                "bar": bar_to_payload(signal),
                "context": {"positions": [], "orders": [], "state": {}},
            }
        )
        await runtime._apply_worker_result("s1", "rb", signal, close_ts, result_same)

        async with db.session() as session:
            row = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.protective_id == protective_id
                    )
                )
            ).scalar_one()
            assert row.trigger_price == Decimal("3490")
            assert row.quantity == Decimal("2")
            audits = list(
                (
                    await session.execute(
                        select(AuditLog)
                        .where(AuditLog.action == "protective.update")
                        .order_by(AuditLog.id)
                    )
                )
                .scalars()
                .all()
            )
            assert len(audits) == 2
            assert audits[1].detail["changed"] is False

        # 人工 API 对策略维护单仍 409，且不改 DB。
        with pytest.raises(HTTPException) as exc:
            await protective_router.patch(
                protective_pk,
                protective_router.ProtectivePatch(trigger_price=Decimal("3470")),
                owner,
            )
        assert exc.value.status_code == 409
        detail = exc.value.detail
        assert isinstance(detail, dict)
        assert detail["code"] == "PROTECTIVE_STRATEGY_MANAGED"
        async with db.session() as session:
            row = (
                await session.execute(
                    select(ProtectiveOrder).where(
                        ProtectiveOrder.protective_id == protective_id
                    )
                )
            ).scalar_one()
            assert row.trigger_price == Decimal("3490")
            assert row.quantity == Decimal("2")
            risk_events = list(
                (await session.execute(select(RiskEvent))).scalars().all()
            )
            assert risk_events == []

        rejected = [
            event
            for event in runtime.events
            if event.event_type == "INTENT_REJECTED"
            and event.payload.get("action") == "PROTECTIVE_UPDATE"
        ]
        assert rejected == []
