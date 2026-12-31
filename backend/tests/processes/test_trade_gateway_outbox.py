"""trade_gateway 消费 outbox 信封（真实 PG，假执行器/总线）。

覆盖设计页 §7/§12.2：
- 无 outbox_id 的旧消息一律丢弃（硬切），不执行、不回执、不落订单；
- 终态行只回执不执行；
- 账号不一致/过期 → REJECTED 且不执行；
- 业务拒绝（行情门）→ REJECTED 不无限重发；
- 出口未就绪/占位存储异常 → 不写终态，保持 PUBLISHED；
- 重复投递：订单已下发 → ACKED(DUPLICATE_SUPPRESSED)；占位孤儿 → DEAD；
- 执行成功/已交柜台异常 → ACKED；未交柜台异常 → REJECTED；
- ack 写失败不回滚已执行订单。
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update

from futures_trading.common.order_contract import Direction, Offset, PriceType
from futures_trading.common.order_dto import OrderCommand
from futures_trading.common.risk_severity import RiskSeverity
from futures_trading.processes import trade_gateway as tg
from futures_trading.processes import trade_gateway_events as events_module
from futures_trading.processes import trade_gateway_guards as tg_guards
from futures_trading.trading.application.execution import order_outbox as outbox
from futures_trading.trading.application.execution import order_projection as order_projection_module
from futures_trading.trading.application.execution import (
    outbox_cancel_execution,
    outbox_consumer_support,
    outbox_order_execution,
)
from futures_trading.trading.application.execution import (
    outbox_consume_status as outbox_consume_status_module,
)
from futures_trading.trading.application.execution.order_outbox_consumer import consume_orders
from futures_trading.trading.application.execution.outbox_consumer_support import STATUS_CHANNEL
from futures_trading.trading.infrastructure.messaging.bus_order_port import (
    command_to_payload,
)
from futures_trading.trading.infrastructure.persistence.database import Database
from futures_trading.trading.infrastructure.persistence.models import (
    AuditLog,
    Order,
    OrderOutbox,
    RiskEvent,
    StrategyOrderIntent,
    TradeAccount,
)

pytestmark = pytest.mark.db


class FakeBus:
    def __init__(self, messages: list[tuple[str, dict[str, Any]]]) -> None:
        self._messages = messages
        self.published: list[tuple[str, dict[str, Any]]] = []

    async def subscribe(self, *channels: str):  # noqa: ARG002 - 对齐真 bus 签名
        for channel, payload in self._messages:
            yield channel, payload

    async def publish(self, channel: str, payload: dict[str, Any]) -> None:
        self.published.append((channel, payload))


class FakeExecutor:
    def __init__(self, *, raise_error: bool = False, submitted: bool = False) -> None:
        self._raise = raise_error
        self._submitted = submitted
        self.calls: list[OrderCommand] = []

    async def execute(self, command: OrderCommand) -> Any:
        self.calls.append(command)
        if self._raise:
            raise RuntimeError("boom")
        from futures_trading.trading.application.execution import ExecutionResult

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


@pytest.fixture
async def outbox_gateway_db(db: Database, monkeypatch: pytest.MonkeyPatch) -> tuple[Database, int]:
    monkeypatch.setattr(order_projection_module, "database", db)
    monkeypatch.setattr(outbox, "database", db)
    for module in (
        outbox_consume_status_module,
        outbox_order_execution,
        outbox_cancel_execution,
        outbox_consumer_support,
    ):
        monkeypatch.setattr(module, "database", db)
    async with db.session() as session:
        account = TradeAccount(
            name=f"outbox-gw-{uuid.uuid4().hex[:8]}",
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


def _command(
    account_id: int,
    *,
    signal_id: str | None = None,
    instance_id: str = "manual",
) -> OrderCommand:
    return OrderCommand(
        instance_id=instance_id,
        contract="rb2701",
        symbol="rb",
        direction=Direction.LONG,
        offset=Offset.OPEN,
        quantity=Decimal("1"),
        price_type=PriceType.LIMIT,
        limit_price=Decimal("3067"),
        signal_id=signal_id or f"manual-{uuid.uuid4().hex[:16]}",
        account_id=account_id,
    )


async def _enqueue(command: OrderCommand, *, expires_in: int = 60, source: str = "MANUAL") -> OrderOutbox:
    now = datetime.now(UTC)
    return await outbox.enqueue(
        outbox_id=str(uuid.uuid4()),
        source=source,
        account_id=int(command.account_id or 0),
        instance_id=command.instance_id,
        idempotency_key=command.idempotency_key,
        contract=command.contract,
        symbol=command.symbol,
        direction=str(command.direction),
        offset=str(command.offset),
        quantity=command.quantity,
        payload=command_to_payload(command),
        expires_at=now + timedelta(seconds=expires_in),
        signal_id=command.signal_id,
        now=now,
    )


async def _mark_published(db: Database, outbox_id: str, *, published_at: datetime | None = None) -> None:
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == outbox_id)
            .values(
                status=outbox.STATUS_PUBLISHED,
                attempt_count=1,
                last_published_at=published_at or datetime.now(UTC),
            )
        )


async def _load(db: Database, outbox_id: str) -> OrderOutbox:
    async with db.session() as session:
        return (await session.execute(select(OrderOutbox).where(OrderOutbox.outbox_id == outbox_id))).scalar_one()


async def _order_count(db: Database) -> int:
    async with db.session() as session:
        return int((await session.execute(select(func.count(Order.id)))).scalar_one())


def _logger() -> logging.Logger:
    return logging.getLogger("test-outbox-consumer")


async def test_message_without_outbox_id_is_dropped(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    """无 outbox_id 的旧指令一律丢弃，不执行、不回执、不落订单。"""
    db, account_id = outbox_gateway_db
    command = _command(account_id, signal_id="legacy-signal")
    payload = command_to_payload(command)
    bus = FakeBus([("trade.order", payload)])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    statuses = [item for channel, item in bus.published if channel == "trade.order.status"]
    assert statuses == []
    assert await _order_count(db) == 0
    async with db.session() as session:
        assert int((await session.execute(select(func.count(OrderOutbox.id)))).scalar_one()) == 0


async def test_expired_manual_outbox_publishes_order_expired_status(
    outbox_gateway_db: tuple[Database, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """人工单在 outbox 过期未送达时必须回执 ORDER_EXPIRED，前端才能撤回“已提交”成功提示。"""
    db, account_id = outbox_gateway_db
    monkeypatch.setattr(events_module, "database", db)
    bus = FakeBus([])
    gateway = tg.TradeGateway([], dry_run=True)
    gateway._bus = bus
    row = await _enqueue(_command(account_id, signal_id="manual-expired"), expires_in=-1)
    try:
        await gateway._notify_expired_outbox(row)
    finally:
        gateway._quote_redis.close()

    assert [channel for channel, _ in bus.published] == [
        STATUS_CHANNEL,
        f"{STATUS_CHANNEL}.acct.{account_id}",
    ]
    payload = bus.published[0][1]
    assert payload["instance_id"] == "manual"
    assert payload["signal_id"] == "manual-expired"
    assert payload["account_id"] == account_id
    assert payload["contract"] == "rb2701"
    assert payload["order_id"] == row.order_id
    assert payload["outbox_id"] == row.outbox_id
    assert payload["outbox_status"] == "EXPIRED"
    assert payload["status"] == "REJECTED"
    assert payload["error_code"] == payload["code"] == payload["result_code"] == "ORDER_EXPIRED"
    assert "已过期" in payload["msg"]


async def test_expired_manual_outbox_with_existing_order_skips_order_expired(
    outbox_gateway_db: tuple[Database, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已有订单行（可能已报入柜台/ACK 丢失）不得误报“未报入柜台”，避免重复下单。"""
    db, account_id = outbox_gateway_db
    monkeypatch.setattr(events_module, "database", db)
    row = await _enqueue(_command(account_id, signal_id="manual-existing-order"), expires_in=-1)
    await order_projection_module.persist_order_record(
        {
            "order_id": row.order_id,
            "idempotency_key": row.idempotency_key,
            "instance_id": "manual",
            "signal_id": "manual-existing-order",
            "contract": "rb2701",
            "symbol": "rb",
            "direction": "LONG",
            "offset": "OPEN",
            "quantity": "1",
            "price_type": "LIMIT",
            "limit_price": "3067",
            "status": "SUBMITTED",
            "filled_quantity": "0",
            "reject_reason": None,
            "order_ref": "999",
            "account_id": account_id,
        }
    )
    bus = FakeBus([])
    gateway = tg.TradeGateway([], dry_run=True)
    gateway._bus = bus
    try:
        await gateway._notify_expired_outbox(row)
    finally:
        gateway._quote_redis.close()

    assert bus.published == []


