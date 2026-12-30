"""ExecutionService / _AccountRouter 真实出口接入 Trade Guard 的集成测试。"""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import func, select, update

from futures_trading.common.instrument_registry import get_instrument
from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.processes import trade_gateway as tg
from futures_trading.processes import trade_gateway_guards as tg_guards
from futures_trading.processes import trade_gateway_support as tg_support
from futures_trading.processes.trade_gateway_support import GatewaySession, _AccountRouter
from futures_trading.trading.application.execution import (
    ExecutionResult,
    outbox_cancel_execution,
    outbox_consume_status,
    outbox_consumer_support,
    outbox_order_execution,
)
from futures_trading.trading.application.execution import order_outbox as outbox
from futures_trading.trading.application.execution import order_projection as order_projection_module
from futures_trading.trading.application.execution.executor import ExecutionConfig, ExecutionService
from futures_trading.trading.application.execution.order_outbox_consumer import consume_orders
from futures_trading.trading.application.execution.outbox_consumer_support import STATUS_CHANNEL
from futures_trading.trading.application.execution.trade_guard import TradeGuardBlocked, TradeGuardService
from futures_trading.trading.infrastructure.messaging.bus_order_port import command_to_payload
from futures_trading.trading.infrastructure.persistence import models
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import OrderOutbox, TradeAccount
from tests.support.trade_guard import (
    FakeTradeGuardOrderPort,
    guard_tick,
    make_command,
    seed_guard_account,
    seed_order_row,
    seed_user,
    set_control,
)

pytestmark = pytest.mark.asyncio


class _OutboxErrorBus:
    """最小总线替身：注入消息并收集发布。"""

    def __init__(self, messages: list[tuple[str, dict[str, Any]]]) -> None:
        self._messages = messages
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def subscribe(self, *_channels: str):
        for channel, payload in self._messages:
            yield channel, payload

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


class _OutboxErrorExecutor:
    """可注入 guard 异常/提交标记的 outbox 执行器替身。"""

    def __init__(self, *, guard_error: Exception | None = None, submitted: bool = False) -> None:
        self._guard_error = guard_error
        self._submitted = submitted
        self.calls: list[OrderCommand] = []

    async def execute(self, command: OrderCommand) -> Any:
        self.calls.append(command)
        if self._guard_error is not None:
            raise self._guard_error
        return ExecutionResult(
            requested=command.quantity,
            filled=command.quantity,
            remaining=Decimal("0"),
            attempts=1,
            avg_price=Decimal("3067"),
            completed=True,
        )

    def has_submitted(self, _command: OrderCommand) -> bool:
        return self._submitted


def _outbox_error_logger() -> logging.Logger:
    return logging.getLogger("test.trade_guard.outbox_error")


def _outbox_error_command(account_id: int, *, signal_id: str) -> OrderCommand:
    return OrderCommand(
        instance_id="manual",
        contract="rb2701",
        symbol="rb",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=Decimal("1"),
        price_type=PriceType.LIMIT,
        limit_price=Decimal("3067"),
        signal_id=signal_id,
        account_id=account_id,
    )


async def _enqueue_outbox_error_command(command: OrderCommand) -> OrderOutbox:
    now = datetime.now(UTC)
    return await outbox.enqueue(
        outbox_id=str(uuid.uuid4()),
        source="MANUAL",
        account_id=int(command.account_id or 0),
        instance_id=command.instance_id,
        idempotency_key=command.idempotency_key,
        contract=command.contract,
        symbol=command.symbol,
        direction=str(command.direction),
        offset=str(command.offset),
        quantity=command.quantity,
        payload=command_to_payload(command),
        expires_at=now + timedelta(seconds=60),
        signal_id=command.signal_id,
        now=now,
    )


async def _mark_outbox_error_published(db: Database, outbox_id: str) -> None:
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == outbox_id)
            .values(
                status=outbox.STATUS_PUBLISHED,
                attempt_count=1,
                last_published_at=datetime.now(UTC),
            )
        )


async def _load_outbox_error_row(db: Database, outbox_id: str) -> OrderOutbox:
    async with db.session() as session:
        return (await session.execute(select(OrderOutbox).where(OrderOutbox.outbox_id == outbox_id))).scalar_one()


