"""trade_gateway 换月循环装配：账号门控与账号隔离。

不启动真实进程/CTP：直接调用 ``_roll_once``/``_account_profiles``，
sessions/router 用最小替身；计划与账号用真实 PG。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from futures_trading.common.types import Price, Quantity
from futures_trading.processes import trade_gateway as gateway_module
from futures_trading.processes.trade_gateway import TradeGateway
from futures_trading.trading.application import roll as roll_module
from futures_trading.trading.application.execution import (
    ExecutionResult,
    order_projection,
    outbox_consumer_support,
)
from futures_trading.trading.application.risk_protection import MarginDenial
from futures_trading.trading.application.roll import executor
from futures_trading.trading.infrastructure.market_data.quote_reader import (
    QuoteQuality,
    QuoteSnapshot,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    ProtectiveOrder,
    RollLeg,
    RollPlan,
)
from tests.support import roll as support
from tests.support.protective import patch_protective_database

pytestmark = pytest.mark.asyncio

LOCAL_TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 20, 9, 31, tzinfo=LOCAL_TZ)


class SessionStub:
    def __init__(
        self,
        account_id: int,
        *,
        active: bool = True,
        retained: bool = False,
        reconciled: bool = True,
        resync_complete: bool = True,
    ) -> None:
        self.account_id = account_id
        self.active = active
        self.retained = retained
        self.reconciled = reconciled
        self.resync_complete = resync_complete


class BusStub:
    def __init__(self) -> None:
        self.messages: list[tuple[str, dict[str, Any]]] = []

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.messages.append((channel, payload))


class RouterStub:
    def __init__(self, *, error: Exception | None = None, submitted: bool = False) -> None:
        self.commands: list[Any] = []
        self.calls = 0
        self.error = error
        self.submitted = submitted

    async def execute(self, command: Any) -> ExecutionResult:
        self.calls += 1
        self.commands.append(command)
        if self.error is not None:
            raise self.error
        return ExecutionResult(
            requested=command.quantity,
            filled=Quantity(Decimal(command.quantity)),
            remaining=Quantity(Decimal("0")),
            attempts=1,
            avg_price=Price(Decimal("3100")),
            completed=True,
        )

    def has_submitted(self, _command: Any) -> bool:
        return self.submitted


@pytest.fixture
async def gw_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> Database:
    monkeypatch.setattr(executor, "database", db)
    monkeypatch.setattr(gateway_module, "database", db)
    patch_protective_database(monkeypatch, db)
    monkeypatch.setattr(order_projection, "database", db)
    monkeypatch.setattr(outbox_consumer_support, "database", db)
    # 固定"当前处于执行窗口内"，避免测试真实时钟决定门控（窗口外用例单独覆盖）。
    monkeypatch.setattr(executor, "_default_in_window", lambda *_: True)

    async def _fake_snapshot(_self: Any, _plan: Any) -> Any:
        return support.build_snapshot()

    monkeypatch.setattr(executor.RollExecutor, "_snapshot", _fake_snapshot)
    monkeypatch.setattr(
        TradeGateway,
        "_tick_from_snapshot",
        lambda _self, contract, *_args: support.tick(contract),
    )

    # 默认放行普通订单门控；R-10/行情拦截用例单独覆盖。
    async def _allow(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(gateway_module, "_order_permission_denied", _allow)
    monkeypatch.setattr(gateway_module, "_order_quote_check", _allow)
    monkeypatch.setattr(gateway_module, "_order_margin_check", _allow)
    return db


@pytest.fixture
def gateway() -> TradeGateway:
    instance = TradeGateway(["rb"])
    instance.logger = __import__("logging").getLogger("test-roll-gateway")
    instance._bus = BusStub()  # type: ignore[assignment]  # 测试动态赋值 instance._bus 替换实现，实例属性静态类型不一致
    return instance


async def _seed_plan(db: Database, *, username: str, plan_id: str) -> tuple[int, int]:
    owner_id, account_id = await support.seed_account(db, username=username)
    await support.seed_ownership(db, account_id=account_id, symbol="rb", contract="rb2701")
    await support.seed_plan(
        db,
        plan_id=plan_id,
        owner_id=owner_id,
        account_id=account_id,
        strategy_qty="5",
        close_legs=["5"],
        target=datetime.now(LOCAL_TZ) - timedelta(minutes=1),
    )
    return owner_id, account_id


async def _plan(db: Database, plan_id: str) -> RollPlan:
    return await support.reload_plan(db, plan_id)


async def _status(db: Database, plan_id: str) -> str:
    return str((await _plan(db, plan_id)).status)


class TestAccountGates:
    async def test_retained_session_defers_and_does_not_submit(self, gw_db: Database, gateway: TradeGateway) -> None:
        _, account_id = await _seed_plan(gw_db, username="gw-retained", plan_id="roll-gw0000000001")
        router = RouterStub()
        sessions = {account_id: SessionStub(account_id, retained=True, active=False)}

        await gateway._roll_once(sessions, router)  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符

        assert router.commands == []
        assert await _status(gw_db, "roll-gw0000000001") == "WAITING_EXEC_BAR"

    async def test_outside_window_rolls_target_without_submit(
        self,
        gw_db: Database,
        gateway: TradeGateway,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, account_id = await _seed_plan(gw_db, username="gw-window", plan_id="roll-gw0000000002")
        monkeypatch.setattr(executor, "_default_in_window", lambda *_: False)
        router = RouterStub()
        sessions = {account_id: SessionStub(account_id)}

        await gateway._roll_once(sessions, router)  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符

        assert router.commands == []
        plan = await _plan(gw_db, "roll-gw0000000002")
        assert plan.status == "WAITING_EXEC_BAR"
        assert plan.target_exec_bar_ts is not None

    async def test_resync_incomplete_defers(self, gw_db: Database, gateway: TradeGateway) -> None:
        _, account_id = await _seed_plan(gw_db, username="gw-resync", plan_id="roll-gw0000000003")
        router = RouterStub()
        sessions = {account_id: SessionStub(account_id, resync_complete=False)}

        await gateway._roll_once(sessions, router)  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符

        assert router.commands == []
        assert await _status(gw_db, "roll-gw0000000003") == "WAITING_EXEC_BAR"

    async def test_unreconciled_account_closes_only(self, gw_db: Database, gateway: TradeGateway) -> None:
        _, account_id = await _seed_plan(gw_db, username="gw-reconcile", plan_id="roll-gw0000000004")
        router = RouterStub()
        sessions = {account_id: SessionStub(account_id, reconciled=False)}

        await gateway._roll_once(sessions, router)  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符

        assert router.commands
        assert all(command.offset.value != "OPEN" for command in router.commands)
        assert await _status(gw_db, "roll-gw0000000004") == "CLOSE_FILLED"


async def _complete_close(db: Database, plan_id: str) -> None:
    async with db.session() as session:
        plan = (await session.execute(select(RollPlan).where(RollPlan.plan_id == plan_id))).scalar_one()
        plan.status = "CLOSE_FILLED"
        plan.close_filled = Decimal("5")
        await session.execute(
            update(RollLeg)
            .where(
                RollLeg.plan_id == int(plan.id),
                RollLeg.leg_type == "CLOSE_OLD",
            )
            .values(filled_qty=Decimal("5"), status="FILLED")
        )


class TestRiskGates:
    async def test_margin_denial_blocks_open(
        self,
        gw_db: Database,
        gateway: TradeGateway,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, account_id = await _seed_plan(gw_db, username="gw-r10", plan_id="roll-gw0000000010")
        await _complete_close(gw_db, "roll-gw0000000010")

        async def _deny(_command: Any) -> MarginDenial:
            return MarginDenial("MARGIN_SYMBOL_LIMIT", "超过单品种限额", {})

        monkeypatch.setattr(gateway_module, "_order_margin_check", _deny)
        router = RouterStub()

        sessions = {account_id: SessionStub(account_id)}
        await gateway._roll_once(sessions, router)  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符

        assert router.calls == 0
        assert await _status(gw_db, "roll-gw0000000010") == "CLOSE_FILLED"

    async def test_quote_unavailable_blocks_open(
        self,
        gw_db: Database,
        gateway: TradeGateway,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, account_id = await _seed_plan(gw_db, username="gw-quote", plan_id="roll-gw0000000011")
        await _complete_close(gw_db, "roll-gw0000000011")

        async def _deny(_command: Any) -> Any:
            return gateway_module.ExecutionQuoteDenial("QUOTE_UNAVAILABLE", "行情不可用", {})

        monkeypatch.setattr(gateway_module, "_order_quote_check", _deny)
        router = RouterStub()

        sessions = {account_id: SessionStub(account_id)}
        await gateway._roll_once(sessions, router)  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符

        assert router.calls == 0
        assert await _status(gw_db, "roll-gw0000000011") == "CLOSE_FILLED"

    async def test_submit_exception_with_submitted_order_not_retried(
        self, gw_db: Database, gateway: TradeGateway
    ) -> None:
        _, account_id = await _seed_plan(gw_db, username="gw-exc", plan_id="roll-gw0000000012")
        router = RouterStub(error=RuntimeError("socket timeout"), submitted=True)
        sessions = {account_id: SessionStub(account_id)}

        await gateway._roll_once(sessions, router)  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符
        await gateway._roll_once(sessions, router)  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符

        # 占位行保留 PENDING；第二轮按订单投影识别在途，不换 key 重下。
        assert router.calls == 1
        assert await _status(gw_db, "roll-gw0000000012") == "CLOSE_SUBMITTED"


def _quote(
    *,
    account_id: int,
    contract: str = "rb2705",
    pre_settlement: str | None = "3000",
    quality: QuoteQuality = QuoteQuality.EXECUTABLE,
) -> QuoteSnapshot:
    return QuoteSnapshot(
        account_id=account_id,
        environment="SIM",
        symbol="rb",
        contract=contract,
        ts=datetime.now(LOCAL_TZ),
        last=Decimal("3100"),
        pre_settlement=Decimal(pre_settlement) if pre_settlement else None,
        quality=quality,
    )


class TestPriceRangeAssembly:
    async def test_validator_uses_account_and_new_contract(self, gateway: TradeGateway) -> None:
        captured: list[tuple[str, str | None, int | None]] = []

        def _read(symbol: str, contract: str | None, account_id: int | None) -> QuoteSnapshot:
            captured.append((symbol, contract, account_id))
            return _quote(account_id=account_id or 0, contract=contract or "rb2705")

        gateway._read_quote = _read  # type: ignore[method-assign]  # 测试 monkeypatch 替换 gateway._read_quote 方法，mypy 不接受方法重绑定
        assert gateway._roll_price_validator(7, "rb", "rb2705", Decimal("3100")) is True
        assert gateway._roll_price_validator(7, "rb", "rb2705", Decimal("5000")) is False
        assert captured == [("rb", "rb2705", 7), ("rb", "rb2705", 7)]

    async def test_validator_returns_none_when_quote_missing(self, gateway: TradeGateway) -> None:
        gateway._read_quote = lambda *_args: _quote(  # type: ignore[method-assign]  # 测试 monkeypatch 替换 gateway._read_quote 方法，mypy 不接受方法重绑定
            account_id=7, quality=QuoteQuality.UNAVAILABLE, pre_settlement=None
        )
        assert gateway._roll_price_validator(7, "rb", "rb2705", Decimal("3100")) is None

    async def test_protective_rebuild_passes_with_real_validator(self, gw_db: Database, gateway: TradeGateway) -> None:
        owner_id, account_id = await support.seed_account(gw_db, username="gw-price")
        await support.seed_ownership(gw_db, account_id=account_id, symbol="rb", contract="rb2701")
        old = await support.seed_protective(
            gw_db,
            protective_id="po-gw-1",
            owner_id=owner_id,
            account_id=account_id,
            trigger_price="2900",
        )
        await support.seed_plan(
            gw_db,
            plan_id="roll-gw0000000013",
            owner_id=owner_id,
            account_id=account_id,
            strategy_qty="5",
            close_legs=["5"],
            protectives=[old],
            target=datetime.now(LOCAL_TZ) - timedelta(minutes=1),
        )
        gateway._read_quote = lambda _symbol, contract, account_id: _quote(  # type: ignore[assignment]  # 测试动态赋值 gateway._read_quote 替换实现，实例属性静态类型不一致
            account_id=account_id or 0, contract=contract or "rb2705"
        )

        sessions = {account_id: SessionStub(account_id)}
        await gateway._roll_once(sessions, RouterStub())  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符

        assert await _status(gw_db, "roll-gw0000000013") == "COMPLETED"
        async with gw_db.session() as session:
            new = (
                (
                    await session.execute(
                        select(ProtectiveOrder).where(ProtectiveOrder.roll_plan_id == "roll-gw0000000013")
                    )
                )
                .scalars()
                .all()
            )
        assert len(new) == 1
        assert new[0].trigger_price == Decimal("3000")


class TestAssemblyAndIsolation:
    async def test_assembly_passes_session_state_and_profile(
        self,
        gw_db: Database,
        gateway: TradeGateway,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _, account_id = await _seed_plan(gw_db, username="gw-assembly", plan_id="roll-gw0000000005")
        captured: dict[str, Any] = {}

        async def _fake_run(deps: Any) -> Any:
            captured["deps"] = deps
            return executor.RollExecutionReport()

        monkeypatch.setattr(roll_module, "run_once", _fake_run)
        sessions = {
            account_id: SessionStub(
                account_id,
                retained=True,
                active=False,
                reconciled=False,
                resync_complete=False,
            )
        }

        await gateway._roll_once(sessions, RouterStub())  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符

        accounts = captured["deps"].accounts
        state = accounts[account_id]
        assert state.active is False
        assert state.retained is True
        assert state.reconciled is False
        assert state.resync_complete is False
        assert state.profile == "STANDARD"
        assert await gateway._account_profiles([account_id]) == {account_id: "STANDARD"}

    async def test_two_accounts_only_touch_own_plans(self, gw_db: Database, gateway: TradeGateway) -> None:
        _, account_a = await _seed_plan(gw_db, username="gw-a", plan_id="roll-gw0000000006")
        _, account_b = await _seed_plan(gw_db, username="gw-b", plan_id="roll-gw0000000007")
        router = RouterStub()
        sessions = {account_a: SessionStub(account_a)}

        await gateway._roll_once(sessions, router)  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_once 签名类型不符

        assert all(command.account_id == account_a for command in router.commands)
        assert await _status(gw_db, "roll-gw0000000006") == "COMPLETED"
        assert await _status(gw_db, "roll-gw0000000007") == "WAITING_EXEC_BAR"

    async def test_roll_loop_returns_immediately_when_stopping(self, gateway: TradeGateway) -> None:
        gateway._stopping = True
        await gateway._roll_loop({}, RouterStub())  # type: ignore[arg-type]  # 测试 router/sessions stub 与 gateway._roll_loop 签名类型不符