async def test_expired_strategy_or_manual_close_outbox_does_not_emit_manual_order_error(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    """策略单与 F-10 平仓走各自反馈链，不得被手工单 Notifier 误当手动开仓拒绝。"""
    _, account_id = outbox_gateway_db
    bus = FakeBus([])
    gateway = tg.TradeGateway([], dry_run=True)
    gateway._bus = bus
    strategy_row = await _enqueue(
        _command(account_id, instance_id="strat-1"),
        expires_in=-1,
        source="STRATEGY",
    )
    close_row = await _enqueue(_command(account_id), expires_in=-1, source="MANUAL_CLOSE")
    try:
        await gateway._notify_expired_outbox(strategy_row)
        await gateway._notify_expired_outbox(close_row)
    finally:
        gateway._quote_redis.close()

    assert bus.published == []


async def test_outbox_message_executes_once_and_acks(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_gateway_db
    row = await _enqueue(_command(account_id))
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert len(executor.calls) == 1
    assert await _order_count(db) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    assert stored.result_code == "EXECUTED"
    statuses = [item for _c, item in bus.published]
    assert statuses[0]["status"] == "FILLED"
    assert statuses[0]["order_id"] == row.order_id
    assert statuses[0]["idempotency_key"] == row.idempotency_key


async def test_terminal_outbox_message_only_replays_status(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_gateway_db
    row = await _enqueue(_command(account_id))
    async with db.session() as session:
        await session.execute(
            update(OrderOutbox)
            .where(OrderOutbox.outbox_id == row.outbox_id)
            .values(
                status=outbox.STATUS_ACKED,
                result_code="EXECUTED",
                last_ack_at=datetime.now(UTC),
                terminal_at=datetime.now(UTC),
            )
        )
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    await consume_orders(executor, bus, _logger(), reserve=tg._reserve_order)

    assert executor.calls == []
    statuses = [item for channel, item in bus.published if channel == "trade.order.status"]
    assert len(statuses) == 1
    assert statuses[0]["status"] == "ACKED"
    assert statuses[0]["outbox_status"] == "ACKED"
    assert statuses[0]["replay"] is True


async def test_outbox_account_mismatch_rejects_without_execution(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_gateway_db
    command = _command(account_id)
    row = await _enqueue(command)
    await _mark_published(db, row.outbox_id)
    tampered = {**row.payload, "account_id": account_id + 1}
    bus = FakeBus([("trade.order", tampered)])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "ACCOUNT_MISMATCH"
    payload = [item for channel, item in bus.published if channel == STATUS_CHANNEL][-1]
    assert payload["status"] == payload["outbox_status"] == "REJECTED"
    assert payload["error_code"] == payload["code"] == payload["result_code"] == "ACCOUNT_MISMATCH"
    assert payload["msg"] == "拒绝执行：指令账号与 outbox 行不一致"


async def test_expired_outbox_message_rejects_without_execution(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_gateway_db
    row = await _enqueue(_command(account_id), expires_in=-1)
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "ORDER_EXPIRED"
    payload = [item for channel, item in bus.published if channel == STATUS_CHANNEL][-1]
    assert payload["status"] == payload["outbox_status"] == "REJECTED"
    assert payload["error_code"] == payload["code"] == payload["result_code"] == "ORDER_EXPIRED"
    assert payload["msg"] == "拒绝执行：指令已过期"
    assert payload["error"] == "指令已超过 expires_at"


async def test_business_quote_rejection_writes_terminal_reject(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_gateway_db
    row = await _enqueue(_command(account_id))
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    async def quote_check(_command: OrderCommand) -> Any:
        return tg_guards.ExecutionQuoteDenial(
            outbox_consumer_support.QUOTE_UNAVAILABLE,
            "no quote",
            {"reason": "missing", "account_id": account_id},
        )

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
        quote_check=quote_check,
    )

    assert executor.calls == []
    assert await _order_count(db) == 0
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == outbox_consumer_support.QUOTE_UNAVAILABLE
    payload = [item for channel, item in bus.published if channel == STATUS_CHANNEL][-1]
    assert payload["status"] == "ERROR"
    assert payload["error_code"] == payload["code"] == payload["result_code"] == "QUOTE_UNAVAILABLE"
    assert payload["msg"] == "no quote"
    assert payload["error"] == "no quote"


async def test_exit_not_ready_keeps_published_without_terminal_state(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_gateway_db
    row = await _enqueue(_command(account_id))
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    def ready_check(_command: OrderCommand) -> None:
        raise RuntimeError("交易账号未连接")

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
        ready_check=ready_check,
    )

    assert executor.calls == []
    assert await _order_count(db) == 0
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED


async def test_duplicate_delivery_with_submitted_order_acks_without_resubmit(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_gateway_db
    command = _command(account_id)
    row = await _enqueue(command)
    await _mark_published(db, row.outbox_id)
    async with db.session() as session:
        session.add(
            Order(
                order_id=f"manual-{command.idempotency_key}",
                idempotency_key=command.idempotency_key,
                account_id=account_id,
                instance_id="manual",
                signal_id=command.signal_id,
                contract=command.contract,
                symbol=command.symbol,
                direction=str(command.direction),
                offset=str(command.offset),
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3067"),
                status="FILLED",
                filled_quantity=Decimal("1"),
                avg_fill_price=Decimal("3067"),
            )
        )
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    assert await _order_count(db) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    assert stored.result_code == "DUPLICATE_SUPPRESSED"


async def test_reservation_orphan_goes_dead_without_takeover(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_gateway_db
    command = _command(account_id)
    row = await _enqueue(command)
    await _mark_published(db, row.outbox_id)
    async with db.session() as session:
        session.add(
            Order(
                order_id=f"manual-{command.idempotency_key}",
                idempotency_key=command.idempotency_key,
                account_id=account_id,
                instance_id="manual",
                signal_id=command.signal_id,
                contract=command.contract,
                symbol=command.symbol,
                direction=str(command.direction),
                offset=str(command.offset),
                quantity=Decimal("1"),
                price_type="LIMIT",
                limit_price=Decimal("3067"),
                status="PENDING",
                reject_reason=order_projection_module.RESERVATION_REASON,
            )
        )
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_DEAD
    assert stored.result_code == "RESERVATION_ORPHAN"


async def test_execution_error_before_submit_rejects_outbox(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_gateway_db
    row = await _enqueue(_command(account_id))
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor(raise_error=True)

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert len(executor.calls) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "EXECUTION_FAILED_BEFORE_SUBMIT"
    payload = [item for channel, item in bus.published if channel == STATUS_CHANNEL][-1]
    assert payload["status"] == "ERROR"
    assert payload["outbox_status"] == "REJECTED"
    assert payload["error_code"] == payload["code"] == payload["result_code"] == "EXECUTION_FAILED_BEFORE_SUBMIT"
    assert "报单执行失败" in payload["msg"] and "boom" in payload["msg"]
    assert payload["error"] == "boom"
    async with db.session() as session:
        order = (await session.execute(select(Order))).scalars().one()
    assert order.status == "REJECTED"


async def test_execution_error_after_submit_acks_outbox(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    db, account_id = outbox_gateway_db
    row = await _enqueue(_command(account_id))
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor(raise_error=True, submitted=True)

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    assert stored.result_code == "EXECUTION_ERROR_SUBMITTED"
    payload = [item for channel, item in bus.published if channel == STATUS_CHANNEL][-1]
    assert payload["status"] == "ERROR"
    assert payload["outbox_status"] == "ACKED"
    assert payload["error_code"] == payload["code"] == payload["result_code"] == "EXECUTION_ERROR_SUBMITTED"
    assert "结果待确认" in payload["msg"] and "boom" in payload["msg"]


async def test_ack_write_failure_keeps_published_and_does_not_rollback(
    outbox_gateway_db: tuple[Database, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, account_id = outbox_gateway_db
    row = await _enqueue(_command(account_id))
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    async def _fail_ack(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("ack write failed")

    monkeypatch.setattr(outbox_order_execution, "mark_outbox_ack", _fail_ack)

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert len(executor.calls) == 1
    assert await _order_count(db) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED


async def test_missing_outbox_row_is_dropped_without_execution(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    """row 不存在：P0 丢弃，不猜、不执行、不写 orders。"""
    db, account_id = outbox_gateway_db
    command = _command(account_id)
    payload = {
        **command_to_payload(command),
        "outbox_id": str(uuid.uuid4()),
    }
    bus = FakeBus([("trade.order", payload)])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    assert bus.published == []
    assert await _order_count(db) == 0


class FailingPublishBus(FakeBus):
    """Redis 发布始终失败：验证回执异常不拖垮消费循环。"""

    async def publish(self, _channel: str, _payload: dict[str, Any]) -> None:
        raise ConnectionError("redis down")


class BlockingExecutor(FakeExecutor):
    """execute 进入后阻塞，直到测试释放，模拟 MARKET 追单耗时。"""

    def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
        super().__init__()
        self._started = started
        self._release = release

    async def execute(self, command: OrderCommand) -> Any:
        self.calls.append(command)
        self._started.set()
        await self._release.wait()
        from futures_trading.trading.application.execution import ExecutionResult

        return ExecutionResult(
            requested=command.quantity,
            filled=command.quantity,
            remaining=Decimal("0"),
            attempts=1,
            avg_price=Decimal("3067"),
            completed=True,
        )


async def test_permission_deny_with_publish_failure_keeps_consuming(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    """权限拒绝回执发布异常：outbox 仍 REJECTED，后续消息继续消费。"""
    db, account_id = outbox_gateway_db
    denied_command = _command(account_id, signal_id="denied-signal")
    next_command = _command(account_id, signal_id="next-signal")
    denied_row = await _enqueue(denied_command)
    next_row = await _enqueue(next_command)
    await _mark_published(db, denied_row.outbox_id)
    await _mark_published(db, next_row.outbox_id)
    bus = FailingPublishBus(
        [
            ("trade.order", dict(denied_row.payload)),
            ("trade.order", dict(next_row.payload)),
        ]
    )
    executor = FakeExecutor()

    async def permission_check(command: OrderCommand) -> Any:
        if command.signal_id == denied_command.signal_id:
            return tg_guards.OrderPermissionDenial(
                "USER_DISABLED",
                "用户已禁用",
                {"account_id": account_id, "contract": command.contract},
            )
        return None

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
        permission_check=permission_check,
    )

    # 第一条被拒绝、第二条继续执行：消费循环没有因回执异常退出。
    assert [call.signal_id for call in executor.calls] == [next_command.signal_id]
    denied_stored = await _load(db, denied_row.outbox_id)
    assert denied_stored.status == outbox.STATUS_REJECTED
    assert denied_stored.result_code == "USER_DISABLED"
    next_stored = await _load(db, next_row.outbox_id)
    assert next_stored.status == outbox.STATUS_ACKED


async def test_execute_outlasting_ack_timeout_is_not_requeued_or_dead(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    """占位中执行超过 ack timeout：dispatcher 不重发/不判 DEAD，最终 ACKED。"""
    from futures_trading.trading.application.execution import order_outbox_dispatch as dispatch

    db, account_id = outbox_gateway_db
    command = _command(account_id)
    row = await _enqueue(command)
    await _mark_published(db, row.outbox_id, published_at=datetime.now(UTC) - timedelta(seconds=31))
    started = asyncio.Event()
    release = asyncio.Event()
    executor = BlockingExecutor(started, release)
    bus = FakeBus([("trade.order", dict(row.payload))])
    task = asyncio.create_task(
        consume_orders(
            executor,
            bus,
            _logger(),
            reserve=tg._reserve_order,
            reject=tg._reject_order,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        # execute 期间订单已有占位行；此时 ack 已超时。
        async with db.session() as session:
            order = (
                await session.execute(select(Order).where(Order.idempotency_key == command.idempotency_key))
            ).scalar_one()
        assert order.status == "PENDING"
        assert order.reject_reason == order_projection_module.RESERVATION_REASON

        published: list[dict[str, Any]] = []

        async def publish(payload: dict[str, Any]) -> None:
            published.append(payload)

        stats = await dispatch.dispatch_once(
            publish=publish,
            lease_owner="test-dispatcher",
            now=datetime.now(UTC),
            ack_timeout_seconds=30,
        )
        assert stats.ack_timeout_requeued == 0
        assert stats.ack_timeout_dead == 0
        assert stats.ack_timeout_acked == 0
        assert published == []
        stored = await _load(db, row.outbox_id)
        assert stored.status == outbox.STATUS_PUBLISHED
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=5)

    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    assert stored.result_code == "EXECUTED"
    assert await _order_count(db) == 1
    assert len(executor.calls) == 1


async def test_duplicate_without_reservation_marker_stays_published(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    """占位失败但无订单行/无占位标记：不凭猜测写 DEAD，保持 PUBLISHED。"""
    db, account_id = outbox_gateway_db
    row = await _enqueue(_command(account_id))
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    async def _always_duplicate(_command: OrderCommand) -> bool:
        return False

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=_always_duplicate,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED


# --- （INV-O2-7）：策略单 gateway intent 活动门控 ---


async def _add_strategy_intent(
    command: OrderCommand,
    *,
    status: str = "EXECUTING",
    instance_id: str | None = None,
) -> None:
    """写入 outbox.signal_id 对应的策略 intent（真实 PG）。"""
    async with outbox.database.session() as session:
        session.add(
            StrategyOrderIntent(
                intent_id=str(command.signal_id),
                intent_key=f"key-{command.signal_id}",
                instance_id=instance_id or command.instance_id,
                account_id=command.account_id,
                rule_id="r1",
                symbol=command.symbol,
                contract=command.contract,
                action="OPEN",
                direction="LONG",
                quantity_mode="RISK",
                requested_lots=None,
                signal_bar_close_ts=datetime.now(UTC),
                signal_bar_close=Decimal("3500"),
                signal_timeframe="15m",
                execution_timeframe="1m",
                execution_open_ts=datetime.now(UTC),
                status=status,
                order_ids=None,
            )
        )


class _BrokenDatabase:
    """模拟 DB 不可用：任何 session() 立即失败。"""

    def session(self) -> Any:
        raise RuntimeError("db down")


async def test_strategy_outbox_inactive_intent_rejects_without_execution(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    """intent 已 CANCELLED：不执行、不占位，outbox REJECTED(INTENT_NOT_ACTIVE)。"""
    db, account_id = outbox_gateway_db
    command = _command(account_id, instance_id="si-gw-inactive")
    row = await _enqueue(command, source="STRATEGY")
    await _add_strategy_intent(command, status="CANCELLED")
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    assert await _order_count(db) == 0
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "INTENT_NOT_ACTIVE"
    statuses = [item for channel, item in bus.published if channel == STATUS_CHANNEL]
    assert len(statuses) == 1
    assert statuses[0]["result_code"] == "INTENT_NOT_ACTIVE"
    assert statuses[0]["outbox_status"] == "REJECTED"
    async with db.session() as session:
        audits = list(
            (await session.execute(select(AuditLog).where(AuditLog.action == "trade.outbox_intent_not_active")))
            .scalars()
            .all()
        )
        risks = list(
            (await session.execute(select(RiskEvent).where(RiskEvent.rule == "INTENT_NOT_ACTIVE"))).scalars().all()
        )
    assert len(audits) == 1
    assert audits[0].detail["outbox_id"] == row.outbox_id
    assert audits[0].detail["intent_id"] == command.signal_id
    assert len(risks) == 1
    assert risks[0].severity == RiskSeverity.HIGH


async def test_strategy_outbox_missing_intent_rejects_without_execution(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    """intent 不存在（无行）：不执行、outbox REJECTED(INTENT_NOT_ACTIVE)。"""
    db, account_id = outbox_gateway_db
    command = _command(account_id, instance_id="si-gw-missing")
    row = await _enqueue(command, source="STRATEGY")
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    assert await _order_count(db) == 0
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "INTENT_NOT_ACTIVE"


async def test_strategy_outbox_intent_query_failure_keeps_published(
    outbox_gateway_db: tuple[Database, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """intent 查询异常 fail-closed：不执行、不写终态，保持 PUBLISHED 等重发。"""
    db, account_id = outbox_gateway_db
    command = _command(account_id, instance_id="si-gw-dberror")
    row = await _enqueue(command, source="STRATEGY")
    await _add_strategy_intent(command, status="EXECUTING")
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()
    monkeypatch.setattr(outbox_consume_status_module, "database", _BrokenDatabase())

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    assert await _order_count(db) == 0
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_PUBLISHED
    assert stored.result_code is None
    assert bus.published == []


async def test_strategy_outbox_active_intent_executes_once(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    """intent 仍 EXECUTING：门控放行，正常执行并 ACKED。"""
    db, account_id = outbox_gateway_db
    command = _command(account_id, instance_id="si-gw-active")
    row = await _enqueue(command, source="STRATEGY")
    await _add_strategy_intent(command, status="EXECUTING")
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert len(executor.calls) == 1
    assert await _order_count(db) == 1
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_ACKED
    assert stored.result_code == "EXECUTED"


async def test_strategy_outbox_intent_instance_mismatch_rejects(
    outbox_gateway_db: tuple[Database, int],
) -> None:
    """intent 属于其它实例：归属校验 fail-closed，不执行。"""
    db, account_id = outbox_gateway_db
    command = _command(account_id, instance_id="si-gw-owner")
    row = await _enqueue(command, source="STRATEGY")
    await _add_strategy_intent(command, status="EXECUTING", instance_id="si-gw-other")
    await _mark_published(db, row.outbox_id)
    bus = FakeBus([("trade.order", dict(row.payload))])
    executor = FakeExecutor()

    await consume_orders(
        executor,
        bus,
        _logger(),
        reserve=tg._reserve_order,
        reject=tg._reject_order,
    )

    assert executor.calls == []
    assert await _order_count(db) == 0
    stored = await _load(db, row.outbox_id)
    assert stored.status == outbox.STATUS_REJECTED
    assert stored.result_code == "INTENT_NOT_ACTIVE"