@pytest.fixture
async def outbox_error_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> tuple[Database, int]:
    """隔离的 outbox 错误回执测试库：模块 database 全部指向真实测试 PG。"""
    monkeypatch.setattr(order_projection_module, "database", db)
    monkeypatch.setattr(outbox, "database", db)
    monkeypatch.setattr(outbox_consume_status, "database", db)
    monkeypatch.setattr(outbox_order_execution, "database", db)
    monkeypatch.setattr(outbox_cancel_execution, "database", db)
    monkeypatch.setattr(outbox_consumer_support, "database", db)
    async with db.session() as session:
        account = TradeAccount(
            name=f"tg-outbox-err-{uuid.uuid4().hex[:8]}",
            broker_id="9999",
            environment="SIM",
            user_id=f"ctp-{uuid.uuid4().hex[:8]}",
            encrypted_password="x",
            app_id="",
            encrypted_auth_code="",
            md_front="tcp://md",
            trade_front="tcp://td",
            is_active=True,
        )
        session.add(account)
        await session.flush()
        account_id = int(account.id)
    return db, account_id


FAST = ExecutionConfig(timeout_seconds=0.0, poll_interval=0.0, max_attempts=1, cancel_confirm_seconds=0.05)


async def _execution_with_guard(
    db: Database, port: FakeTradeGuardOrderPort, *, guard: Any, config: ExecutionConfig | None = None
) -> ExecutionService:
    del db
    instruments = {"rb": get_instrument("rb")}
    return ExecutionService(
        port,
        lambda _contract, _account_id=None: guard_tick(),
        instruments,
        config or FAST,
        trade_guard=guard,
    )


async def test_real_guard_blocks_limit_before_submit_and_records_risk(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    await set_control(db, f"ACCOUNT:{account.id}", "HALT_ALL")
    guard = TradeGuardService(db=db)
    port = FakeTradeGuardOrderPort()
    service = await _execution_with_guard(db, port, guard=guard)

    with pytest.raises(TradeGuardBlocked) as exc_info:
        await service.execute(make_command(account_id=account.id))
    assert exc_info.value.code == "TRADE_GUARD_HALT_ALL"
    assert port.submitted == []
    async with db.session() as session:
        assert (await session.execute(select(func.count(models.TradeOrderAttempt.id)))).scalar_one() == 0
        events = (
            (await session.execute(select(models.RiskEvent).where(models.RiskEvent.rule == "TRADE_GUARD_BLOCK")))
            .scalars()
            .all()
        )
        assert events and events[0].detail["code"] == "TRADE_GUARD_HALT_ALL"
        assert events[0].detail["stage"] == "execution"


async def test_real_guard_no_quote_one_shot_and_resting_limit_count_once(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    guard = TradeGuardService(db=db)

    market_port = FakeTradeGuardOrderPort()
    market_service = ExecutionService(
        market_port,
        lambda _contract, _account_id=None: None,
        {"rb": get_instrument("rb")},
        FAST,
        trade_guard=guard,
    )
    market_command = make_command(
        account_id=account.id, price_type=PriceType.MARKET, limit_price=None, signal_id="market-1"
    )
    market_result = await market_service.execute(market_command)
    assert market_result.attempts == 1
    assert len(market_port.submitted) == 1

    limit_port = FakeTradeGuardOrderPort()
    limit_service = await _execution_with_guard(db, limit_port, guard=guard)
    limit_command = make_command(account_id=account.id, signal_id="limit-1")
    limit_result = await limit_service.execute(limit_command)
    assert limit_result.attempts == 1
    assert len(limit_port.submitted) == 1

    async with db.session() as session:
        rows = (
            (await session.execute(select(models.TradeOrderAttempt).where(models.TradeOrderAttempt.action == "ORDER")))
            .scalars()
            .all()
        )
        assert len(rows) == 2
        assert all(row.status == "SUBMITTED" for row in rows)
        assert all(row.account_id == account.id for row in rows)


async def test_chase_mid_round_block_stops_followup_and_preserves_first_order(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)

    class _BlockSecondGuard:
        def __init__(self) -> None:
            self.order_calls = 0
            self.cancel_calls = 0

        async def before_order(self, command: Any, *, attempt_key: str | None = None) -> str:
            del command, attempt_key
            self.order_calls += 1
            if self.order_calls == 1:
                return "order-attempt-1"
            raise TradeGuardBlocked(
                "TRADE_GUARD_HALT_ALL",
                "交易保护：全部报单已暂停（HALT_ALL），仅允许撤单",
            )

        async def precheck_order(self, command: Any, *, attempt_key: str | None = None) -> None:
            del command, attempt_key

        async def before_cancel(
            self,
            order_id: str,
            *,
            attempt_key: str | None = None,
            account_id: int | None = None,
            source: str = "",
            actor: str = "",
            reason: str | None = None,
        ) -> str:
            del order_id, attempt_key, account_id, source, actor, reason
            self.cancel_calls += 1
            return "cancel-attempt-1"

        async def mark_submitted(self, attempt_id: str, *, action: str = "ORDER") -> None:
            del attempt_id, action

        async def mark_unknown(self, attempt_id: str, *, error: str = "", action: str = "ORDER") -> None:
            del attempt_id, error, action

    guard = _BlockSecondGuard()
    port = FakeTradeGuardOrderPort()
    service = await _execution_with_guard(
        db,
        port,
        guard=guard,
        config=ExecutionConfig(
            timeout_seconds=0.0,
            poll_interval=0.0,
            max_attempts=2,
            cancel_confirm_seconds=0.05,
        ),
    )
    with pytest.raises(TradeGuardBlocked) as exc_info:
        await service.execute(make_command(account_id=account.id, price_type=PriceType.MARKET, limit_price=None))
    assert exc_info.value.code == "TRADE_GUARD_HALT_ALL"
    assert len(port.submitted) == 1
    assert len(port.cancelled) == 1
    assert guard.order_calls == 2
    assert guard.cancel_calls == 1
    first_order = next(iter(port.orders.values()))
    assert first_order.status.value == "CANCELLED"


async def test_execute_attempt_multiround_uses_distinct_round_keys(db: Database) -> None:
    """保护单多轮追价：每轮独立 :rN attempt 键，第二轮不得被 DUPLICATE 拦截。"""
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    guard = TradeGuardService(db=db)
    port = FakeTradeGuardOrderPort()
    service = await _execution_with_guard(
        db,
        port,
        guard=guard,
        config=ExecutionConfig(timeout_seconds=0.0, poll_interval=0.0, max_attempts=2, cancel_confirm_seconds=0.05),
    )
    result = await service.execute_attempt(
        make_command(account_id=account.id, price_type=PriceType.MARKET, limit_price=None),
        guard_tick(),
        attempt_key="protective:1:base",
    )
    assert result.blocked_code is None
    assert result.attempts == 2
    assert len(port.submitted) == 2
    assert len(port.cancelled) == 2
    async with db.session() as session:
        rows = (await session.execute(select(models.TradeOrderAttempt))).scalars().all()
        order_attempts = sorted(row.attempt_id for row in rows if row.action == "ORDER")
        assert order_attempts == [
            f"ORDER:{account.id}:protective:1:base:r1",
            f"ORDER:{account.id}:protective:1:base:r2",
        ]
        assert sum(1 for row in rows if row.action == "CANCEL") == 2


async def test_execute_attempt_first_round_key_still_idempotent(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    guard = TradeGuardService(db=db)
    port = FakeTradeGuardOrderPort(fill_on_submit=Decimal("1"))
    service = await _execution_with_guard(db, port, guard=guard)
    command = make_command(account_id=account.id, price_type=PriceType.MARKET, limit_price=None, quantity="1")
    first = await service.execute_attempt(command, guard_tick(), attempt_key="protective:2:base")
    assert first.completed is True
    assert len(port.submitted) == 1
    with pytest.raises(TradeGuardBlocked) as exc_info:
        await service.execute_attempt(command, guard_tick(), attempt_key="protective:2:base")
    assert exc_info.value.code == "DUPLICATE_ORDER_ATTEMPT"
    assert len(port.submitted) == 1


async def test_execute_attempt_mid_chase_block_returns_partial_result(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)

    class _PartialBlockGuard:
        def __init__(self) -> None:
            self.order_keys: list[str | None] = []

        async def before_order(self, command: Any, *, attempt_key: str | None = None) -> str:
            del command
            self.order_keys.append(attempt_key)
            if len(self.order_keys) == 1:
                return "order-attempt-1"
            raise TradeGuardBlocked(
                "TRADE_GUARD_HALT_ALL",
                "交易保护：全部报单已暂停（HALT_ALL），仅允许撤单",
            )

        async def mark_submitted(self, attempt_id: str, *, action: str = "ORDER") -> None:
            del attempt_id, action

        async def mark_unknown(self, attempt_id: str, *, error: str = "", action: str = "ORDER") -> None:
            del attempt_id, error, action

        async def before_cancel(self, *args: Any, **kwargs: Any) -> str | None:
            del args, kwargs
            return "cancel-attempt-1"

    guard = _PartialBlockGuard()
    port = FakeTradeGuardOrderPort(fill_on_submit=Decimal("1"))
    service = await _execution_with_guard(
        db,
        port,
        guard=guard,
        config=ExecutionConfig(timeout_seconds=0.0, poll_interval=0.0, max_attempts=2, cancel_confirm_seconds=0.05),
    )
    result = await service.execute_attempt(
        make_command(
            account_id=account.id,
            price_type=PriceType.MARKET,
            limit_price=None,
            quantity="3",
            signal_id="protective-partial-1",
        ),
        guard_tick(),
        attempt_key="protective:9:base",
    )
    assert result.filled == Decimal("1")
    assert result.remaining == Decimal("2")
    assert result.completed is False
    assert result.attempts == 1
    assert result.blocked_code == "TRADE_GUARD_HALT_ALL"
    assert result.blocked_message and "HALT_ALL" in result.blocked_message
    assert guard.order_keys == ["protective:9:base:r1", "protective:9:base:r2"]
    assert len(port.submitted) == 1
    assert len(port.cancelled) == 1


async def test_live_unapproved_close_and_protective_step_are_allowed(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id, environment="LIVE")
    guard = TradeGuardService(db=db)
    port = FakeTradeGuardOrderPort(fill_on_submit=Decimal("1"))
    service = await _execution_with_guard(db, port, guard=guard)

    with pytest.raises(TradeGuardBlocked) as exc_info:
        await service.execute(make_command(account_id=account.id, offset=Offset.OPEN))
    assert exc_info.value.code == "LIVE_PROGRAMMATIC_APPROVAL_REQUIRED"
    assert port.submitted == []

    close_result = await service.execute(make_command(account_id=account.id, offset=Offset.CLOSE))
    assert close_result.completed is True
    protective = replace(
        make_command(account_id=account.id, offset=Offset.CLOSE, signal_id="protective-1"),
        quote_source="tq_fallback",
        reduce_only=True,
    )
    protective_result = await service.execute_attempt(protective, guard_tick(), attempt_key="protective:3:base")
    assert protective_result.completed is True
    assert len(port.submitted) == 2


async def test_real_guard_records_internal_chase_cancel(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    guard = TradeGuardService(db=db)
    port = FakeTradeGuardOrderPort()
    service = await _execution_with_guard(db, port, guard=guard)
    result = await service.execute(
        make_command(account_id=account.id, price_type=PriceType.MARKET, limit_price=None, signal_id="chase-1")
    )
    assert result.attempts == 1
    assert len(port.submitted) == 1
    assert len(port.cancelled) == 1
    async with db.session() as session:
        rows = (await session.execute(select(models.TradeOrderAttempt))).scalars().all()
        assert sorted(row.action for row in rows) == ["CANCEL", "ORDER"]
        assert all(row.status == "SUBMITTED" for row in rows)


@pytest.mark.parametrize("method", ["submit", "execute_sync", "cancel"])
async def test_sync_paths_fail_closed_when_guard_injected(db: Database, method: str) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    guard = TradeGuardService(db=db)
    port = FakeTradeGuardOrderPort()
    service = await _execution_with_guard(db, port, guard=guard)
    command = make_command(account_id=account.id)
    with pytest.raises(TradeGuardBlocked) as exc_info:
        if method == "submit":
            service.submit(command)
        elif method == "execute_sync":
            service.execute_sync(command)
        else:
            service.cancel("o-1")
    assert exc_info.value.code == "SYNC_PATH_GUARDED"
    assert port.submitted == []
    assert port.cancelled == []


async def test_cancel_guarded_records_attempt_and_broken_guard_never_blocks(db: Database) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    await seed_order_row(db, account_id=account.id, order_id="o-cancel")
    guard = TradeGuardService(db=db)
    port = FakeTradeGuardOrderPort()
    service = await _execution_with_guard(db, port, guard=guard)

    await service.cancel_guarded("o-cancel", attempt_key="cancel-src-1", account_id=account.id)
    assert port.cancelled == ["o-cancel"]
    async with db.session() as session:
        rows = (await session.execute(select(models.TradeOrderAttempt))).scalars().all()
        assert len(rows) == 1
        assert rows[0].action == "CANCEL"
        assert rows[0].status == "SUBMITTED"
        assert rows[0].order_id == "o-cancel"

    class _BrokenCancelGuard:
        async def before_cancel(self, *args: Any, **kwargs: Any) -> str | None:
            del args, kwargs
            raise RuntimeError("guard db down")

    broken_port = FakeTradeGuardOrderPort()
    broken = ExecutionService(
        broken_port,
        lambda _contract, _account_id=None: guard_tick(),
        {"rb": get_instrument("rb")},
        FAST,
        trade_guard=cast(Any, _BrokenCancelGuard()),
    )
    await broken.cancel_guarded("o-cancel-2")
    assert broken_port.cancelled == ["o-cancel-2"]


async def test_account_router_cancel_uses_guarded_async_path(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    user = await seed_user(db)
    account = await seed_guard_account(db, owner_id=user.id)
    await seed_order_row(db, account_id=account.id, order_id="o-router")
    monkeypatch.setattr(tg_support, "database", db)
    guard = TradeGuardService(db=db)
    port = FakeTradeGuardOrderPort()
    service = await _execution_with_guard(db, port, guard=guard)
    session = GatewaySession(
        account_id=account.id,
        owner_id=user.id,
        user_id="u",
        gateway=SimpleNamespace(session_epoch=0),
        executor=service,
        active=True,
        reconciled=True,
        resync_complete=True,
        epoch=0,
    )

    async def _prepare(_symbol: str, _account_id: int | None) -> None:
        return None

    router = _AccountRouter({account.id: session}, _prepare)
    result = await router.cancel(
        "o-router",
        account.id,
        actor=user.username,
        reason="unit",
        attempt_key="cancel-outbox-idem-1",
    )
    assert result["status"] == "CANCEL_REQUESTED"
    assert port.cancelled == ["o-router"]
    async with db.session() as session_db:
        rows = (await session_db.execute(select(models.TradeOrderAttempt))).scalars().all()
        assert len(rows) == 1
        assert rows[0].action == "CANCEL"
        assert rows[0].attempt_id == f"CANCEL:{account.id}:cancel-outbox-idem-1"


async def test_guard_block_before_submit_rejects_with_stable_error_fields(
    outbox_error_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_error_db
    row = await _enqueue_outbox_error_command(_outbox_error_command(account_id, signal_id="guard-reject-before"))
    await _mark_outbox_error_published(db, row.outbox_id)
    bus = _OutboxErrorBus([("trade.order", dict(row.payload))])
    guard_exc = TradeGuardBlocked("TRADE_GUARD_HALT_ALL", "交易保护：全部报单已暂停（HALT_ALL），仅允许撤单")
    executor = _OutboxErrorExecutor(guard_error=guard_exc)

    await consume_orders(
        executor,
        bus,
        _outbox_error_logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    stored = await _load_outbox_error_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "TRADE_GUARD_HALT_ALL"
    payload = [item for channel, item in bus.published if channel == STATUS_CHANNEL][-1]
    assert payload["status"] == "REJECTED"
    assert payload["outbox_status"] == "REJECTED"
    assert payload["error_code"] == payload["code"] == payload["result_code"] == "TRADE_GUARD_HALT_ALL"
    assert payload["msg"] == "交易保护：全部报单已暂停（HALT_ALL），仅允许撤单"
    assert payload["signal_id"] == "guard-reject-before"
    assert payload["account_id"] == account_id
    assert payload["contract"] == "rb2701"


async def test_guard_block_after_submit_publishes_error_with_stable_code(
    outbox_error_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_error_db
    row = await _enqueue_outbox_error_command(_outbox_error_command(account_id, signal_id="guard-reject-after"))
    await _mark_outbox_error_published(db, row.outbox_id)
    bus = _OutboxErrorBus([("trade.order", dict(row.payload))])
    guard_exc = TradeGuardBlocked("TRADE_GUARD_HALT_ALL", "交易保护：全部报单已暂停（HALT_ALL），仅允许撤单")
    executor = _OutboxErrorExecutor(guard_error=guard_exc, submitted=True)

    await consume_orders(
        executor,
        bus,
        _outbox_error_logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    stored = await _load_outbox_error_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    assert stored.result_code == "TRADE_GUARD_HALT_ALL"
    payload = [item for channel, item in bus.published if channel == STATUS_CHANNEL][-1]
    assert payload["status"] == "ERROR"
    assert payload["outbox_status"] == "ACKED"
    assert payload["error_code"] == payload["code"] == payload["result_code"] == "TRADE_GUARD_HALT_ALL"
    assert "HALT_ALL" in payload["msg"]


async def test_terminal_rejected_replay_keeps_error_fields(
    outbox_error_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_error_db
    row = await _enqueue_outbox_error_command(_outbox_error_command(account_id, signal_id="terminal-replay"))
    await _mark_outbox_error_published(db, row.outbox_id)
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == row.outbox_id)
            .values(
                status=outbox.STATUS_REJECTED,
                result_code="ORDER_EXPIRED",
                last_error="指令已超过 expires_at",
                terminal_at=datetime.now(UTC),
            )
        )
    stored = await _load_outbox_error_row(db, row.outbox_id)
    bus = _OutboxErrorBus([("trade.order", dict(stored.payload))])
    executor = _OutboxErrorExecutor()

    await consume_orders(
        executor,
        bus,
        _outbox_error_logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    payload = [item for channel, item in bus.published if channel == STATUS_CHANNEL][-1]
    assert payload["status"] == payload["outbox_status"] == "REJECTED"
    assert payload["error_code"] == payload["code"] == payload["result_code"] == "ORDER_EXPIRED"
    assert payload["msg"] == "指令已超过 expires_at"
    assert payload["error"] == "指令已超过 expires_at"


async def test_permission_denial_status_has_error_code_and_readable_msg(
    outbox_error_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_error_db
    command = _outbox_error_command(account_id, signal_id="permission-denied")
    row = await _enqueue_outbox_error_command(command)
    await _mark_outbox_error_published(db, row.outbox_id)
    bus = _OutboxErrorBus([("trade.order", dict(row.payload))])
    executor = _OutboxErrorExecutor()

    async def permission_check(_command: OrderCommand) -> Any:
        return tg_guards.OrderPermissionDenial(
            "USER_DISABLED",
            "用户已禁用",
            {"account_id": account_id, "contract": _command.contract},
        )

    await consume_orders(
        executor,
        bus,
        _outbox_error_logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
        permission_check=permission_check,
    )

    assert executor.calls == []
    stored = await _load_outbox_error_row(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "USER_DISABLED"
    payload = [item for channel, item in bus.published if channel == STATUS_CHANNEL][-1]
    assert payload["status"] == "ERROR"
    assert payload["error_code"] == payload["code"] == payload["result_code"] == "USER_DISABLED"
    assert "权限已撤销" in payload["msg"] and "用户已禁用" in payload["msg"]
    assert payload["signal_id"] == "permission-denied"
    assert payload["account_id"] == account_id
    assert payload["contract"] == "rb2701"
    assert payload["instance_id"] == "manual"
